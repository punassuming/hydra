from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from worker.utils.workspace_cache import WorkspaceCache


def test_fetch_for_different_entries_is_not_globally_serialized(tmp_path):
    cache = WorkspaceCache(str(tmp_path))
    entered, unblock = Event(), Event()
    source = {"url": "fixture", "protocol": "copy"}

    def slow_fetch(dest, _):
        entered.set()
        assert unblock.wait(5)
        (Path(dest) / "slow").write_text("one", encoding="utf-8")

    with ThreadPoolExecutor(max_workers=2) as threads:
        slow = threads.submit(cache.get_or_create, "a", "slow", source, slow_fetch)
        try:
            assert entered.wait(3)
            fast = threads.submit(
                cache.get_or_create, "a", "fast", source,
                lambda dest, _: (Path(dest) / "fast").write_text("two", encoding="utf-8"),
            )
            path, finish = fast.result(timeout=3)
            try:
                assert (Path(path) / "fast").read_text(encoding="utf-8") == "two"
            finally:
                finish()
        finally:
            unblock.set()
        path, finish = slow.result(timeout=3)
        try:
            assert (Path(path) / "slow").read_text(encoding="utf-8") == "one"
        finally:
            finish()


def test_oversized_entry_remains_until_isolated_copy_is_ready(tmp_path):
    cache = WorkspaceCache(str(tmp_path), max_mb=0)
    path, finish = cache.get_or_create(
        "a", "job", {"url": "fixture", "protocol": "copy"},
        lambda dest, _: (Path(dest) / "ok").write_bytes(b"one"),
    )
    try:
        assert (Path(path) / "ok").read_bytes() == b"one"
        assert not list(tmp_path.rglob(".hydra_cache_ts"))
    finally:
        finish()
