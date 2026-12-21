package executor

import (
	"net/url"
	"os"
	"strings"
)

// The environment a job process starts with. Mirrors worker/utils/job_env.py;
// tests/fixtures/job_env_contract.json pins both workers to the same lists.
//
// WORKER_JOB_ENV chooses what a job gets from the worker's environment:
// "minimal" (default) keeps only the basics a process needs, "scrub" keeps
// everything except Hydra's own credentials, and "inherit" keeps everything.
// WORKER_JOB_ENV_PASSTHROUGH accepts non-Hydra variable names.

const (
	jobEnvModeVar        = "WORKER_JOB_ENV"
	jobEnvPassthroughVar = "WORKER_JOB_ENV_PASSTHROUGH"
)

// hydraOwnSecrets are the credentials Hydra itself reads from the environment.
var hydraOwnSecrets = map[string]bool{
	"API_TOKEN":                  true,
	"ADMIN_TOKEN":                true,
	"HYDRA_TOKEN":                true,
	"HYDRA_TOKEN_FILE":           true,
	"HYDRA_METRICS_TOKEN":        true,
	"SEED_DOMAIN_TOKEN":          true,
	"SEED_DOMAIN_REDIS_PASSWORD": true,
	"CREDENTIAL_ENCRYPTION_KEY":  true,
	"REDIS_URL":                  true,
	"REDIS_USERNAME":             true,
	"REDIS_PASSWORD":             true,
	"REDIS_SENTINEL_USERNAME":    true,
	"REDIS_SENTINEL_PASSWORD":    true,
	"MONGO_URL":                  true,
	// Shared with workers by the Compose files' common .env.
	"GEMINI_API_KEY":             true,
	"OPENAI_API_KEY":             true,
	"MONGO_INITDB_ROOT_USERNAME": true,
	"MONGO_INITDB_ROOT_PASSWORD": true,
	"MONGO_ROOT_USERNAME":        true,
	"MONGO_ROOT_PASSWORD":        true,
	"MONGO_APP_PASSWORD":         true,
	"SCHEDULER_REDIS_PASSWORD":   true,
	"WORKER_PYTHON_API_TOKEN":    true,
	"WORKER_GO_API_TOKEN":        true,
	"WORKER_GPU_API_TOKEN":       true,
}

// minimalKeep is what "minimal" mode keeps, matched case-insensitively.
var minimalKeep = []string{
	"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TERM",
	"TMPDIR", "TMP", "TEMP",
	"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
	"SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
	"SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERNAME", "USERPROFILE",
	"HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
	"PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
	"NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PSMODULEPATH",
}

var minimalKeepPrefixes = []string{"LC_"}

var minimalKeepUpper = func() map[string]bool {
	m := make(map[string]bool, len(minimalKeep))
	for _, name := range minimalKeep {
		m[strings.ToUpper(name)] = true
	}
	return m
}()

func jobEnvMode(lookup func(string) string) string {
	switch mode := strings.ToLower(strings.TrimSpace(lookup(jobEnvModeVar))); mode {
	case "scrub", "minimal", "inherit":
		return mode
	default:
		return "minimal"
	}
}

// baseJobEnv filters environ (KEY=VALUE entries) per WORKER_JOB_ENV.
func baseJobEnv(environ []string) []string {
	values := make(map[string]string, len(environ))
	for _, entry := range environ {
		if k, v, ok := strings.Cut(entry, "="); ok {
			values[k] = v
		}
	}
	lookup := func(k string) string { return values[k] }
	mode := jobEnvMode(lookup)
	if mode == "inherit" {
		return append([]string(nil), environ...)
	}
	keep := map[string]bool{}
	for _, name := range strings.Split(lookup(jobEnvPassthroughVar), ",") {
		if name = strings.TrimSpace(name); name != "" {
			keep[name] = true
		}
	}
	out := make([]string, 0, len(environ))
	for _, entry := range environ {
		k, value, ok := strings.Cut(entry, "=")
		if !ok {
			continue
		}
		upper := strings.ToUpper(k)
		switch {
		case keep[k] && !hydraOwnSecrets[upper]:
		case mode == "scrub" && !hydraOwnSecrets[upper]:
		case mode == "minimal" && (minimalKeepUpper[upper] || hasAnyPrefix(upper, minimalKeepPrefixes)):
			if upper == "HTTP_PROXY" || upper == "HTTPS_PROXY" {
				if !strings.Contains(value, "://") {
					value = "//" + value
				}
				proxy, err := url.Parse(value)
				if err != nil || proxy.User != nil {
					continue
				}
			}
		default:
			continue
		}
		out = append(out, entry)
	}
	return out
}

func hasAnyPrefix(s string, prefixes []string) bool {
	for _, p := range prefixes {
		if strings.HasPrefix(s, p) {
			return true
		}
	}
	return false
}

// jobProcessEnv is os.Environ() filtered by baseJobEnv.
func jobProcessEnv() []string {
	return baseJobEnv(os.Environ())
}
