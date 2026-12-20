// Package source implements source provisioning (git, copy, rsync) for the
// Go worker, mirroring the Python worker's utils/git.py, utils/copy.py,
// and utils/rsync.py.
package source

import (
	"encoding/base64"
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
)

// gitBin returns the git binary path, honouring HYDRA_GIT_PATH.
func gitBin() string {
	if p := strings.TrimSpace(os.Getenv("HYDRA_GIT_PATH")); p != "" {
		return p
	}
	return "git"
}

// FetchGit clones a git repository to dest, checking out ref.
// When sparsePath is non-empty, a sparse-checkout is used.
//
// A token for a private HTTPS repository reaches git only through its
// environment (GIT_CONFIG_COUNT/KEY/VALUE, git 2.31+) as an Authorization
// header scoped to the repository's host, so it is never in a command line,
// .git/config, or an error message. Mirrors worker/utils/git.py.
func FetchGit(repoURL, ref, dest, token, sparsePath string) error {
	env := GitAuthEnv(os.Environ(), repoURL, token)
	var err error
	if sparsePath != "" {
		err = sparseClone(repoURL, ref, dest, sparsePath, env)
	} else {
		err = fullClone(repoURL, ref, dest, env)
	}
	if err != nil {
		return errors.New(redactToken(err.Error(), token))
	}
	return nil
}

// GitAuthEnv returns environ plus the git settings that send token as HTTP
// basic auth (user x-oauth-token, as GitHub and GitLab accept) to repoURL's
// host only, and that stop git from prompting. environ is returned with only
// the no-prompt setting added when there is no token or the URL isn't HTTP(S).
func GitAuthEnv(environ []string, repoURL, token string) []string {
	env := append(append([]string(nil), environ...), "GIT_TERMINAL_PROMPT=0")
	if token == "" {
		return env
	}
	u, err := url.Parse(repoURL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return env
	}
	count := 0
	for _, entry := range environ {
		if v, ok := strings.CutPrefix(entry, "GIT_CONFIG_COUNT="); ok {
			if n, err := strconv.Atoi(strings.TrimSpace(v)); err == nil && n > 0 {
				count = n
			}
		}
	}
	basic := base64.StdEncoding.EncodeToString([]byte("x-oauth-token:" + token))
	key := fmt.Sprintf("http.%s://%s/.extraHeader", u.Scheme, u.Host)
	filtered := env[:0]
	for _, entry := range env {
		if !strings.HasPrefix(entry, "GIT_CONFIG_COUNT=") {
			filtered = append(filtered, entry)
		}
	}
	return append(filtered,
		fmt.Sprintf("GIT_CONFIG_KEY_%d=%s", count, key),
		fmt.Sprintf("GIT_CONFIG_VALUE_%d=Authorization: Basic %s", count, basic),
		fmt.Sprintf("GIT_CONFIG_COUNT=%d", count+1),
	)
}

// redactToken removes token, and the basic-auth value made from it, from text.
func redactToken(text, token string) string {
	if token == "" {
		return text
	}
	basic := base64.StdEncoding.EncodeToString([]byte("x-oauth-token:" + token))
	return strings.ReplaceAll(strings.ReplaceAll(text, basic, "********"), token, "********")
}

func gitCmd(env []string, dir string, args ...string) *exec.Cmd {
	cmd := exec.Command(gitBin(), args...)
	cmd.Dir = dir
	cmd.Env = env
	return cmd
}

func fullClone(repoURL, ref, dest string, env []string) error {
	// Try shallow clone first.
	if err := gitCmd(env, "", "clone", "-q", "--depth", "1", repoURL, dest).Run(); err != nil {
		// Fall back to full clone.
		os.RemoveAll(dest)
		os.MkdirAll(dest, 0755)
		if out, err := gitCmd(env, "", "clone", "-q", repoURL, dest).CombinedOutput(); err != nil {
			return fmt.Errorf("git clone failed: %s", string(out))
		}
	}
	if ref != "" {
		if out, err := gitCmd(env, dest, "checkout", ref).CombinedOutput(); err != nil {
			return fmt.Errorf("git checkout %s failed: %s", ref, string(out))
		}
	}
	return nil
}

func sparseClone(repoURL, ref, dest, sparsePath string, env []string) error {
	os.MkdirAll(dest, 0755)
	run := func(args ...string) error {
		if out, err := gitCmd(env, dest, args...).CombinedOutput(); err != nil {
			return fmt.Errorf("git %s failed: %s", args[0], string(out))
		}
		return nil
	}
	if err := run("init", "-q", dest); err != nil {
		return err
	}
	if err := run("remote", "add", "origin", repoURL); err != nil {
		return err
	}
	if err := run("sparse-checkout", "set", "--cone", sparsePath); err != nil {
		return err
	}
	fetchRef := ref
	if fetchRef == "" {
		fetchRef = "HEAD"
	}
	// Try shallow fetch first.
	if err := gitCmd(env, dest, "fetch", "-q", "--depth", "1", "origin", fetchRef).Run(); err != nil {
		if err := run("fetch", "-q", "origin", fetchRef); err != nil {
			return err
		}
	}
	checkoutRef := ref
	if checkoutRef == "" {
		checkoutRef = "FETCH_HEAD"
	}
	return run("checkout", checkoutRef)
}

// FetchCopy copies a local file or directory to dest.
func FetchCopy(src, dest string) error {
	if !filepath.IsAbs(src) {
		return fmt.Errorf("copy source path must be absolute, got: %s", src)
	}
	info, err := os.Stat(src)
	if err != nil {
		return fmt.Errorf("copy source path not found: %s", src)
	}
	if info.IsDir() {
		return copyDir(src, dest)
	}
	return copyFile(src, filepath.Join(dest, filepath.Base(src)))
}

// FetchRsync fetches files from a remote host via rsync over SSH.
func FetchRsync(srcURL, dest, sshKeyPath string) error {
	args := []string{"rsync", "-az", "--delete"}
	if sshKeyPath != "" {
		args = append(args, "-e", fmt.Sprintf("ssh -i %s -o StrictHostKeyChecking=no", sshKeyPath))
	}
	srcURL = strings.TrimRight(srcURL, "/") + "/"
	dest = strings.TrimRight(dest, "/") + "/"
	args = append(args, srcURL, dest)

	cmd := exec.Command(args[0], args[1:]...)
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("rsync failed: %s", string(out))
	}
	return nil
}

// ---------------------------------------------------------------------------
// File copy helpers
// ---------------------------------------------------------------------------

func copyDir(src, dst string) error {
	return filepath.Walk(src, func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		rel, _ := filepath.Rel(src, path)
		target := filepath.Join(dst, rel)
		if info.IsDir() {
			return os.MkdirAll(target, info.Mode())
		}
		return copyFile(path, target)
	})
}

func copyFile(src, dst string) error {
	os.MkdirAll(filepath.Dir(dst), 0755)
	data, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	return os.WriteFile(dst, data, 0644)
}
