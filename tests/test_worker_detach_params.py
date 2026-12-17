import json
from unittest.mock import patch

from runqueue_fakes import FakeMongo, FakeRedis

from scheduler.api.workers import _requeue_worker_queue


def _detach(envelopes, runs=None, jobs=None):
    r = FakeRedis()
    db = FakeMongo(jobs=jobs or [], runs=runs or [])
    for envelope in envelopes:
        r.rpush("job_queue:prod:worker-1", json.dumps(envelope))
    with patch("scheduler.api.workers.get_db", return_value=db):
        count = _requeue_worker_queue(r, "prod", "worker-1")
    return count, r, db


def test_detach_requeue_returns_the_run_to_pending_with_its_params():
    run = {
        "_id": "run-1",
        "job_id": "job-1",
        "domain": "prod",
        "status": "dispatched",
        "worker_id": "worker-1",
        "priority": 7,
        "params": {"FOO": "bar"},
    }
    count, r, db = _detach([{"run_id": "run-1", "job_id": "job-1", "job": {"priority": 7}}], runs=[run])

    assert count == 1
    doc = db.job_runs.find_one({"_id": "run-1"})
    assert doc["status"] == "pending" and doc["worker_id"] is None and doc["params"] == {"FOO": "bar"}
    assert doc["requeue_reason"] == "worker_detached"
    assert r.zscore("job_queue:prod:pending", "run-1") == 7.0
    assert r.llen("job_queue:prod:worker-1") == 0


def test_detach_requeue_preserves_run_params_of_an_older_envelope():
    envelope = {"job_id": "job-1", "job": {"priority": 7}, "params": {"FOO": "bar"}, "enqueued_ts": 5.0}
    count, r, db = _detach([envelope], jobs=[{"_id": "job-1", "domain": "prod", "priority": 7}])

    assert count == 1
    [run] = db.job_runs.find({"job_id": "job-1"})
    assert run["params"] == {"FOO": "bar"} and run["enqueue_reason"] == "worker_detached"
    assert r.zscore("job_queue:prod:pending", run["_id"]) == 7.0
    assert r.llen("job_queue:prod:worker-1") == 0
