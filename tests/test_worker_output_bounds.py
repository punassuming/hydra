"""The worker keeps only the head and tail of a command's output, checks output criteria on the stream, and leaves
no kill-watcher thread behind when a command ends normally."""

import sys
import threading
import time

import pytest

from worker.utils.completion import StreamMatcher, completion_matchers, evaluate_completion
from worker.utils.os_exec import HeadTailBuffer, _run_with_callbacks


def test_head_tail_buffer_keeps_both_ends_and_counts_the_middle():
    buf = HeadTailBuffer(10)
    for piece in ("abc", "defgh", "ijklmnop", "qr"):
        buf.append(piece)
    text = buf.text()
    assert text.startswith("abcde") and text.endswith("nopqr") and "8 characters omitted" in text
    small = HeadTailBuffer(100)
    small.append("hello")
    assert small.text() == "hello"


def test_stream_matcher_finds_strings_split_across_pieces():
    m = StreamMatcher(["DONE OK", "ERROR"])
    for piece in ("step 1 ... DO", "NE", " OK\n"):
        m.feed(piece)
    assert m.seen == {"DONE OK"}


def test_output_criteria_see_text_the_kept_output_dropped():
    job = {"completion": {"stdout_contains": ["MARKER"], "stdout_not_contains": ["FATAL"]}}
    matchers = completion_matchers(job)
    matchers["stdout"].feed("start\nMARKER\n")  # streamed, but long gone from the kept head/tail
    assert evaluate_completion(job, 0, "start\n[hydra] ... omitted ...\nend\n", "", matchers) == (True, "criteria satisfied")
    matchers["stdout"].feed("FATAL\n")
    ok, reason = evaluate_completion(job, 0, "end\n", "", matchers)
    assert not ok and "FATAL" in reason


def test_without_matchers_the_old_behaviour_holds():
    job = {"completion": {"stdout_contains": ["x"]}}
    assert evaluate_completion(job, 0, "x", "") == (True, "criteria satisfied")
    assert evaluate_completion(job, 0, "y", "")[0] is False


@pytest.mark.parametrize("runs", [5])
def test_kill_watchers_end_with_their_commands(runs, monkeypatch):
    monkeypatch.setenv("HYDRA_MAX_LOG_BYTES", "64")
    before = threading.active_count()
    for _ in range(runs):
        rc, out, _err = _run_with_callbacks(
            [sys.executable, "-c", "print('x' * 500)"], None, None, None, kill_event=threading.Event()
        )
        assert rc == 0 and "omitted" in out and len(out) < 200
    deadline = time.time() + 5
    while threading.active_count() > before and time.time() < deadline:
        time.sleep(0.1)
    assert threading.active_count() <= before
