"""Workspace caching for Hydra workers.

Provides a persistent per-worker cache directory for source workspaces so that
successive runs of the same job avoid repeated git clones / rsync / copy
operations.  Cache entries are identified by a hash of the source configuration
and are evicted using LRU + TTL + size-limit policies.
"""

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from typing import Callable, Optional, Tuple


def _dir_size_mb(path: str) -> float:
    """Return total size of *path* in megabytes."""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    return total / (1024 * 1024)


def workspace_isolation() -> str:
    """``copy`` (default): each run gets its own copy of the cached workspace. ``shared``: runs use the cache entry
    itself, as before 0.6 (WORKER_WORKSPACE_ISOLATION), for very large sources where a copy per run costs too much."""
    value = (os.getenv("WORKER_WORKSPACE_ISOLATION") or "copy").strip().lower()
    return value if value in ("copy", "shared") else "copy"


class WorkspaceCache:
    """Thread-safe workspace cache backed by the local filesystem."""

    def __init__(
        self,
        cache_root: Optional[str] = None,
        max_mb: int = 1024,
        ttl_seconds: int = 3600,
        persist: bool = True,
    ):
        if cache_root:
            self.root = cache_root
        else:
            self.root = os.path.join(tempfile.gettempdir(), "hydra-workspace-cache")
        self.max_mb = max_mb
        self.ttl = ttl_seconds
        self.persist = persist
        self._lock = threading.Lock()
        self._active: dict[str, tuple[threading.Lock, int]] = {}
        os.makedirs(self.root, exist_ok=True)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_or_create(
        self,
        domain: str,
        job_id: str,
        source_config: dict,
        fetch_fn: Callable[[str, dict], None],
    ) -> Tuple[str, Callable[[], None]]:
        """Return *(workspace_path, release_fn)*.

        *fetch_fn(dest_dir, source_config)* is called when the cache entry
        does not yet exist and needs to be populated.

        If the source has ``cache == "never"`` the caller is responsible for
        calling the returned *release_fn* which deletes the temp directory.
        """
        cache_mode = source_config.get("cache", "auto")

        if cache_mode == "never":
            # Fall back to ephemeral temp directory (current behaviour).
            tmp = tempfile.mkdtemp(prefix=f"hydra-source-{job_id}-")
            try:
                fetch_fn(tmp, source_config)
            except BaseException:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
            return tmp, lambda: shutil.rmtree(tmp, ignore_errors=True)

        cache_key = self._cache_key(source_config)
        cache_path = os.path.join(self.root, domain, job_id, cache_key)

        entry_lock, release = self._pin(cache_path)
        shared = False
        try:
            with entry_lock:
                if os.path.isdir(cache_path):
                    self._touch(cache_path)
                    if cache_mode == "always":
                        pass  # never re-fetch
                    elif source_config.get("protocol", "git") == "git":
                        self._git_update(cache_path, source_config)
                elif cache_mode == "always":
                    raise FileNotFoundError(f"cache mode is 'always' but no cached workspace exists at {cache_path}")
                else:
                    os.makedirs(cache_path, exist_ok=True)
                    try:
                        fetch_fn(cache_path, source_config)
                    except BaseException:
                        # Leave nothing behind: an empty or half-fetched entry would count as a cache hit next time.
                        shutil.rmtree(cache_path, ignore_errors=True)
                        raise
                    self._touch(cache_path)
                if workspace_isolation() == "shared":
                    shared = True
                    return cache_path, release
                # Each run works in its own copy, made while this entry lock is held so no update or eviction changes the
                # entry mid-copy. The entry stays a clean mirror: what a run writes never reaches the next run, and
                # two runs of one job never see each other's files.
                run_dir = tempfile.mkdtemp(prefix=f"hydra-run-{job_id}-")
                try:
                    shutil.copytree(
                        cache_path, run_dir, symlinks=True, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".hydra_cache_ts")
                    )
                except BaseException:
                    shutil.rmtree(run_dir, ignore_errors=True)
                    raise
            return run_dir, lambda: shutil.rmtree(run_dir, ignore_errors=True)
        finally:
            if not shared:
                release()

    def _pin(self, path: str) -> tuple[threading.Lock, Callable[[], None]]:
        # Count users before waiting on the per-entry lock, so eviction cannot
        # remove the backing tree while any user is working on or waiting for it.
        with self._lock:
            current = self._active.get(path)
            lock, count = current if current else (threading.Lock(), 0)
            self._active[path] = (lock, count + 1)
        released = False

        def release() -> None:
            nonlocal released
            with self._lock:
                if released:
                    return
                released = True
                _, count = self._active[path]
                if count == 1:
                    del self._active[path]
                else:
                    self._active[path] = (lock, count - 1)
                self._evict_if_needed()

        return lock, release

    def cleanup_all(self) -> None:
        """Remove the entire cache tree (called on worker shutdown if persist is False)."""
        if not self.persist:
            shutil.rmtree(self.root, ignore_errors=True)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _cache_key(source_config: dict) -> str:
        """Deterministic hash of the source configuration."""
        parts = json.dumps(
            {
                "url": source_config.get("url", ""),
                "ref": source_config.get("ref", "main"),
                "path": source_config.get("path", ""),
                "protocol": source_config.get("protocol", "git"),
            },
            sort_keys=True,
        )
        return hashlib.sha256(parts.encode()).hexdigest()[:16]

    @staticmethod
    def _touch(path: str) -> None:
        """Update the mtime of the sentinel file inside *path*."""
        sentinel = os.path.join(path, ".hydra_cache_ts")
        with open(sentinel, "w", encoding="utf-8") as f:
            f.write(str(time.time()))

    @staticmethod
    def _last_used(path: str) -> float:
        sentinel = os.path.join(path, ".hydra_cache_ts")
        try:
            with open(sentinel, encoding="utf-8") as f:
                return float(f.read().strip())
        except Exception:
            return 0.0

    def _git_update(self, cache_path: str, source_config: dict) -> None:
        """Fast-update a cached git workspace.

        Private repositories authenticate the same way as the first clone (the token travels in git's environment,
        see ``git_auth_env``); the checkout itself never holds it.
        """
        import subprocess

        from .git import git_auth_env

        git = os.environ.get("HYDRA_GIT_PATH", "").strip() or "git"
        ref = source_config.get("ref", "main")
        env = git_auth_env(source_config.get("url") or "", source_config.get("token") or "")
        try:
            for args, timeout in (
                ([git, "fetch", "-q", "origin"], 120),
                ([git, "checkout", ref], 60),
                ([git, "pull", "-q", "--ff-only"], 120),
            ):
                subprocess.run(args, cwd=cache_path, capture_output=True, timeout=timeout, env=env)
        except Exception:
            pass  # best effort; stale cache is better than no cache

    def _evict_if_needed(self) -> None:
        """Evict oldest entries until total size is under *max_mb*."""
        total = _dir_size_mb(self.root)
        if total <= self.max_mb:
            return
        # Collect all leaf cache dirs (those containing .hydra_cache_ts).
        entries: list[Tuple[float, str]] = []
        for dirpath, _dirs, files in os.walk(self.root):
            if ".hydra_cache_ts" in files:
                entries.append((self._last_used(dirpath), dirpath))
        entries.sort()  # oldest first
        for _ts, path in entries:
            if total <= self.max_mb:
                break
            if path in self._active:
                continue
            entry_size = _dir_size_mb(path)
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.isdir(path):
                total -= entry_size


# ---------------------------------------------------------------------------
# Module-level singleton (lazily initialised by get_workspace_cache())
# ---------------------------------------------------------------------------

_cache_instance: Optional[WorkspaceCache] = None
_cache_init_lock = threading.Lock()


def get_workspace_cache() -> WorkspaceCache:
    """Return (or create) the global WorkspaceCache singleton."""
    global _cache_instance
    if _cache_instance is None:
        with _cache_init_lock:
            if _cache_instance is None:
                _cache_instance = WorkspaceCache(
                    cache_root=os.environ.get("WORKER_WORKSPACE_CACHE_DIR") or None,
                    max_mb=int(os.environ.get("WORKER_WORKSPACE_CACHE_MAX_MB", "1024")),
                    ttl_seconds=int(os.environ.get("WORKER_WORKSPACE_CACHE_TTL", "3600")),
                    persist=os.environ.get("WORKER_WORKSPACE_CACHE_PERSIST", "true").lower() in ("true", "1", "yes"),
                )
    return _cache_instance
