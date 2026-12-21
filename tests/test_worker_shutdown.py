"""Graceful shutdown of the Python worker (SIGTERM drain), mirroring the Go worker."""

import json
import threading
import time
from unittest.mock import MagicMock, patch

from worker import worker as worker_module
from worker.worker import (
    SHUTDOWN_COMPLETION_REASON,
    drain_in_flight,
    get_shutdown_grace_seconds,
    worker_main,
)


def test_shutdown_grace_defaults_and_parses(monkeypatch):
    monkeypatch.delenv("WORKER_SHUTDOWN_GRACE_SECONDS", raising=False)
    assert get_shutdown_grace_seconds() == 25.0
    monkeypatch.setenv("WORKER_SHUTDOWN_GRACE_SECONDS", "50")
    assert get_shutdown_grace_seconds() == 50.0
    monkeypatch.setenv("WORKER_SHUTDOWN_GRACE_SECONDS", "0")
    assert get_shutdown_grace_seconds() == 0.0
    for bad in ("-1", "soon", ""):
        monkeypatch.setenv("WORKER_SHUTDOWN_GRACE_SECONDS", bad)
        assert get_shutdown_grace_seconds() == 25.0


def test_drain_returns_once_jobs_finish_without_killing():
    active = ["job-1"]
    kill = threading.Event()
    threading.Timer(0.2, active.clear).start()

    finished = drain_in_flight(lambda: list(active), {"run-1": kill}, threading.Lock(), grace_seconds=5, poll_interval=0.05)

    assert finished is True
    assert not kill.is_set()


def test_drain_kills_jobs_still_running_after_grace():
    active = ["job-1"]
    kill = threading.Event()

    def _job_reacts_to_kill():
        kill.wait(5)
        active.clear()

    threading.Thread(target=_job_reacts_to_kill, daemon=True).start()

    started = time.monotonic()
    finished = drain_in_flight(lambda: list(active), {"run-1": kill}, threading.Lock(), grace_seconds=0.2, poll_interval=0.05)

    assert finished is False
    assert kill.is_set()
    assert not active
    assert time.monotonic() - started < 3


def _blocking_listen():
    # The kill listener iterates pubsub.listen(); block instead of spinning.
    threading.Event().wait(30)
    return iter(())


def _run_worker_until_job_starts(monkeypatch, job_seconds):
    """Start worker_main in a thread with Redis and the executor mocked.

    The fake job sleeps ``job_seconds`` (or until killed). Returns the mock
    Redis client, the shutdown event, the worker thread and an event that is
    set once the job has started.
    """
    monkeypatch.setenv("WORKER_ID", "w-test")
    monkeypatch.setenv("DOMAIN", "prod")
    monkeypatch.setenv("MAX_CONCURRENCY", "2")

    envelope = {
        "job_id": "job-1",
        "run_id": "run-1",
        "job": {"_id": "job-1", "user": "u", "executor": {"type": "shell"}},
        "retry_attempt": 2,
    }
    popped = {"done": False}

    def _blpop(keys, timeout=2):
        if not popped["done"]:
            popped["done"] = True
            return (keys[0], json.dumps(envelope))
        time.sleep(0.05)
        return None

    r = MagicMock()
    r.blpop.side_effect = _blpop
    r.pubsub.return_value.listen.side_effect = _blocking_listen

    job_started = threading.Event()

    def _fake_execute(job, log_callback_out=None, log_callback_err=None, kill_event=None, timings=None, timed_out_holder=None):
        job_started.set()
        if kill_event.wait(job_seconds):
            return 137, "", "killed"
        return 0, "ok\n", ""

    shutdown = threading.Event()
    patches = [
        patch.object(worker_module, "get_redis", return_value=r),
        patch.object(worker_module, "register_worker"),
        patch.object(worker_module, "start_heartbeat"),
        patch.object(worker_module, "incr_running", return_value=1),
        patch.object(worker_module, "add_active_job"),
        patch.object(worker_module, "remove_active_job"),
        patch.object(worker_module, "execute_job", side_effect=_fake_execute),
    ]
    for p in patches:
        p.start()
    thread = threading.Thread(target=worker_main, args=(shutdown,), daemon=True)
    thread.start()
    assert job_started.wait(5), "fake job never started"
    return r, shutdown, thread, patches


def _run_events(r):
    events = []
    for call in r.rpush.call_args_list:
        if call.args and call.args[0] == "run_events:prod":
            events.append(json.loads(call.args[1]))
    return events


def test_shutdown_kills_job_after_grace_and_reports_shutdown_reason(monkeypatch):
    monkeypatch.setenv("WORKER_SHUTDOWN_GRACE_SECONDS", "0.3")
    r, shutdown, thread, patches = _run_worker_until_job_starts(monkeypatch, job_seconds=30)
    try:
        shutdown.set()
        thread.join(15)
        assert not thread.is_alive(), "worker did not exit after the grace period"
    finally:
        for p in patches:
            p.stop()

    r.hset.assert_any_call("workers:prod:w-test", mapping={"state": "draining"})
    run_end = [e for e in _run_events(r) if e["type"] == "run_end"]
    assert len(run_end) == 1
    assert run_end[0]["status"] == "failed"
    assert run_end[0]["completion_reason"] == SHUTDOWN_COMPLETION_REASON
    assert run_end[0]["retry_attempt"] == 2
    # The job_running marker (keyed by run id) carries the attempt so failover can apply retries.
    running = [c for c in r.hset.call_args_list if c.args and c.args[0] == "job_running:prod:run-1"]
    assert running and running[0].kwargs["mapping"]["retry_attempt"] == 2
    assert running[0].kwargs["mapping"]["job_id"] == "job-1"


def test_shutdown_lets_a_short_job_finish(monkeypatch):
    monkeypatch.setenv("WORKER_SHUTDOWN_GRACE_SECONDS", "10")
    r, shutdown, thread, patches = _run_worker_until_job_starts(monkeypatch, job_seconds=0.3)
    try:
        shutdown.set()
        thread.join(15)
        assert not thread.is_alive()
    finally:
        for p in patches:
            p.stop()

    run_end = [e for e in _run_events(r) if e["type"] == "run_end"]
    assert len(run_end) == 1
    assert run_end[0]["status"] == "success"
    assert run_end[0]["completion_reason"] != SHUTDOWN_COMPLETION_REASON
