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


def _clipped_run(monkeypatch, code):
    """Run ``code`` with the worker's output limit at 64, feeding stream matchers like the worker does."""
    monkeypatch.setenv("HYDRA_MAX_LOG_BYTES", "64")
    return _run_with_callbacks([sys.executable, "-c", code], None, None, None, kill_event=threading.Event())


def test_output_criteria_ignore_the_workers_omission_line(monkeypatch):
    rc, out, err = _clipped_run(monkeypatch, "print('a' * 200)")
    assert "HYDRA_MAX_LOG_BYTES" in out  # the kept output carries the worker's note
    for criteria, expected in (
        ({"stdout_not_contains": ["HYDRA_MAX_LOG_BYTES"]}, True),
        ({"stdout_contains": ["HYDRA_MAX_LOG_BYTES"]}, False),
        ({"stdout_contains": ["omitted by the worker"]}, False),
    ):
        job = {"completion": criteria}
        matchers = completion_matchers(job)
        matchers["stdout"].feed("a" * 200 + "\n")
        assert evaluate_completion(job, rc, out, err, matchers)[0] is expected, criteria
        assert evaluate_completion(job, rc, out, err)[0] is expected, criteria  # without stream matchers too


def test_output_criteria_do_not_join_text_across_the_cut():
    kept = "xxAB\n[hydra] ... 10 characters omitted by the worker (HYDRA_MAX_LOG_BYTES) ...\nCDxx"
    job = {"completion": {"stdout_not_contains": ["AB\nCD", "ABCD"]}}
    assert evaluate_completion(job, 0, kept, "", completion_matchers(job)) == (True, "criteria satisfied")


class _FakeSink:
    def __init__(self):
        self.finished = None

    def start(self, run, job):
        pass

    def log(self, stream, text):
        pass

    def artifact(self, name, metadata):
        pass

    def retrying(self, attempt, reason):
        pass

    def finish(self, status, returncode, reason, attempts, event_type, timings):
        self.finished = (status, reason)

    def close(self):
        pass


@pytest.mark.parametrize(
    "criteria, status",
    [({"stdout_contains": ["MIDDLE-MARK"]}, "success"), ({"stdout_not_contains": ["MIDDLE-MARK"]}, "failed")],
)
def test_lite_runner_checks_the_whole_stream(monkeypatch, criteria, status):
    from hydra_lite.worker.runner import execute_run

    monkeypatch.setenv("HYDRA_MAX_LOG_BYTES", "64")
    code = "print('a' * 300); print('MIDDLE-MARK'); print('b' * 300)"
    job = {"name": "long", "executor": {"type": "python", "code": code}, "completion": criteria}
    sink = _FakeSink()
    assert execute_run(sink, {"id": "run-1"}, job, threading.Event()) == status, sink.finished
