"""misfire_policy / overlap_policy in the full edition's trigger and dispatch loops (mocked Redis/Mongo)."""

import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from runqueue_fakes import FakeCollection, FakeRedis

from scheduler.models.job_definition import ScheduleConfig
from scheduler.scheduler import _trigger_job
from scheduler.utils.schedule import plan_ticks, select_ticks

UTC = timezone.utc
NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


class FakeJobs:
    """Just enough of a Mongo collection for find_one_and_update's compare-and-set on schedule.next_run_at."""

    def __init__(self, doc):
        self.doc = doc
        self.updates = 0

    def find_one(self, query, projection=None):
        if query["_id"] != self.doc["_id"] or self.doc["schedule"]["next_run_at"] != query["schedule.next_run_at"]:
            return None
        return self.doc

    def find_one_and_update(self, query, update, return_document=None):
        if query["_id"] != self.doc["_id"] or self.doc["schedule"]["next_run_at"] != query["schedule.next_run_at"]:
            return None
        self.doc = {**self.doc, "schedule": update["$set"]["schedule"]}
        self.updates += 1
        return self.doc


class TriggerRedis(FakeRedis):
    """The run-queue fake, plus a switch for "a previous run of this job is still executing"."""

    def __init__(self, running=False):
        super().__init__()
        if running:
            self.hset("job_running:prod:j1", mapping={"run_id": "earlier"})

    @property
    def added(self):
        return [("job_queue:prod:pending", {m: s}) for m, s in self.zrange("job_queue:prod:pending", 0, -1, withscores=True)]


def job(**schedule):
    sched = {
        "mode": "interval",
        "interval_seconds": 60,
        "next_run_at": NOW - timedelta(minutes=4, seconds=40),
        "enabled": True,
        **schedule,
    }
    return {"_id": "j1", "priority": 7, "schedule": sched}


def fire(doc, r=None, now=NOW, runs=None):
    db = MagicMock()
    db.job_definitions = FakeJobs(doc)
    db.job_runs = FakeCollection(runs)
    r = r or TriggerRedis()
    queued = _trigger_job(r, db, "prod", doc, now)
    fire.runs = db.job_runs
    return queued, r, db.job_definitions


def next_run(coll):
    return coll.doc["schedule"]["next_run_at"]


def test_on_time_tick_queues_one_run_and_advances():
    queued, r, coll = fire(job(next_run_at=NOW - timedelta(seconds=1)))
    [run] = fire.runs.find({"job_id": "j1"})
    assert queued == 1 and r.added == [("job_queue:prod:pending", {run["_id"]: 7.0})]
    assert run["status"] == "pending" and run["tick_ts"] == NOW - timedelta(seconds=1) and run["enqueue_reason"] == "schedule"
    assert next_run(coll) == NOW - timedelta(seconds=1) + timedelta(seconds=60)


def test_run_once_collapses_a_backlog_into_one_run():
    queued, r, coll = fire(job())  # five ticks were missed
    assert queued == 1 and coll.updates == 1 and next_run(coll) > NOW


def test_skip_drops_missed_ticks():
    queued, r, coll = fire(job(misfire_policy="skip"))
    assert queued == 0 and r.added == [] and next_run(coll) > NOW  # the schedule still moves on


def test_catch_up_queues_a_bounded_backlog_in_one_pass_one_run_per_tick():
    doc = job(misfire_policy="catch_up", catch_up_limit=3)
    ticks, _ = plan_ticks(ScheduleConfig.model_validate(doc["schedule"]), NOW)
    queued, _r, coll = fire(doc)
    runs = sorted(fire.runs.find({"job_id": "j1"}), key=lambda d: d["tick_ts"])
    assert queued == 3 and next_run(coll) > NOW  # 5 ticks were missed; at most catch_up_limit are replayed
    assert [d["tick_ts"] for d in runs] == ticks[-3:]  # each run knows which tick it is for


@pytest.mark.parametrize(
    ("policy", "running", "pending", "expect"),
    [
        ("skip", True, False, 0),
        ("skip", False, True, 0),
        ("skip", False, False, 1),
        ("allow", True, True, 1),
        ("queue", True, False, 1),
    ],
)
def test_overlap_policy_at_trigger_time(policy, running, pending, expect):
    runs = [{"_id": "earlier", "job_id": "j1", "status": "pending"}] if pending else None
    queued, r, _ = fire(
        job(next_run_at=NOW - timedelta(seconds=1), overlap_policy=policy), TriggerRedis(running=running), runs=runs
    )
    assert queued == expect and len(r.added) == expect


def test_skip_with_catch_up_queues_one_run_for_the_backlog():
    queued, _r, _ = fire(job(misfire_policy="catch_up", catch_up_limit=3, overlap_policy="skip"))
    assert queued == 1  # the first catch-up run is still pending when the next tick is considered


def test_a_lost_compare_and_set_queues_nothing():
    doc = job()
    db = MagicMock()
    coll = FakeJobs({**doc, "schedule": {**doc["schedule"], "next_run_at": NOW}})  # someone already advanced it
    db.job_definitions = coll
    r = TriggerRedis()
    assert _trigger_job(r, db, "prod", doc, NOW) == 0 and r.added == []


def test_a_stop_between_making_the_runs_and_moving_on_loses_no_tick_and_runs_none_twice():
    """The runs are made first; if next_run_at never moved on, the next pass finds them and adds nothing."""
    doc = job(misfire_policy="catch_up", catch_up_limit=3)
    db = MagicMock()
    db.job_definitions = FakeJobs(doc)
    db.job_runs = FakeCollection(None)
    r = TriggerRedis()

    def crash(*_a, **_k):
        raise RuntimeError("scheduler stopped")

    with patch.object(db.job_definitions, "find_one_and_update", side_effect=crash):
        with pytest.raises(RuntimeError):
            _trigger_job(r, db, "prod", doc, NOW)
    assert len(list(db.job_runs.find({"job_id": "j1"}))) == 3 and db.job_definitions.doc["schedule"] == doc["schedule"]
    assert _trigger_job(r, db, "prod", doc, NOW) == 0  # same ticks, same ids: nothing new
    assert len(list(db.job_runs.find({"job_id": "j1"}))) == 3 and next_run(db.job_definitions) > NOW


def test_scheduled_run_ids_are_fixed_per_tick():
    from scheduler.utils.run_queue import scheduled_run_id

    tick = NOW - timedelta(minutes=1)
    assert scheduled_run_id("j1", tick) == scheduled_run_id("j1", tick.astimezone(timezone(timedelta(hours=2))))
    assert scheduled_run_id("j1", tick) != scheduled_run_id("j2", tick) != scheduled_run_id("j1", NOW)


def test_the_shared_planner_gives_the_same_answer_the_lite_edition_uses():
    from hydra_lite.scheduling import plan_ticks as lite_plan
    from hydra_lite.scheduling import select_ticks as lite_select

    assert lite_plan is plan_ticks and lite_select is select_ticks


# ------------------------------------------------------------------------------------------- dispatch (queue)
# The overlap_policy=queue hold at dispatch time is covered in tests/test_run_queue.py.
