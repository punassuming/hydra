"""Tests for run-event ingestion hardening.

Covers idempotency, anomalous ordering, and crash-recovery semantics for
scheduler/run_events.py.  All tests use in-memory mocks to avoid requiring
live Redis or MongoDB connections.
"""

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest
from runqueue_fakes import FakeMongo, FakeRedis

from scheduler import pipelines, run_events
from scheduler.models.job_run import TERMINAL_STATES
from scheduler.run_events import (
    RETRY_BACKOFF_CAP_SECONDS,
    RUN_EVENT_MAX_ATTEMPTS,
    _apply_retry_jitter,
    _compute_retry_backoff_delay,
    _handle_event,
    _handle_run_end,
    _handle_run_start,
    _move_due_retries,
    _process_one,
    _recover_staging_events,
    run_event_loop,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run_start_payload(run_id="r1", job_id="j1", domain="prod", attempt=1):
    return {
        "type": "run_start",
        "run_id": run_id,
        "job_id": job_id,
        "domain": domain,
        "worker_id": "w1",
        "start_ts": datetime.now(timezone.utc).timestamp(),
        "scheduled_ts": datetime.now(timezone.utc).timestamp(),
        "attempt": attempt,
    }


def _run_end_payload(run_id="r1", job_id="j1", domain="prod", status="success"):
    return {
        "type": "run_end",
        "run_id": run_id,
        "job_id": job_id,
        "domain": domain,
        "worker_id": "w1",
        "end_ts": datetime.now(timezone.utc).timestamp(),
        "status": status,
        "returncode": 0 if status == "success" else 1,
    }


def _make_db(existing_doc=None):
    """Return a minimal mock MongoDB database."""
    db = MagicMock()
    db.job_runs.find_one.return_value = existing_doc
    db.job_runs.update_one.return_value = SimpleNamespace(matched_count=1, upserted_id=None)
    db.job_runs.insert_one.return_value = SimpleNamespace(inserted_id="r1")
    db.job_definitions.find_one.return_value = None
    return db


# ---------------------------------------------------------------------------
# Retry backoff
# ---------------------------------------------------------------------------

class TestComputeRetryBackoffDelay:
    def test_zero_base_delay_stays_zero_regardless_of_attempt(self):
        assert _compute_retry_backoff_delay(0, retry_attempt=1) == 0
        assert _compute_retry_backoff_delay(0, retry_attempt=5) == 0

    def test_first_retry_keeps_unmodified_base_delay(self):
        assert _compute_retry_backoff_delay(10, retry_attempt=1) == 10

    def test_delay_doubles_per_subsequent_attempt(self):
        assert _compute_retry_backoff_delay(10, retry_attempt=2) == 20
        assert _compute_retry_backoff_delay(10, retry_attempt=3) == 40
        assert _compute_retry_backoff_delay(10, retry_attempt=4) == 80

    def test_delay_is_capped(self):
        assert _compute_retry_backoff_delay(10, retry_attempt=20) == RETRY_BACKOFF_CAP_SECONDS


class TestApplyRetryJitter:
    def test_zero_delay_stays_zero(self):
        assert _apply_retry_jitter(0, rng=lambda: 0.99) == 0

    def test_midpoint_rng_leaves_delay_unchanged(self):
        assert _apply_retry_jitter(100, rng=lambda: 0.5) == 100

    def test_extremes_stay_within_the_configured_fraction(self):
        from scheduler.run_events import RETRY_JITTER_FRACTION

        low = _apply_retry_jitter(100, rng=lambda: 0.0)
        high = _apply_retry_jitter(100, rng=lambda: 0.999999)
        assert low == round(100 * (1 - RETRY_JITTER_FRACTION))
        assert high == round(100 * (1 + RETRY_JITTER_FRACTION))

    def test_never_exceeds_the_cap(self):
        assert _apply_retry_jitter(RETRY_BACKOFF_CAP_SECONDS, rng=lambda: 0.999999) == RETRY_BACKOFF_CAP_SECONDS

    def test_disabled_when_fraction_is_zero(self, monkeypatch):
        monkeypatch.setattr("scheduler.utils.retry.RETRY_JITTER_FRACTION", 0.0)
        assert _apply_retry_jitter(100, rng=lambda: 0.0) == 100

    def test_actually_varies_with_the_default_rng(self):
        samples = {_apply_retry_jitter(100) for _ in range(200)}
        assert len(samples) > 1


# ---------------------------------------------------------------------------
# run_start idempotency
# ---------------------------------------------------------------------------

class TestHandleRunStartIdempotency:
    """run_start events must be safe to deliver more than once."""

    def test_first_run_start_inserts_document(self):
        db = _make_db(existing_doc=None)
        upsert_result = SimpleNamespace(matched_count=0, upserted_id="r1")
        db.job_runs.update_one.return_value = upsert_result
        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op"):
            _handle_run_start(_run_start_payload())
        db.job_runs.update_one.assert_called_once()
        _, kwargs = db.job_runs.update_one.call_args
        assert kwargs.get("upsert") is True
        # $setOnInsert must be the only operator used (not $set)
        args = db.job_runs.update_one.call_args[0]
        update_op = args[1]
        assert "$setOnInsert" in update_op
        assert "$set" not in update_op

    def test_duplicate_run_start_is_noop(self):
        """A second run_start for the same run_id must not overwrite the document."""
        # matched_count > 0 means the document already existed
        existing = {"_id": "r1", "status": "running"}
        db = _make_db(existing_doc=existing)
        already_exists = SimpleNamespace(matched_count=1, upserted_id=None)
        db.job_runs.update_one.return_value = already_exists
        db.job_runs.find_one.return_value = existing

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op") as mock_op:
            _handle_run_start(_run_start_payload())

        # append_worker_op must NOT be called — the duplicate is silently dropped
        mock_op.assert_not_called()

    def test_duplicate_run_start_after_terminal_run_end(self):
        """A replayed run_start after run_end has marked the run terminal must be ignored."""
        existing = {"_id": "r1", "status": "success"}
        db = _make_db(existing_doc=existing)
        already_exists = SimpleNamespace(matched_count=1, upserted_id=None)
        db.job_runs.update_one.return_value = already_exists
        db.job_runs.find_one.return_value = existing

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op") as mock_op:
            _handle_run_start(_run_start_payload())

        mock_op.assert_not_called()

    def test_run_start_missing_run_id_is_silently_dropped(self):
        db = _make_db()
        with patch("scheduler.run_events.get_db", return_value=db):
            _handle_run_start({"type": "run_start", "job_id": "j1"})
        db.job_runs.update_one.assert_not_called()

    def test_run_start_missing_job_id_is_silently_dropped(self):
        db = _make_db()
        with patch("scheduler.run_events.get_db", return_value=db):
            _handle_run_start({"type": "run_start", "run_id": "r1"})
        db.job_runs.update_one.assert_not_called()


# ---------------------------------------------------------------------------
# run_end idempotency
# ---------------------------------------------------------------------------

class TestHandleRunEndIdempotency:
    """run_end events must be safe to deliver more than once and must not
    re-trigger post-run actions (retries, webhooks) on replay."""

    def test_normal_run_end_updates_document(self):
        existing = {"_id": "r1", "status": "running", "start_ts": datetime.now(timezone.utc)}
        db = _make_db(existing_doc=existing)
        db.job_runs.update_one.return_value = SimpleNamespace(matched_count=1, upserted_id=None)

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op"), \
             patch("scheduler.run_events._trigger_dependents"):
            _handle_run_end(_run_end_payload(status="success"))

        transition, completion = db.job_runs.update_one.call_args_list
        update_filter, update = transition.args
        assert update["$set"]["completion_followup"]["phase"] == "post"
        assert completion.args[1] == {"$unset": {"completion_followup": ""}}
        # Must guard against updating a run already in a terminal state
        assert "$nin" in update_filter.get("status", {})

    def test_duplicate_run_end_for_terminal_run_is_ignored(self):
        """A replayed run_end for a run already in a terminal state must not
        re-trigger post-run actions."""
        existing = {"_id": "r1", "status": "success", "start_ts": datetime.now(timezone.utc)}
        db = _make_db(existing_doc=existing)

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op") as mock_op, \
             patch("scheduler.run_events._trigger_dependents") as mock_trigger:
            _handle_run_end(_run_end_payload(status="success"))

        # Neither side-effect should fire on a duplicate
        mock_op.assert_not_called()
        mock_trigger.assert_not_called()
        db.job_runs.update_one.assert_not_called()

    def test_duplicate_run_end_for_failed_run_does_not_retry(self):
        """A replayed failed run_end must not enqueue another retry."""
        existing = {"_id": "r1", "status": "failed", "start_ts": datetime.now(timezone.utc)}
        db = _make_db(existing_doc=existing)

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op") as mock_op, \
             patch("scheduler.run_events._enqueue_job_for_retry") as mock_retry:
            _handle_run_end(_run_end_payload(status="failed"))

        mock_retry.assert_not_called()
        mock_op.assert_not_called()

    def test_timed_out_run_is_eligible_for_scheduler_retry(self):
        existing = {"_id": "r1", "status": "running", "start_ts": datetime.now(timezone.utc)}
        db = _make_db(existing_doc=existing)
        db.job_runs.update_one.return_value = SimpleNamespace(matched_count=1, upserted_id=None)
        db.job_definitions.find_one.return_value = {"max_retries": 1, "retry_delay_seconds": 0, "priority": 5}

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op"), \
             patch("scheduler.run_events._enqueue_job_for_retry") as mock_retry:
            _handle_run_end(_run_end_payload(status="timed_out"))

        mock_retry.assert_called_once()

    def test_scheduler_retry_delay_backs_off_on_second_attempt(self):
        """The first retry keeps its configured base delay; a later retry backs off."""
        existing = {"_id": "r1", "status": "running", "start_ts": datetime.now(timezone.utc)}
        db = _make_db(existing_doc=existing)
        db.job_runs.update_one.return_value = SimpleNamespace(matched_count=1, upserted_id=None)
        db.job_definitions.find_one.return_value = {"max_retries": 3, "retry_delay_seconds": 10, "priority": 5}

        payload = _run_end_payload(status="timed_out")
        payload["retry_attempt"] = 1  # this run was itself the first retry; about to enqueue the second

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op"), \
             patch("scheduler.run_events._enqueue_job_for_retry") as mock_retry:
            _handle_run_end(payload)

        mock_retry.assert_called_once()
        _, kwargs = mock_retry.call_args
        assert kwargs["retry_attempt"] == 2
        # 10s base doubled once for the 2nd retry, then jittered +/-20%.
        assert 16 <= kwargs["delay_seconds"] <= 24

    def test_run_end_missing_run_id_is_silently_dropped(self):
        db = _make_db()
        with patch("scheduler.run_events.get_db", return_value=db):
            _handle_run_end({"type": "run_end", "status": "success"})
        db.job_runs.find_one.assert_not_called()


# ---------------------------------------------------------------------------
# Out-of-order delivery
# ---------------------------------------------------------------------------

class TestRunEndBeforeRunStart:
    """run_end arriving before a persisted run_start must create a fallback
    document and still fire post-run actions exactly once."""

    def test_fallback_doc_created_when_run_start_missing(self):
        db = _make_db(existing_doc=None)  # No existing document
        db.job_runs.update_one.return_value = SimpleNamespace(matched_count=0, upserted_id=None)

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op"), \
             patch("scheduler.run_events._trigger_dependents"):
            _handle_run_end(_run_end_payload(status="success"))

        # insert_one must be called to create the fallback document
        db.job_runs.insert_one.assert_called_once()
        inserted = db.job_runs.insert_one.call_args[0][0]
        assert inserted["_id"] == "r1"
        assert inserted["status"] == "success"

    def test_post_run_actions_fire_for_out_of_order_success(self):
        db = _make_db(existing_doc=None)
        db.job_runs.update_one.return_value = SimpleNamespace(matched_count=0, upserted_id=None)

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op"), \
             patch("scheduler.run_events._trigger_dependents") as mock_trigger:
            _handle_run_end(_run_end_payload(status="success"))

        mock_trigger.assert_called_once()

    def test_concurrent_insert_on_fallback_is_handled_gracefully(self):
        """If insert_one raises DuplicateKeyError (concurrent run_start), the
        handler must not raise and must skip post-run actions."""
        from pymongo.errors import DuplicateKeyError

        existing = {"_id": "r1", "status": "success"}
        db = _make_db(existing_doc=None)
        db.job_runs.insert_one.side_effect = DuplicateKeyError("dup")
        # After the race, the concurrent run_start made the doc terminal
        db.job_runs.find_one.side_effect = [None, existing]

        with patch("scheduler.run_events.get_db", return_value=db), \
             patch("scheduler.run_events.append_worker_op") as mock_op, \
             patch("scheduler.run_events._trigger_dependents") as mock_trigger:
            # Must not raise
            _handle_run_end(_run_end_payload(status="success"))

        mock_trigger.assert_not_called()
        mock_op.assert_not_called()


# ---------------------------------------------------------------------------
# TERMINAL_STATES constant
# ---------------------------------------------------------------------------

class TestTerminalStates:
    def test_terminal_states_contains_expected_values(self):
        assert "success" in TERMINAL_STATES
        assert "failed" in TERMINAL_STATES
        assert "timed_out" in TERMINAL_STATES

    def test_running_not_in_terminal_states(self):
        assert "running" not in TERMINAL_STATES
        assert "pending" not in TERMINAL_STATES
        assert "dispatched" not in TERMINAL_STATES


# ---------------------------------------------------------------------------
# Staging-queue crash recovery
# ---------------------------------------------------------------------------

class TestRecoverStagingEvents:
    """_recover_staging_events() must move events from processing queues back
    to the front of their source queues so they are handled next after a restart."""

    def test_no_staging_queues_returns_zero(self):
        assert _recover_staging_events(FakeRedis()) == 0

    def test_staged_events_go_back_to_the_front_in_order(self):
        r = FakeRedis()
        r.rpush("run_events:prod", "newer")
        r.rpush("run_events:prod:processing", "a", "b")
        assert _recover_staging_events(r) == 2
        assert r.lrange("run_events:prod", 0, -1) == ["a", "b", "newer"]
        assert not r.exists("run_events:prod:processing")


def _event(run_id):
    return json.dumps({"type": "run_start", "run_id": run_id, "job_id": "j1"})


class TestRunEventQueue:
    """Events are handled oldest first; a failing handler leads to retries with backoff, then a dead list."""

    @pytest.fixture(autouse=True)
    def assigned_identity(self, monkeypatch):
        monkeypatch.setattr(run_events, "get_db", lambda: None)
        monkeypatch.setattr(run_events, "validate_worker_event", lambda _db, _domain, event: {"_id": event["run_id"]})

    def test_events_are_handled_oldest_first(self):
        r = FakeRedis()
        r.rpush("run_events:prod", _event("r1"), _event("r2"))
        seen = []
        with patch("scheduler.run_events._handle_event", side_effect=lambda p, **_: seen.append(p["run_id"])):
            while _process_one(r, "prod"):
                pass
        assert seen == ["r1", "r2"]
        assert not r.exists("run_events:prod:processing")

    def test_a_failed_event_is_kept_for_retry_not_dropped(self):
        r = FakeRedis()
        r.rpush("run_events:prod", _event("r1"))
        with patch("scheduler.run_events._handle_event", side_effect=RuntimeError("mongo down")):
            assert _process_one(r, "prod")
        assert not r.exists("run_events:prod:processing")
        [member] = r.zrange("run_events:prod:retry", 0, -1)
        wrapper = json.loads(member)["__retry__"]
        assert wrapper["attempts"] == 1 and "mongo down" in wrapper["last_error"]
        assert wrapper["event"]["run_id"] == "r1"

    def test_a_due_retry_goes_back_to_the_front_and_is_handled_unwrapped(self):
        r = FakeRedis()
        r.rpush("run_events:prod", _event("r1"))
        with patch("scheduler.run_events._handle_event", side_effect=RuntimeError("blip")):
            _process_one(r, "prod")
        r.rpush("run_events:prod", _event("r2"))
        assert _move_due_retries(r, "prod", now=time.time() + 3600) == 1
        seen = []
        with patch("scheduler.run_events._handle_event", side_effect=lambda p, **_: seen.append(p)):
            while _process_one(r, "prod"):
                pass
        assert [p["run_id"] for p in seen] == ["r1", "r2"] and "__retry__" not in seen[0]
        assert r.zcard("run_events:prod:retry") == 0

    def test_a_retry_waits_for_its_backoff(self):
        r = FakeRedis()
        r.rpush("run_events:prod", _event("r1"))
        with patch("scheduler.run_events._handle_event", side_effect=RuntimeError("blip")):
            _process_one(r, "prod")
        assert _move_due_retries(r, "prod", now=time.time() - 10) == 0
        assert r.zcard("run_events:prod:retry") == 1

    def test_an_event_that_keeps_failing_is_parked_on_the_dead_list(self):
        r = FakeRedis()
        r.rpush("run_events:prod", _event("r1"))
        with patch("scheduler.run_events._handle_event", side_effect=RuntimeError("bad data")), \
             patch("scheduler.run_events.metrics.inc") as inc:
            for _ in range(RUN_EVENT_MAX_ATTEMPTS):
                _move_due_retries(r, "prod", now=time.time() + 10**6)
                assert _process_one(r, "prod")
        assert r.zcard("run_events:prod:retry") == 0
        [parked] = r.lrange("run_events:prod:dead", 0, -1)
        assert json.loads(parked)["__retry__"]["attempts"] == RUN_EVENT_MAX_ATTEMPTS
        inc.assert_called_once()

    def test_malformed_payload_is_dropped(self):
        r = FakeRedis()
        r.rpush("run_events:prod", "not json")
        assert _process_one(r, "prod")
        assert not r.exists("run_events:prod") and not r.exists("run_events:prod:processing")


class TestRunEventLoop:
    def test_loop_processes_event_and_clears_staging(self):
        r = FakeRedis()
        r.sadd("hydra:domains", "prod")
        r.rpush("run_events:prod", _event("r1"))
        stop = threading.Event()
        processed = []

        def fake_handle(payload, **_):
            processed.append(payload)
            stop.set()

        with patch("scheduler.run_events.get_redis", return_value=r), \
             patch("scheduler.run_events.get_db", return_value=FakeMongo()), \
             patch("scheduler.run_events.validate_worker_event", return_value={"_id": "r1"}), \
             patch("scheduler.run_events._handle_event", side_effect=fake_handle):
            t = threading.Thread(target=run_event_loop, args=(stop,))
            t.start()
            t.join(timeout=3)

        assert [p["run_id"] for p in processed] == ["r1"]
        assert not r.exists("run_events:prod:processing")


def test_handle_event_logs_unknown_type():
    """Unknown event types should log a warning rather than being silently dropped."""
    import logging

    with patch("scheduler.run_events.log") as mock_log:
        _handle_event({"type": "totally_unknown"})
        mock_log.warning.assert_called_once()
        assert "Unknown run event type" in mock_log.warning.call_args[0][0]



def _due_followup(db, run_id="r1"):
    db.job_runs.update_one(
        {"_id": run_id}, {"$set": {"completion_followup.next_at": datetime.now(timezone.utc) - timedelta(seconds=1)}}
    )


def test_pipeline_followup_is_recovered_even_if_original_redis_event_is_gone(monkeypatch):
    generation = "78ff482050e64f80b826ea7b425a64c54"
    db = FakeMongo(runs=[{
        "_id": "r1", "job_id": "j1", "domain": "prod", "worker_id": "w1", "dispatch_generation": generation,
        "status": "running", "pipeline_run_id": "pipeline-r1",
    }])
    r = FakeRedis()
    monkeypatch.setattr(run_events, "get_db", lambda: db)
    monkeypatch.setattr(run_events, "get_redis", lambda: r)
    monkeypatch.setattr(run_events, "append_worker_op", lambda **kwargs: None)
    payload = {**_run_end_payload(), "dispatch_generation": generation}
    r.rpush("run_events:prod", json.dumps(payload))
    with patch.object(pipelines, "advance", side_effect=[RuntimeError("transient"), "success"]) as advance:
        assert _process_one(r, "prod")
        stored = db.job_runs.find_one({"_id": "r1"})
        assert stored["status"] == "success"
        assert stored["completion_followup"]["phase"] == "pipeline"
        assert not r.llen("run_events:prod") and not r.llen("run_events:prod:processing")
        _due_followup(db)
        run_events._reconcile_run_followups(db)
        assert "completion_followup" not in db.job_runs.find_one({"_id": "r1"})
        _handle_run_end(payload)
        assert advance.call_args_list == [call(r, db, "pipeline-r1"), call(r, db, "pipeline-r1")]


def test_partial_dependents_fanout_is_recovered_without_duplicate_runs(monkeypatch):
    db = FakeMongo(
        jobs=[{"_id": x, "domain": "prod", "depends_on": ["j1"], "schedule": {"enabled": True}} for x in ("first", "second")],
        runs=[{"_id": "r1", "job_id": "j1", "domain": "prod", "status": "running"}],
    )
    r = FakeRedis()
    monkeypatch.setattr(run_events, "get_db", lambda: db)
    monkeypatch.setattr(run_events, "get_redis", lambda: r)
    monkeypatch.setattr(run_events, "append_worker_op", lambda **kwargs: None)
    insert = db.job_runs.insert_one
    failed = False

    def flaky_insert(doc):
        nonlocal failed
        if doc["job_id"] == "second" and not failed:
            failed = True
            raise RuntimeError("transient")
        return insert(doc)

    monkeypatch.setattr(db.job_runs, "insert_one", flaky_insert)
    _handle_run_end(_run_end_payload())
    assert [d["job_id"] for d in db.job_runs.find({"upstream_run_id": "r1"})] == ["first"]
    _due_followup(db)
    run_events._reconcile_run_followups(db)
    rows = db.job_runs.find({"upstream_run_id": "r1"})
    assert [d["job_id"] for d in rows] == ["first", "second"]
    assert set(r.zrange("job_queue:prod:pending", 0, -1)) == {d["_id"] for d in rows}


def test_pipeline_does_not_settle_a_failed_task_while_its_retry_is_owed(monkeypatch):
    db = FakeMongo(
        jobs=[{"_id": "j1", "domain": "prod", "max_retries": 1}],
        runs=[{"_id": "r1", "job_id": "j1", "domain": "prod", "status": "running",
               "pipeline_run_id": "pipeline-r1", "pipeline_task": "flaky"}],
    )
    r = FakeRedis()
    monkeypatch.setattr(run_events, "get_db", lambda: db)
    monkeypatch.setattr(run_events, "get_redis", lambda: r)
    monkeypatch.setattr(run_events, "append_worker_op", lambda **kwargs: None)

    with patch.object(run_events, "_enqueue_job_for_retry", side_effect=RuntimeError("not yet possible")):
        _handle_run_end(_run_end_payload(status="failed"))
    assert db.job_runs.find_one({"_id": "r1"})["status"] == "failed"
    assert pipelines._latest_run(db, "r1")["status"] == "running"
    assert not db.job_runs.find({"retry_of": "r1"})

    _due_followup(db)
    with patch.object(run_events.metrics, "record_retry", side_effect=RuntimeError("interrupted after enqueue")):
        run_events._reconcile_run_followups(db)
    retries = db.job_runs.find({"retry_of": "r1"})
    assert len(retries) == 1
    assert pipelines._latest_run(db, "r1")["_id"] == retries[0]["_id"]

    _due_followup(db)
    with patch.object(pipelines, "advance") as advance:
        run_events._reconcile_run_followups(db)
    assert len(db.job_runs.find({"retry_of": "r1"})) == 1
    advance.assert_called_once_with(r, db, "pipeline-r1")
    assert "completion_followup" not in db.job_runs.find_one({"_id": "r1"})



def test_assigned_event_losing_its_generation_before_processing_never_falls_back(monkeypatch):
    originally_assigned = {"_id": "r1", "job_id": "j1", "domain": "prod", "worker_id": "w1", "dispatch_generation": "old"}
    db = FakeMongo(runs=[{**originally_assigned, "dispatch_generation": "new", "status": "dispatched"}])
    monkeypatch.setattr(run_events, "get_db", lambda: db)

    _handle_run_start(_run_start_payload(), originally_assigned)
    _handle_run_end(_run_end_payload(), originally_assigned)
    assert db.job_runs.find_one({"_id": "r1"})["status"] == "dispatched"
    assert len(db.job_runs.find()) == 1


def test_busy_event_domain_does_not_starve_another(monkeypatch):
    r = FakeRedis()
    r.sadd("hydra:domains", "busy", "quiet")
    stop = threading.Event()
    served = []

    def process(_r, domain):
        served.append(domain)
        if len(served) == 4:
            stop.set()
        return True

    monkeypatch.setattr(run_events, "get_redis", lambda: r)
    monkeypatch.setattr(run_events, "get_db", FakeMongo)
    monkeypatch.setattr(run_events, "_process_one", process)
    run_event_loop(stop)
    assert served == ["busy", "quiet", "busy", "quiet"]


def test_exhausted_completion_stays_visible_but_stops_automatic_followups(monkeypatch):
    db = FakeMongo(
        jobs=[{"_id": "j1", "domain": "prod", "max_retries": 1}],
        runs=[{"_id": "r1", "job_id": "j1", "domain": "prod", "status": "running",
               "pipeline_run_id": "pipeline-r1", "pipeline_task": "flaky"}],
    )
    r = FakeRedis()
    monkeypatch.setattr(run_events, "get_db", lambda: db)
    monkeypatch.setattr(run_events, "get_redis", lambda: r)
    monkeypatch.setattr(run_events, "append_worker_op", lambda **kwargs: None)
    monkeypatch.setattr(run_events, "_FOLLOWUP_MAX_ATTEMPTS", 2)
    with patch.object(run_events, "_enqueue_job_for_retry", side_effect=RuntimeError("persistent failure")) as retry:
        _handle_run_end(_run_end_payload(status="failed"))
        _due_followup(db)
        run_events._reconcile_run_followups(db)
        run_events._reconcile_run_followups(db)
        _handle_run_end(_run_end_payload(status="failed"))
    assert retry.call_count == 2
    plan = db.job_runs.find_one({"_id": "r1"})["completion_followup"]
    assert plan["attempts"] == 2 and plan["phase"] == "post" and "next_at" not in plan
    assert pipelines._latest_run(db, "r1")["status"] == "failed"
