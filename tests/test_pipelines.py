"""Pipeline runs in the full edition: fan-in, trigger rules, outputs passed downstream, retries, reruns and cancel.

Runs against the in-memory Redis and Mongo stand-ins in runqueue_fakes, driving task runs through the same
run_start / run_end / artifact handlers the workers' events reach.
"""

import json
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from runqueue_fakes import FakeMongo, FakeRedis

from scheduler import pipelines, run_events
from scheduler.utils import pipeline_engine as engine
from scheduler.utils import run_queue

UTC = timezone.utc


def make_job(job_id, **extra):
    return {"_id": job_id, "name": job_id, "user": "u", "domain": "prod", "priority": 5, "executor": {"type": "shell"}, **extra}


def make_pipeline(tasks, pid="p1", **extra):
    for t in tasks:
        t.setdefault("job", t["name"])
        t.setdefault("job_id", t["job"])
        t.setdefault("depends_on", [])
        t.setdefault("trigger_rule", "all_success")
        t.setdefault("params", {})
    return {"_id": pid, "name": "etl", "domain": "prod", "params": {}, "max_active_runs": 1, "tasks": tasks, **extra}


class Harness:
    def __init__(self, jobs, pipeline):
        self.r = FakeRedis()
        self.db = FakeMongo(jobs=jobs)
        self.db.pipelines.insert_one(pipeline)
        self.pipeline = pipeline
        self._stack = ExitStack()
        for target in ("scheduler.run_events.get_db", "scheduler.api.pipelines.get_db"):
            self._stack.enter_context(patch(target, return_value=self.db))
        for target in ("scheduler.run_events.get_redis", "scheduler.api.pipelines.get_redis"):
            self._stack.enter_context(patch(target, return_value=self.r))
        self._stack.enter_context(patch("scheduler.run_events.append_worker_op"))
        self._stack.enter_context(patch("scheduler.pipelines.event_bus"))
        self._stack.enter_context(patch("scheduler.run_events._fire_webhooks_async"))
        self._stack.enter_context(patch("scheduler.run_events._fire_email_alert_async"))

    def close(self):
        self._stack.close()

    def trigger(self, **kwargs):
        return pipelines.create_pipeline_run(self.r, self.db, self.pipeline, trigger="manual", **kwargs)

    def prun(self, prun_id):
        return self.db.pipeline_runs.find_one({"_id": prun_id})

    def states(self, prun_id):
        return {name: entry["state"] for name, entry in self.prun(prun_id)["tasks"].items()}

    def run_of(self, prun_id, task):
        return self.db.job_runs.find_one({"_id": self.prun(prun_id)["tasks"][task]["run_id"]})

    def pending(self):
        return set(self.r.zrange("job_queue:prod:pending", 0, -1))

    def start(self, run_id):
        run = self.db.job_runs.find_one({"_id": run_id})
        run_queue.claim_run(self.db, run_id, "w1")
        run_events._handle_run_start(
            {"type": "run_start", "run_id": run_id, "job_id": run["job_id"], "worker_id": "w1", "domain": "prod"}
        )

    def end(self, run_id, status="success", **extra):
        run = self.db.job_runs.find_one({"_id": run_id})
        run_events._handle_run_end(
            {
                "type": "run_end",
                "run_id": run_id,
                "job_id": run["job_id"],
                "domain": "prod",
                "status": status,
                "worker_id": "w1",
                "returncode": 0 if status == "success" else 1,
                **extra,
            }
        )

    def finish(self, prun_id, task, status="success", outputs=None):
        """Start and end the current run of one task, emitting outputs before it ends."""
        run = self.run_of(prun_id, task)
        self.r.zrem("job_queue:prod:pending", run["_id"])
        self.start(run["_id"])
        for name, metadata in (outputs or {}).items():
            run_events._handle_artifact_emitted(
                {"run_id": run["_id"], "job_id": run["job_id"], "domain": "prod", "artifact_name": name, "metadata": metadata}
            )
        self.end(run["_id"], status)
        return run["_id"]


@pytest.fixture
def make_harness():
    made = []

    def _make(tasks, jobs=None, **pipeline_extra):
        pipeline = make_pipeline(tasks, **pipeline_extra)
        jobs = jobs or [make_job(t["job_id"]) for t in pipeline["tasks"]]
        h = Harness(jobs, pipeline)
        made.append(h)
        return h

    yield _make
    for h in made:
        h.close()


def diamond(**extra):
    return [
        {"name": "extract"},
        {"name": "left", "depends_on": ["extract"]},
        {"name": "right", "depends_on": ["extract"]},
        {"name": "join", "depends_on": ["left", "right"], **extra},
    ]


# ------------------------------------------------------------------------------------------------- flow


def test_a_run_queues_its_root_tasks_as_ordinary_job_runs(make_harness):
    h = make_harness(diamond(), params={"REGION": "eu"})
    prun_id = h.trigger(params={"DAY": "2026-12-01"})
    doc = h.prun(prun_id)
    assert doc["status"] == engine.RUN_RUNNING
    assert h.states(prun_id) == {"extract": "queued", "left": "none", "right": "none", "join": "none"}
    run = h.run_of(prun_id, "extract")
    assert run["status"] == "pending" and run["job_id"] == "extract" and run["_id"] in h.pending()
    assert run["pipeline_run_id"] == prun_id and run["pipeline_task"] == "extract" and run["pipeline_id"] == "p1"
    assert run["params"]["REGION"] == "eu" and run["params"]["DAY"] == "2026-12-01"
    assert run["params"]["HYDRA_PIPELINE_TASK"] == "extract"


def test_fan_in_waits_for_every_upstream(make_harness):
    h = make_harness(diamond())
    prun_id = h.trigger()
    h.finish(prun_id, "extract")
    assert h.states(prun_id)["left"] == "queued" and h.states(prun_id)["right"] == "queued"
    h.finish(prun_id, "left")
    assert h.states(prun_id)["join"] == "none"  # right hasn't finished
    h.finish(prun_id, "right")
    assert h.states(prun_id)["join"] == "queued"
    h.finish(prun_id, "join")
    doc = h.prun(prun_id)
    assert doc["status"] == engine.RUN_SUCCESS and doc["finished_ts"] is not None


def test_a_task_run_does_not_fire_its_jobs_own_dependents(make_harness):
    h = make_harness([{"name": "extract"}])
    h.db.job_definitions.insert_one(make_job("listener", depends_on=["extract"]))
    prun_id = h.trigger()
    with patch("scheduler.run_events._trigger_dependents") as dependents:
        h.finish(prun_id, "extract")
    dependents.assert_not_called()
    assert h.prun(prun_id)["status"] == engine.RUN_SUCCESS


def test_a_failure_marks_the_branch_below_it_and_fails_the_run(make_harness):
    h = make_harness(diamond())
    prun_id = h.trigger()
    h.finish(prun_id, "extract")
    h.finish(prun_id, "left", status="failed")
    assert h.states(prun_id)["join"] == "upstream_failed"
    assert h.prun(prun_id)["status"] == engine.RUN_RUNNING  # right is still going
    h.finish(prun_id, "right")
    doc = h.prun(prun_id)
    assert doc["status"] == engine.RUN_FAILED
    assert "left" in doc["tasks"]["join"]["reason"]


def test_all_done_runs_a_cleanup_task_after_a_failure(make_harness):
    h = make_harness([{"name": "work"}, {"name": "cleanup", "depends_on": ["work"], "trigger_rule": "all_done"}])
    prun_id = h.trigger()
    h.finish(prun_id, "work", status="failed")
    assert h.states(prun_id)["cleanup"] == "queued"
    h.finish(prun_id, "cleanup")
    assert h.prun(prun_id)["status"] == engine.RUN_FAILED  # the failed task still fails the run


def test_a_retry_keeps_the_task_in_progress(make_harness):
    h = make_harness(
        [{"name": "flaky"}, {"name": "after", "depends_on": ["flaky"]}],
        jobs=[make_job("flaky", max_retries=1, retry_delay_seconds=0), make_job("after")],
    )
    prun_id = h.trigger()
    first = h.finish(prun_id, "flaky", status="failed")
    retry = h.db.job_runs.find_one({"retry_of": first})
    assert retry is not None and retry["pipeline_run_id"] == prun_id and retry["pipeline_task"] == "flaky"
    assert h.states(prun_id)["flaky"] == "queued" and h.prun(prun_id)["status"] == engine.RUN_RUNNING
    assert h.prun(prun_id)["tasks"]["flaky"]["run_id"] == retry["_id"]
    h.r.zrem("run_delayed:prod", retry["_id"])
    h.finish(prun_id, "flaky")
    assert h.states(prun_id)["after"] == "queued"
    assert h.prun(prun_id)["tasks"]["flaky"]["previous_run_ids"] == [first]


def test_outputs_reach_the_direct_downstream_tasks(make_harness):
    h = make_harness(
        [{"name": "extract"}, {"name": "load", "depends_on": ["extract"]}, {"name": "report", "depends_on": ["load"]}]
    )
    prun_id = h.trigger()
    h.finish(prun_id, "extract", outputs={"rows": {"count": 42}})
    assert h.prun(prun_id)["tasks"]["extract"]["outputs"] == {"rows": {"count": 42}}
    load = h.run_of(prun_id, "load")
    assert json.loads(load["params"]["HYDRA_UPSTREAM_OUTPUTS"]) == {"extract": {"rows": {"count": 42}}}
    h.finish(prun_id, "load")
    report = h.run_of(prun_id, "report")
    assert "HYDRA_UPSTREAM_OUTPUTS" not in report["params"]  # load emitted nothing


def test_an_oversized_output_is_refused_with_a_warning(make_harness):
    h = make_harness([{"name": "extract"}])
    prun_id = h.trigger()
    h.finish(prun_id, "extract", outputs={"blob": {"x": "y" * (engine.OUTPUT_MAX_BYTES + 10)}})
    entry = h.prun(prun_id)["tasks"]["extract"]
    assert entry["outputs"] == {} and len(entry["output_warnings"]) == 1


def test_the_run_dates_of_the_pipeline_run_reach_every_task(make_harness):
    h = make_harness([{"name": "a"}, {"name": "b", "depends_on": ["a"]}])
    tick = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)
    prun_id = h.trigger(tick_ts=tick, execution_date="2026-12-01")
    h.finish(prun_id, "a")
    for task in ("a", "b"):
        run = h.run_of(prun_id, task)
        assert run["tick_ts"] == tick and run["execution_date"] == "2026-12-01"


def test_runs_beyond_max_active_runs_wait_their_turn(make_harness):
    h = make_harness([{"name": "a"}])
    first = h.trigger()
    second = h.trigger()
    assert h.prun(first)["status"] == engine.RUN_RUNNING
    assert h.prun(second)["status"] == engine.RUN_QUEUED and h.states(second) == {"a": "none"}
    h.finish(first, "a")
    assert h.prun(second)["status"] == engine.RUN_RUNNING and h.states(second) == {"a": "queued"}


def test_rerun_starts_the_failed_task_and_everything_below_it(make_harness):
    h = make_harness(diamond())
    prun_id = h.trigger()
    h.finish(prun_id, "extract")
    failed_left = h.finish(prun_id, "left", status="failed")
    h.finish(prun_id, "right")
    assert h.prun(prun_id)["status"] == engine.RUN_FAILED

    reset = pipelines.rerun(h.r, h.db, prun_id)
    assert reset == ["left", "join"]
    doc = h.prun(prun_id)
    assert doc["status"] == engine.RUN_RUNNING and doc["rerun_count"] == 1
    assert h.states(prun_id) == {"extract": "success", "left": "queued", "right": "success", "join": "none"}
    assert doc["tasks"]["left"]["previous_run_ids"] == [failed_left]
    h.finish(prun_id, "left")
    h.finish(prun_id, "join")
    assert h.prun(prun_id)["status"] == engine.RUN_SUCCESS


def test_rerun_from_a_task_also_reruns_successful_tasks_below_it(make_harness):
    h = make_harness(diamond())
    prun_id = h.trigger()
    for t in ("extract", "left", "right", "join"):
        h.finish(prun_id, t)
    assert pipelines.rerun(h.r, h.db, prun_id, from_task="right") == ["right", "join"]
    assert h.states(prun_id)["right"] == "queued"


def test_rerun_of_an_active_run_is_refused(make_harness):
    h = make_harness([{"name": "a"}])
    prun_id = h.trigger()
    with pytest.raises(pipelines.PipelineRunConflict):
        pipelines.rerun(h.r, h.db, prun_id)


def test_cancel_drops_queued_tasks_and_skips_the_rest(make_harness):
    h = make_harness(diamond())
    prun_id = h.trigger()
    extract_run = h.run_of(prun_id, "extract")["_id"]
    counts = pipelines.cancel(h.r, h.db, prun_id)
    assert counts["queued_task_runs_dropped"] == 1
    doc = h.prun(prun_id)
    assert doc["status"] == engine.RUN_CANCELLED
    assert set(h.states(prun_id).values()) == {"skipped"}
    assert extract_run not in h.pending()
    assert h.db.job_runs.find_one({"_id": extract_run})["status"] == "failed"


def test_a_lost_task_run_is_queued_again_under_the_same_id(make_harness):
    h = make_harness([{"name": "a"}])
    prun_id = h.trigger()
    run_id = h.run_of(prun_id, "a")["_id"]
    h.db.job_runs.delete_one({"_id": run_id})
    h.r.zrem("job_queue:prod:pending", run_id)
    h.db.pipeline_runs.update_one(
        {"_id": prun_id}, {"$set": {"tasks.a.queued_ts": datetime.now(UTC) - timedelta(minutes=5)}}
    )
    pipelines.reconcile(h.r, h.db)
    assert h.db.job_runs.find_one({"_id": run_id})["status"] == "pending"
    assert run_id in h.pending()


def test_a_task_whose_job_was_deleted_fails_with_a_reason(make_harness):
    h = make_harness([{"name": "a"}, {"name": "b", "depends_on": ["a"]}])
    prun_id = h.trigger()
    h.db.job_definitions.delete_one({"_id": "b"})
    h.finish(prun_id, "a")
    doc = h.prun(prun_id)
    assert doc["tasks"]["b"]["state"] == "failed" and "no longer exists" in doc["tasks"]["b"]["reason"]
    assert doc["status"] == engine.RUN_FAILED


# --------------------------------------------------------------------------------------------------- API


@pytest.fixture
def api(make_harness):
    from scheduler.api.pipelines import router

    h = make_harness([{"name": "x"}])  # only for its patches and fakes
    h.db.pipelines.delete_one({"_id": "p1"})
    for jid in ("extract", "load"):
        h.db.job_definitions.insert_one(make_job(jid))
    app = FastAPI()
    app.include_router(router)
    return h, TestClient(app)


PIPELINE_FILE = {
    "pipeline": "nightly",
    "params": {"REGION": "eu"},
    "tasks": [{"name": "extract", "job": "extract"}, {"name": "load", "job": "load", "depends_on": ["extract"]}],
}


def test_apply_run_and_read_back(api):
    h, client = api
    res = client.post("/pipelines/apply", json=PIPELINE_FILE)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["created"] is True
    pid = body["id"]
    assert h.db.pipelines.find_one({"_id": pid})["tasks"][1]["job_id"] == "load"

    again = client.post("/pipelines/apply", json={**PIPELINE_FILE, "description": "changed"})
    assert again.status_code == 200 and again.json()["created"] is False

    run = client.post("/pipelines/nightly/run", json={"params": {"DAY": "1"}})
    assert run.status_code == 200, run.text
    prun_id = run.json()["pipeline_run_id"]
    got = client.get(f"/pipeline-runs/{prun_id}")
    assert got.status_code == 200
    assert got.json()["tasks"]["extract"]["state"] == "queued"
    assert client.get("/pipelines/nightly/graph").status_code == 200
    assert len(client.get("/pipelines/nightly/runs").json()) == 1


def test_validate_reports_unknown_jobs_and_bad_graphs(api):
    _, client = api
    bad = {**PIPELINE_FILE, "tasks": [{"name": "a", "job": "nope"}]}
    res = client.post("/pipelines/validate", json=bad)
    assert res.json()["valid"] is False and "nope" in res.text
    assert client.post("/pipelines/apply", json=bad).status_code == 422
    cyclic = {
        "pipeline": "c",
        "tasks": [
            {"name": "a", "job": "extract", "depends_on": ["b"]},
            {"name": "b", "job": "load", "depends_on": ["a"]},
        ],
    }
    res = client.post("/pipelines/validate", json=cyclic)
    assert res.json()["valid"] is False and "cycle" in res.text
    good = client.post("/pipelines/validate", json=PIPELINE_FILE).json()
    assert good["valid"] is True and good["order"] == ["extract", "load"]


def test_deleting_a_pipeline_with_an_active_run_is_refused(api):
    _, client = api
    client.post("/pipelines/apply", json=PIPELINE_FILE)
    client.post("/pipelines/nightly/run", json={})
    assert client.delete("/pipelines/nightly").status_code == 409


# ---------------------------------------------------------------------------------------------- schedule


def test_a_due_scheduled_pipeline_gets_a_run_per_tick(make_harness):
    from scheduler.models.job_definition import ScheduleConfig
    from scheduler.scheduler import _trigger_pipeline

    h = make_harness([{"name": "a"}])
    now = datetime(2026, 12, 2, 2, 30, tzinfo=UTC)
    schedule = ScheduleConfig.model_validate(
        {"mode": "cron", "cron": "0 2 * * *", "next_run_at": datetime(2026, 12, 2, 2, 0, tzinfo=UTC)}
    ).model_dump(by_alias=True)
    h.db.pipelines.update_one({"_id": "p1"}, {"$set": {"schedule": schedule}})
    made = _trigger_pipeline(h.r, h.db, h.db.pipelines.find_one({"_id": "p1"}), now)
    assert made == 1
    [run] = h.db.pipeline_runs.find({"pipeline_id": "p1"})
    assert run["trigger"] == "schedule" and run["tick_ts"] == datetime(2026, 12, 2, 2, 0, tzinfo=UTC)
    assert h.db.pipelines.find_one({"_id": "p1"})["schedule"]["next_run_at"] > now
    # a second pass at the same moment finds nothing due
    assert _trigger_pipeline(h.r, h.db, h.db.pipelines.find_one({"_id": "p1"}), now) == 0
