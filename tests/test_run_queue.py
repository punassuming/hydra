"""The run queue: run documents at enqueue, dispatch by run id, durable retries, reconcile and legacy entries."""

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from runqueue_fakes import FakeMongo, FakeRedis

from scheduler import run_events
from scheduler.scheduler import _adopt_legacy_backfill, scheduling_loop
from scheduler.utils import failover, run_queue

UTC = timezone.utc


def make_job(job_id="j1", **extra):
    return {"_id": job_id, "name": job_id, "user": "u", "domain": "prod", "priority": 5, "executor": {"type": "shell"}, **extra}


@pytest.fixture
def env():
    r = FakeRedis()
    db = FakeMongo(jobs=[make_job()])
    return r, db


def worker(wid="w1"):
    return {"worker_id": wid, "current_running": 0, "max_concurrency": 4, "tags": [], "os": "linux", "capabilities": ["shell"]}


def dispatch_once(r, db, workers=None, passes=1):
    """Run ``passes`` passes of the scheduling loop against the fakes."""
    stop = threading.Event()
    real_bzpopmax = r.bzpopmax
    calls = {"n": 0}

    def bzpopmax(keys, timeout=2):
        calls["n"] += 1
        if calls["n"] > passes:
            stop.set()
            return None
        return real_bzpopmax(keys, timeout)

    r.bzpopmax = bzpopmax
    with (
        patch("scheduler.scheduler.get_redis", return_value=r),
        patch("scheduler.scheduler.get_db", return_value=db),
        patch("scheduler.scheduler.time.sleep"),
        patch("scheduler.scheduler.list_online_workers", return_value=list(workers or [])),
        patch("scheduler.scheduler._resolve_credential_refs", side_effect=lambda job, _db: job),
        patch("scheduler.scheduler.append_worker_op"),
        patch("scheduler.scheduler.event_bus"),
    ):
        scheduling_loop(stop)
    r.bzpopmax = real_bzpopmax


def envelopes(r, wid="w1"):
    return [json.loads(x) for x in r.lrange(f"job_queue:prod:{wid}", 0, -1)]


# ------------------------------------------------------------------------------------------------- enqueue


def test_enqueue_records_a_pending_run_before_queueing_its_id(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run", params={"A": 1})
    doc = db.job_runs.find_one({"_id": run_id})
    assert doc["status"] == "pending" and doc["job_id"] == "j1" and doc["params"] == {"A": "1"}
    assert doc["enqueue_reason"] == "manual_run" and doc["start_ts"] is None
    assert r.zscore("job_queue:prod:pending", run_id) == 5.0
    assert "prod" in r.smembers("hydra:domains")


def test_two_triggers_of_one_job_are_two_runs_with_their_own_params(env):
    r, db = env
    a = run_queue.enqueue_run(r, db, make_job(), reason="manual_run", params={"DAY": "1"})
    b = run_queue.enqueue_run(r, db, make_job(), reason="manual_run", params={"DAY": "2"})
    assert a != b and r.zcard("job_queue:prod:pending") == 2
    assert {db.job_runs.find_one({"_id": x})["params"]["DAY"] for x in (a, b)} == {"1", "2"}


def test_a_run_with_a_future_not_before_waits_on_the_delayed_set(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="retry", not_before=time.time() + 60)
    assert r.zscore("job_queue:prod:pending", run_id) is None
    assert r.zscore("run_delayed:prod", run_id) is not None
    assert run_queue.promote_due(r, db, "prod") == 0
    assert run_queue.promote_due(r, db, "prod", now=time.time() + 61) == 1
    assert r.zscore("job_queue:prod:pending", run_id) == 5.0 and r.zcard("run_delayed:prod") == 0


def test_a_run_is_still_recorded_when_redis_is_down(env):
    r, db = env

    def broken(*a, **k):
        raise ConnectionError("redis down")

    r.zadd = broken
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    assert db.job_runs.find_one({"_id": run_id})["status"] == "pending"


# ------------------------------------------------------------------------------------------------ dispatch


def test_dispatch_claims_the_run_and_sends_its_id_and_params(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run", params={"A": "1"})
    dispatch_once(r, db, [worker()])
    [env_] = envelopes(r)
    assert env_["run_id"] == run_id and env_["job_id"] == "j1" and env_["params"] == {"A": "1"}
    doc = db.job_runs.find_one({"_id": run_id})
    assert doc["status"] == "dispatched" and doc["worker_id"] == "w1" and doc["dispatched_ts"] is not None


def test_a_scheduled_run_is_dispatched_with_its_run_dates(env):
    r, db = env
    tick = datetime(2026, 3, 4, 5, 0, tzinfo=UTC)
    run_queue.enqueue_run(r, db, make_job(), reason="schedule", tick_ts=tick)
    dispatch_once(r, db, [worker()])
    [env_] = envelopes(r)
    assert env_["params"]["HYDRA_SCHEDULED_TS"] == "2026-03-04T05:00:00+00:00"
    assert env_["params"]["HYDRA_EXECUTION_DATE"] == "2026-03-04"
    assert env_["scheduled_ts"] == tick.timestamp()


def test_a_run_that_is_no_longer_pending_is_not_dispatched(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    db.job_runs.update_one({"_id": run_id}, {"$set": {"status": "running"}})
    dispatch_once(r, db, [worker()])
    assert envelopes(r) == []


def parked(r, run_id):
    """A run waiting on the delayed set, out of the due set, until the reconcile loop moves it back."""
    return r.zscore(run_queue.delayed_key("prod"), run_id) is not None and r.zscore("job_queue:prod:pending", run_id) is None


def test_no_eligible_worker_puts_the_run_back_and_counts_the_miss(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    dispatch_once(r, db, [])
    assert parked(r, run_id)
    assert db.job_runs.find_one({"_id": run_id})["no_worker_count"] == 1
    assert run_queue.promote_due(r, db, "prod", now=time.time() + 60) == 1
    assert r.zscore("job_queue:prod:pending", run_id) is not None


def test_the_wait_before_another_try_grows_with_the_misses_up_to_a_cap(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    db.job_runs.update_one({"_id": run_id}, {"$set": {"no_worker_count": 3}})
    before = time.time()
    dispatch_once(r, db, [])
    assert 4 <= r.zscore(run_queue.delayed_key("prod"), run_id) - before <= 5
    db.job_runs.update_one({"_id": run_id}, {"$set": {"no_worker_count": 500}})
    run_queue.promote_due(r, db, "prod", now=time.time() + 60)
    before = time.time()
    dispatch_once(r, db, [])
    assert 10 <= r.zscore(run_queue.delayed_key("prod"), run_id) - before <= 11


def test_a_run_no_worker_can_take_does_not_hold_up_other_runs_of_its_priority(env):
    """Among runs of equal priority the queue pops the highest id first. A run no worker can take used to go back with
    the same score, so it was popped again on every pass and the runs behind it never went out."""
    r, db = env
    linux = make_job("linux-job", executor={"type": "shell", "script": "echo hi"})
    windows = make_job("windows-job", executor={"type": "batch", "script": "echo hi"}, affinity={"os": ["windows"]})
    db.job_definitions = FakeMongo(jobs=[linux, windows]).job_definitions
    with patch("scheduler.utils.run_queue.new_run_id", side_effect=["aaa-linux", "zzz-windows"]):
        linux_run = run_queue.enqueue_run(r, db, linux, reason="schedule")
        stuck_run = run_queue.enqueue_run(r, db, windows, reason="manual_run")
    dispatch_once(r, db, [worker()], passes=5)
    assert [e["run_id"] for e in envelopes(r)] == [linux_run]
    stuck = db.job_runs.find_one({"_id": stuck_run})
    assert stuck["status"] == "pending" and stuck["no_worker_count"] >= 1


GO_CAPS = ["shell", "external", "http", "sensor"]  # what the Go worker advertises: never python or sql
PY_CAPS = ["shell", "external", "python", "sql", "http", "sensor"]


def go_worker(wid="go1"):
    return {**worker(wid), "capabilities": list(GO_CAPS)}


def py_worker(wid="py1"):
    return {**worker(wid), "capabilities": list(PY_CAPS)}


@pytest.mark.parametrize(
    "executor,affinity",
    [
        ({"type": "python", "code": "print(1)"}, {}),
        ({"type": "sql", "query": "SELECT 1"}, {}),
        ({"type": "sensor", "sensor_type": "sql", "target": "SELECT 1"}, {}),
        # A hand-written executor_types list that leaves out the job's own type must not let it through.
        ({"type": "python", "code": "print(1)"}, {"executor_types": ["shell"]}),
        ({"type": "sql", "query": "SELECT 1"}, {"executor_types": ["shell"]}),
    ],
)
def test_python_and_sql_runs_stay_pending_with_only_go_workers(env, executor, affinity):
    r, db = env
    job = make_job(executor=executor, affinity=affinity)
    db.job_definitions = FakeMongo(jobs=[job]).job_definitions
    run_id = run_queue.enqueue_run(r, db, job, reason="manual_run")
    dispatch_once(r, db, [go_worker()])
    assert envelopes(r, "go1") == []
    assert parked(r, run_id)
    doc = db.job_runs.find_one({"_id": run_id})
    assert doc["status"] == "pending" and doc["no_worker_count"] == 1


@pytest.mark.parametrize(
    "executor",
    [{"type": "python", "code": "print(1)"}, {"type": "sql", "query": "SELECT 1"}, {"type": "sensor", "sensor_type": "sql"}],
)
def test_python_and_sql_runs_go_to_the_python_worker_in_a_mixed_pool(env, executor):
    r, db = env
    job = make_job(executor=executor)
    db.job_definitions = FakeMongo(jobs=[job]).job_definitions
    run_id = run_queue.enqueue_run(r, db, job, reason="manual_run")
    dispatch_once(r, db, [go_worker(), py_worker()])
    assert envelopes(r, "go1") == []
    [env_] = envelopes(r, "py1")
    assert env_["run_id"] == run_id


@pytest.mark.parametrize(
    "executor", [{"type": "shell", "script": "echo hi"}, {"type": "sensor", "sensor_type": "http", "target": "http://x"}]
)
def test_shell_and_http_sensor_runs_still_go_to_a_go_worker(env, executor):
    r, db = env
    job = make_job(executor=executor)
    db.job_definitions = FakeMongo(jobs=[job]).job_definitions
    run_id = run_queue.enqueue_run(r, db, job, reason="manual_run")
    dispatch_once(r, db, [go_worker()])
    [env_] = envelopes(r, "go1")
    assert env_["run_id"] == run_id


def test_overlap_queue_holds_a_run_while_another_run_of_the_job_is_active(env):
    r, db = env
    db.job_definitions = FakeMongo(jobs=[make_job(schedule={"overlap_policy": "queue"})]).job_definitions
    first = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    db.job_runs.update_one({"_id": first}, {"$set": {"status": "running"}})
    r.zrem("job_queue:prod:pending", first)
    second = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    dispatch_once(r, db, [worker()])
    assert envelopes(r) == [] and parked(r, second)
    assert db.job_runs.find_one({"_id": second})["no_worker_count"] == 0  # waiting, not starving


def test_a_run_held_by_overlap_queue_does_not_hold_up_other_jobs(env):
    r, db = env
    held_job = make_job("zzz-held", schedule={"overlap_policy": "queue"})
    other_job = make_job("aaa-other")
    db.job_definitions = FakeMongo(jobs=[held_job, other_job]).job_definitions
    with patch("scheduler.utils.run_queue.new_run_id", side_effect=["zzz-1", "zzz-2", "aaa-1"]):
        first = run_queue.enqueue_run(r, db, held_job, reason="manual_run")
        db.job_runs.update_one({"_id": first}, {"$set": {"status": "running"}})
        r.zrem("job_queue:prod:pending", first)
        run_queue.enqueue_run(r, db, held_job, reason="manual_run")
        other = run_queue.enqueue_run(r, db, other_job, reason="manual_run")
    dispatch_once(r, db, [worker()], passes=3)
    assert [e["run_id"] for e in envelopes(r)] == [other]


def test_a_run_of_a_deleted_job_is_dropped(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    db.job_definitions.delete_one({"_id": "j1"})
    dispatch_once(r, db, [worker()])
    assert envelopes(r) == [] and db.job_runs.find_one({"_id": run_id}) is None


def test_an_entry_left_by_an_older_scheduler_is_adopted_with_its_params(env):
    r, db = env
    r.zadd("job_queue:prod:pending", {"j1": 5})
    r.hset("job_enqueue_meta:prod:j1", mapping={"enqueued_ts": "100.0", "reason": "manual_run", "params": '{"A": "1"}'})
    dispatch_once(r, db, [worker()])
    [env_] = envelopes(r)
    assert env_["params"] == {"A": "1"} and env_["enqueue_reason"] == "manual_run"
    doc = db.job_runs.find_one({"_id": env_["run_id"]})
    assert doc["status"] == "dispatched" and doc["job_id"] == "j1"
    assert r.hgetall("job_enqueue_meta:prod:j1") == {}


# --------------------------------------------------------------------------------------------- run events


def start(db, run_id, worker_id="w1", job_id="j1"):
    with patch("scheduler.run_events.get_db", return_value=db), patch("scheduler.run_events.append_worker_op"):
        run_events._handle_run_start(
            {
                "type": "run_start",
                "run_id": run_id,
                "job_id": job_id,
                "worker_id": worker_id,
                "domain": "prod",
                "start_ts": 1000.0,
            }
        )


def test_run_start_moves_the_recorded_run_to_running(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="schedule", tick_ts=datetime(2026, 1, 1, tzinfo=UTC))
    run_queue.claim_run(db, run_id, "w1")
    with patch("scheduler.run_events.get_redis", return_value=r):
        start(db, run_id)
    doc = db.job_runs.find_one({"_id": run_id})
    assert doc["status"] == "running" and doc["worker_id"] == "w1"
    assert doc["scheduled_ts"] == datetime(2026, 1, 1, tzinfo=UTC)  # the tick, not the dispatch time
    assert doc["enqueue_reason"] == "schedule"


def test_run_start_from_an_older_worker_replaces_the_dispatched_record(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run", params={"A": "1"})
    run_queue.claim_run(db, run_id, "w1")
    start(db, "worker-made-id")
    assert db.job_runs.find_one({"_id": run_id}) is None
    doc = db.job_runs.find_one({"_id": "worker-made-id"})
    assert doc["status"] == "running" and doc["params"] == {"A": "1"}


def test_a_retry_is_a_delayed_run_that_keeps_the_params_and_tick(env):
    r, db = env
    tick = datetime(2026, 1, 1, tzinfo=UTC)
    failed = {"_id": "run-1", "params": {"A": "1"}, "tick_ts": tick}
    with patch("scheduler.run_events.get_redis", return_value=r):
        retry_id = run_events._enqueue_job_for_retry("j1", "prod", retry_attempt=1, delay_seconds=30, failed_run=failed, db=db)
    doc = db.job_runs.find_one({"_id": retry_id})
    assert doc["status"] == "pending" and doc["params"] == {"A": "1"} and doc["tick_ts"] == tick
    assert doc["retry_attempt"] == 1 and doc["retry_of"] == "run-1" and doc["enqueue_reason"] == "scheduler_retry_1"
    assert r.zscore("run_delayed:prod", retry_id) is not None  # waits out its delay in Redis, not in a thread


def test_run_end_failure_queues_the_retry_as_a_run(env):
    r, db = env
    db.job_definitions = FakeMongo(jobs=[make_job(max_retries=2, retry_delay_seconds=0)]).job_definitions
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run", params={"A": "1"})
    run_queue.claim_run(db, run_id, "w1")
    with (
        patch("scheduler.run_events.get_db", return_value=db),
        patch("scheduler.run_events.get_redis", return_value=r),
        patch("scheduler.run_events.append_worker_op"),
    ):
        start(db, run_id)
        run_events._handle_run_end(
            {"type": "run_end", "run_id": run_id, "job_id": "j1", "domain": "prod", "status": "failed", "worker_id": "w1"}
        )
    runs = db.job_runs.find({"job_id": "j1"})
    retry = next(d for d in runs if d["_id"] != run_id)
    assert retry["status"] == "pending" and retry["params"] == {"A": "1"} and retry["retry_attempt"] == 1


# ------------------------------------------------------------------------------------- requeue / failover


def test_requeue_envelope_returns_its_run_to_pending(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run", params={"A": "1"})
    r.zrem("job_queue:prod:pending", run_id)
    run_queue.claim_run(db, run_id, "w1")
    assert run_queue.requeue_envelope(r, db, "prod", {"run_id": run_id, "job_id": "j1"}, "worker_detached") == run_id
    doc = db.job_runs.find_one({"_id": run_id})
    assert doc["status"] == "pending" and doc["worker_id"] is None and doc["params"] == {"A": "1"}
    assert r.zscore("job_queue:prod:pending", run_id) is not None


def test_requeue_envelope_from_an_older_scheduler_makes_a_run(env):
    r, db = env
    envelope = {"job_id": "j1", "params": {"FOO": "bar"}, "retry_attempt": 2, "enqueued_ts": 5.0}
    run_id = run_queue.requeue_envelope(r, db, "prod", envelope, "worker_detached")
    doc = db.job_runs.find_one({"_id": run_id})
    assert doc["params"] == {"FOO": "bar"} and doc["retry_attempt"] == 2 and doc["enqueue_reason"] == "worker_detached"


def test_failover_returns_every_run_dispatched_to_the_lost_worker(env):
    r, db = env
    in_list = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    in_memory = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    for run_id in (in_list, in_memory):
        r.zrem("job_queue:prod:pending", run_id)
        run_queue.claim_run(db, run_id, "w1")
    r.rpush("job_queue:prod:w1", json.dumps({"run_id": in_list, "job_id": "j1"}))
    with (
        patch("scheduler.utils.failover.get_redis", return_value=r),
        patch("scheduler.utils.failover.get_db", return_value=db),
        patch("scheduler.utils.failover.append_worker_op"),
        patch("scheduler.utils.failover.event_bus"),
    ):
        failover.requeue_jobs_for_worker("prod:w1")
    for run_id in (in_list, in_memory):
        assert db.job_runs.find_one({"_id": run_id})["status"] == "pending"
        assert r.zscore("job_queue:prod:pending", run_id) is not None
    assert r.llen("job_queue:prod:w1") == 0


def test_cancel_pending_runs_drops_queued_runs_of_a_deleted_job(env):
    r, db = env
    a = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    b = run_queue.enqueue_run(r, db, make_job(), reason="retry", not_before=time.time() + 60)
    running = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    db.job_runs.update_one({"_id": running}, {"$set": {"status": "running"}})
    assert run_queue.cancel_pending_runs(r, db, "j1", "prod") == 2
    assert db.job_runs.find_one({"_id": a}) is None and db.job_runs.find_one({"_id": b}) is None
    assert db.job_runs.find_one({"_id": running}) is not None
    assert r.zscore("job_queue:prod:pending", a) is None and r.zcard("run_delayed:prod") == 0


# ---------------------------------------------------------------------------------------------- reconcile


def test_reconcile_requeues_a_pending_run_redis_lost(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    r.delete("job_queue:prod:pending")  # Redis restarted without its data
    assert run_queue.reconcile_domain(r, db, "prod")["requeued"] == 0  # too recent to tell from a race
    db.job_runs.update_one({"_id": run_id}, {"$set": {"enqueued_ts": datetime.now(UTC) - timedelta(minutes=5)}})
    assert run_queue.reconcile_domain(r, db, "prod")["requeued"] == 1
    assert r.zscore("job_queue:prod:pending", run_id) is not None


def test_reconcile_returns_a_dispatched_run_no_worker_holds(env):
    r, db = env
    run_id = run_queue.enqueue_run(r, db, make_job(), reason="manual_run")
    r.zrem("job_queue:prod:pending", run_id)
    run_queue.claim_run(db, run_id, "w1")
    old = datetime.now(UTC) - timedelta(hours=1)
    db.job_runs.update_one({"_id": run_id}, {"$set": {"dispatched_ts": old}})
    r.rpush("job_queue:prod:w1", json.dumps({"run_id": run_id}))
    assert run_queue.reconcile_domain(r, db, "prod")["returned"] == 0  # still in the worker's list
    r.delete("job_queue:prod:w1")
    r.hset("job_running:prod:j1", mapping={"run_id": run_id})
    assert run_queue.reconcile_domain(r, db, "prod")["returned"] == 0  # the worker is running it
    r.delete("job_running:prod:j1")
    assert run_queue.reconcile_domain(r, db, "prod")["returned"] == 1
    assert db.job_runs.find_one({"_id": run_id})["status"] == "pending"


def test_legacy_backfill_items_become_runs(env):
    r, db = env
    r.rpush("backfill_queue:prod", json.dumps({"job_id": "j1", "execution_date": "2026-01-02"}), "not json")
    assert _adopt_legacy_backfill(r, db, "prod") == 1
    [doc] = db.job_runs.find({"job_id": "j1"})
    assert doc["execution_date"] == "2026-01-02" and doc["params"] == {"HYDRA_IS_BACKFILL": "true"}
    assert run_queue.run_params(None, doc)["HYDRA_EXECUTION_DATE"] == "2026-01-02"


def test_run_params_let_a_param_the_user_passed_win():
    doc = {"tick_ts": datetime(2026, 1, 1, 3, tzinfo=UTC), "params": {"HYDRA_EXECUTION_DATE": "2025-12-31"}}
    params = run_queue.run_params(None, doc)
    assert params == {"HYDRA_SCHEDULED_TS": "2026-01-01T03:00:00+00:00", "HYDRA_EXECUTION_DATE": "2025-12-31"}
