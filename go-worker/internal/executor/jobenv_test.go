package executor

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

// The lists are shared with the Python worker (worker/utils/job_env.py) through
// tests/fixtures/job_env_contract.json, so both workers strip the same names.
func TestJobEnvLists_MatchSharedContract(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "fixtures", "job_env_contract.json"))
	if err != nil {
		t.Fatalf("read contract fixture: %v", err)
	}
	var fixture struct {
		Secrets  []string `json:"hydra_own_secrets"`
		Keep     []string `json:"minimal_keep"`
		Prefixes []string `json:"minimal_keep_prefixes"`
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatalf("parse contract fixture: %v", err)
	}
	var secrets []string
	for name := range hydraOwnSecrets {
		secrets = append(secrets, name)
	}
	keep := append([]string(nil), minimalKeep...)
	sort.Strings(secrets)
	sort.Strings(keep)
	if strings.Join(secrets, ",") != strings.Join(fixture.Secrets, ",") {
		t.Errorf("hydraOwnSecrets = %v, fixture = %v", secrets, fixture.Secrets)
	}
	if strings.Join(keep, ",") != strings.Join(fixture.Keep, ",") {
		t.Errorf("minimalKeep = %v, fixture = %v", keep, fixture.Keep)
	}
	if strings.Join(minimalKeepPrefixes, ",") != strings.Join(fixture.Prefixes, ",") {
		t.Errorf("minimalKeepPrefixes = %v, fixture = %v", minimalKeepPrefixes, fixture.Prefixes)
	}
}

func envMap(entries []string) map[string]string {
	m := map[string]string{}
	for _, e := range entries {
		if k, v, ok := strings.Cut(e, "="); ok {
			m[k] = v
		}
	}
	return m
}

var workerEnv = []string{
	"PATH=/usr/bin", "HOME=/home/hydra", "LC_ALL=C.UTF-8",
	"API_TOKEN=domain-token", "REDIS_PASSWORD=redis-pw", "REDIS_URL=redis://:pw@redis:6379/0",
	"HYDRA_TOKEN=lite-token", "MY_APP_SETTING=keep-me",
}

func TestBaseJobEnv_ScrubDropsHydraCredentialsOnly(t *testing.T) {
	got := envMap(baseJobEnv(append([]string{"WORKER_JOB_ENV=scrub"}, workerEnv...)))
	for _, name := range []string{"API_TOKEN", "REDIS_PASSWORD", "REDIS_URL", "HYDRA_TOKEN"} {
		if _, ok := got[name]; ok {
			t.Errorf("%s reached the job", name)
		}
	}
	for _, name := range []string{"PATH", "HOME", "LC_ALL", "MY_APP_SETTING"} {
		if _, ok := got[name]; !ok {
			t.Errorf("%s was dropped", name)
		}
	}
}

func TestBaseJobEnv_MinimalKeepsOnlyBasics(t *testing.T) {
	got := envMap(baseJobEnv(workerEnv))
	if _, ok := got["MY_APP_SETTING"]; ok {
		t.Error("minimal mode kept MY_APP_SETTING")
	}
	if got["PATH"] != "/usr/bin" || got["LC_ALL"] != "C.UTF-8" {
		t.Errorf("minimal mode lost basics: %v", got)
	}
}

func TestBaseJobEnv_PassthroughAndInherit(t *testing.T) {
	got := envMap(baseJobEnv(append([]string{"WORKER_JOB_ENV_PASSTHROUGH=REDIS_URL,MY_APP_SETTING"}, workerEnv...)))
	if got["REDIS_URL"] != "" || got["API_TOKEN"] != "" || got["MY_APP_SETTING"] != "keep-me" {
		t.Errorf("passthrough should keep MY_APP_SETTING, not the Redis credential: %v", got)
	}
	got = envMap(baseJobEnv(append([]string{"WORKER_JOB_ENV=inherit"}, workerEnv...)))
	if got["API_TOKEN"] != "domain-token" {
		t.Error("inherit mode dropped API_TOKEN")
	}
}

func TestMergeOSEnv_JobEnvStillOverlays(t *testing.T) {
	t.Setenv("API_TOKEN", "domain-token")
	got := envMap(mergeOSEnv(map[string]string{"FOO": "bar"}))
	if got["FOO"] != "bar" {
		t.Errorf("job env not applied: FOO=%q", got["FOO"])
	}
	if _, ok := got["API_TOKEN"]; ok {
		t.Error("API_TOKEN reached the job through mergeOSEnv")
	}
}

func TestBaseJobEnv_MinimalOmitsAuthenticatedProxies(t *testing.T) {
	got := envMap(baseJobEnv([]string{"HTTP_PROXY=http://user:fixture@proxy.invalid", "HTTPS_PROXY=https://proxy.invalid"}))
	if _, ok := got["HTTP_PROXY"]; ok || got["HTTPS_PROXY"] != "https://proxy.invalid" {
		t.Fatalf("proxy configuration was not narrowed: %v", got)
	}
}
