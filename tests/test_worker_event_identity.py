"""The Redis queue and the active Mongo dispatch both bind event ownership."""

from unittest.mock import Mock

import pytest

from scheduler.utils.worker_event_identity import InvalidWorkerEvent, validate_worker_event


def _assigned():
    return {
        "_id": "run-fixture",
        "job_id": "job-fixture",
        "domain": "blue",
        "worker_id": "worker-fixture",
        "dispatch_generation": "new-assignment",
    }


def _payload(event_type="run_end", **overrides):
    data = _assigned()
    data["run_id"] = data.pop("_id")
    return {**data, "type": event_type, "status": "success", **overrides}


def _database(status):
    db = Mock()
    db.job_runs.find_one.side_effect = lambda query, _: {"status": status} if query == _assigned() else None
    return db


@pytest.mark.parametrize("state", ["dispatched", "running", "success"])
def test_completion_and_replay_of_current_assignment(state):
    assert validate_worker_event(_database(state), "blue", _payload()) == _assigned()


def test_queue_domain_is_checked_before_mongo():
    db = _database("running")
    with pytest.raises(InvalidWorkerEvent):
        validate_worker_event(db, "green", _payload())
    db.job_runs.find_one.assert_not_called()


@pytest.mark.parametrize(
    "overrides",
    [
        {"worker_id": "different-worker"},
        {"run_id": "different-run"},
        {"job_id": "different-job"},
        {"dispatch_generation": "old-assignment"},
        {"dispatch_generation": None},
        {"status": "running"},
    ],
)
def test_mismatched_unknown_or_stale_assignment_is_rejected(overrides):
    with pytest.raises(InvalidWorkerEvent):
        validate_worker_event(_database("running"), "blue", _payload(**overrides))


@pytest.mark.parametrize("event_type", ["run_start", "run_end", "artifact_emitted"])
def test_requeued_run_is_not_active(event_type):
    with pytest.raises(InvalidWorkerEvent):
        validate_worker_event(_database("pending"), "blue", _payload(event_type))


def test_artifact_only_from_active_dispatch():
    assert validate_worker_event(_database("running"), "blue", _payload("artifact_emitted")) == _assigned()
    with pytest.raises(InvalidWorkerEvent):
        validate_worker_event(_database("success"), "blue", _payload("artifact_emitted"))
