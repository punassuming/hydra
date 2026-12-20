package source

import (
	"encoding/base64"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const secret = "super-secret-token"

func envValue(env []string, key string) string {
	for _, e := range env {
		if v, ok := strings.CutPrefix(e, key+"="); ok {
			return v
		}
	}
	return ""
}

// TestGitAuthEnv_ScopesTheTokenToTheRepoHost checks the token travels only as
// a host-scoped Authorization header in git's environment.
func TestGitAuthEnv_ScopesTheTokenToTheRepoHost(t *testing.T) {
	env := GitAuthEnv([]string{"PATH=/usr/bin"}, "https://github.com/example/repo.git", secret)
	if envValue(env, "GIT_CONFIG_COUNT") != "1" {
		t.Fatalf("GIT_CONFIG_COUNT = %q", envValue(env, "GIT_CONFIG_COUNT"))
	}
	if got := envValue(env, "GIT_CONFIG_KEY_0"); got != "http.https://github.com/.extraHeader" {
		t.Fatalf("GIT_CONFIG_KEY_0 = %q", got)
	}
	want := "Authorization: Basic " + base64.StdEncoding.EncodeToString([]byte("x-oauth-token:"+secret))
	if got := envValue(env, "GIT_CONFIG_VALUE_0"); got != want {
		t.Fatalf("GIT_CONFIG_VALUE_0 = %q", got)
	}
	if envValue(env, "GIT_TERMINAL_PROMPT") != "0" {
		t.Fatal("git may prompt for credentials")
	}
}

func TestGitAuthEnv_AppendsToExistingGitConfig(t *testing.T) {
	env := GitAuthEnv([]string{"GIT_CONFIG_COUNT=2"}, "https://git.example.com:8443/r.git", secret)
	if envValue(env, "GIT_CONFIG_COUNT") != "3" {
		t.Fatalf("GIT_CONFIG_COUNT = %q", envValue(env, "GIT_CONFIG_COUNT"))
	}
	if envValue(env, "GIT_CONFIG_KEY_2") != "http.https://git.example.com:8443/.extraHeader" {
		t.Fatalf("key = %q", envValue(env, "GIT_CONFIG_KEY_2"))
	}
}

func TestGitAuthEnv_NoTokenOrNonHTTP(t *testing.T) {
	for _, tc := range []struct{ url, token string }{
		{"https://github.com/example/repo.git", ""},
		{"git@github.com:example/repo.git", secret},
	} {
		env := GitAuthEnv(nil, tc.url, tc.token)
		if envValue(env, "GIT_CONFIG_COUNT") != "" {
			t.Errorf("%s: unexpected git config %v", tc.url, env)
		}
	}
}

// TestFetchGit_TokenNeverOnDiskOrInErrors clones a local repository over the
// file protocol with a token and checks .git/config has no credentials, then
// fails a clone and checks the error doesn't carry the token.
func TestFetchGit_TokenNeverOnDiskOrInErrors(t *testing.T) {
	if _, err := exec.LookPath("git"); err != nil {
		t.Skip("git not installed")
	}
	origin := t.TempDir()
	for _, args := range [][]string{
		{"init", "-q", origin},
		{"-C", origin, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %s", args, out)
		}
	}
	dest := filepath.Join(t.TempDir(), "ws")
	if err := FetchGit(origin, "", dest, secret, ""); err != nil {
		t.Fatalf("FetchGit: %v", err)
	}
	data, err := os.ReadFile(filepath.Join(dest, ".git", "config"))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(data), secret) {
		t.Fatalf(".git/config holds the token:\n%s", data)
	}

	bad := "https://x-oauth-token:" + secret + "@127.0.0.1:9/missing.git"
	err = FetchGit(bad, "main", filepath.Join(t.TempDir(), "ws2"), secret, "")
	if err == nil {
		t.Fatal("expected the clone to fail")
	}
	if strings.Contains(err.Error(), secret) {
		t.Fatalf("error carries the token: %v", err)
	}
}
