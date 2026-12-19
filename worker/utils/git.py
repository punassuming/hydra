import base64
import os
import shutil
import subprocess
from typing import Dict, Mapping, Optional, Sequence
from urllib.parse import urlsplit

MASK = "********"


def _git_bin() -> str:
    """Return the git binary path, honouring ``HYDRA_GIT_PATH``."""
    return os.environ.get("HYDRA_GIT_PATH", "").strip() or "git"


def git_auth_env(url: str, token: str, environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Environment for git commands that need ``token`` to reach a private HTTPS repository.

    The token is sent as HTTP basic auth (user ``x-oauth-token``, as GitHub and GitLab accept) through git's
    ``GIT_CONFIG_COUNT``/``KEY``/``VALUE`` variables (git 2.31+), scoped to the repository's host. It is never on a
    command line (visible to other processes), in ``.git/config`` or in git's error text. Mirrors the Go worker's
    ``source.GitAuthEnv``. Without a token, or for a non-HTTP URL, only the no-prompt setting is added.
    """
    env = dict(os.environ if environ is None else environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if not token:
        return env
    try:
        parts = urlsplit(url)
    except ValueError:
        return env
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return env
    host = parts.netloc.rsplit("@", 1)[-1]
    try:
        count = max(0, int(env.get("GIT_CONFIG_COUNT", "0") or 0))
    except ValueError:
        count = 0
    basic = base64.b64encode(f"x-oauth-token:{token}".encode()).decode()
    env[f"GIT_CONFIG_KEY_{count}"] = f"http.{parts.scheme}://{host}/.extraHeader"
    env[f"GIT_CONFIG_VALUE_{count}"] = f"Authorization: Basic {basic}"
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    return env


def redact_token(text: str, token: str) -> str:
    """Remove ``token``, and the basic-auth value made from it, from ``text``."""
    if not token or not text:
        return text
    basic = base64.b64encode(f"x-oauth-token:{token}".encode()).decode()
    return text.replace(basic, MASK).replace(token, MASK)


class GitFetchError(RuntimeError):
    """A git step failed. The message holds git's own error text, with any token removed."""


def _run(args: Sequence[str], env: Dict[str, str], token: str, cwd: Optional[str] = None, check: bool = True):
    result = subprocess.run(list(args), cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise GitFetchError(redact_token(f"git {args[1]} failed: {detail}", token))
    return result


def fetch_git_source(url: str, ref: str, dest: str, token: str = "", sparse_path: str = "") -> None:
    """
    Clones a git repository to the destination directory and checks out the reference.

    Uses a shallow clone (--depth 1) when ref looks like a branch/tag name for efficiency. A token for a private
    HTTPS repository reaches git only through its environment (see :func:`git_auth_env`).

    When *sparse_path* is non-empty, a sparse-checkout is used so that only the given sub-tree is materialized on
    disk. This dramatically reduces bandwidth and disk usage for large mono-repos when only a small sub-directory
    is needed.

    On any failure *dest* is removed, so no half-made checkout is left for a cache or a later run to pick up, and a
    :class:`GitFetchError` is raised.
    """
    env = git_auth_env(url, token)
    try:
        if sparse_path:
            _sparse_clone(url, ref, dest, sparse_path, env, token)
        else:
            _full_clone(url, ref, dest, env, token)
    except BaseException as exc:
        shutil.rmtree(dest, ignore_errors=True)
        if isinstance(exc, GitFetchError):
            raise
        if isinstance(exc, Exception):
            raise GitFetchError(redact_token(f"git fetch failed: {exc}", token)) from None
        raise


def _full_clone(url: str, ref: str, dest: str, env: Dict[str, str], token: str) -> None:
    """Standard shallow-then-full clone strategy."""
    git = _git_bin()
    result = _run([git, "clone", "-q", "--depth", "1", url, dest], env, token, check=False)
    if result.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        os.makedirs(dest, exist_ok=True)
        _run([git, "clone", "-q", url, dest], env, token)
    if ref:
        _run([git, "checkout", ref], env, token, cwd=dest)


def _sparse_clone(url: str, ref: str, dest: str, sparse_path: str, env: Dict[str, str], token: str) -> None:
    """Clone using sparse-checkout so only *sparse_path* is materialized."""
    git = _git_bin()
    os.makedirs(dest, exist_ok=True)
    _run([git, "init", "-q", dest], env, token)
    _run([git, "remote", "add", "origin", url], env, token, cwd=dest)
    # Enable cone-mode sparse-checkout (fast, directory-level filtering)
    _run([git, "sparse-checkout", "set", "--cone", sparse_path], env, token, cwd=dest)
    # Attempt shallow fetch first; fall back to full fetch
    result = _run([git, "fetch", "-q", "--depth", "1", "origin", ref or "HEAD"], env, token, cwd=dest, check=False)
    if result.returncode != 0:
        _run([git, "fetch", "-q", "origin", ref or "HEAD"], env, token, cwd=dest)
    _run([git, "checkout", ref or "FETCH_HEAD"], env, token, cwd=dest)
