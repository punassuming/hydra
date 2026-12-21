"""Pipelines in the lite edition: the same API, rules and shapes as the full edition, on SQLite."""

import json

import pytest
from conftest import py_job, wait_for

from hydra_lite.pipelines import Pipelines
from scheduler.utils.pipeline_engine import OUTPUT_MAX_BYTES
from worker.utils.artifacts import ARTIFACT_PREFIX

CRON = {"mode": "cron", "cron": "0 0 1 1 *"}  # far away: jobs only run when the pipeline queues them


def emit(name, metadata):
    payload = json.dumps({"name": name, "metadata": metadata})
    return f"print({ARTIFACT_PREFIX + ' ' + payload!r})"


def job(client, name, code, **extra):
    res = client.post("/jobs/", json=py_job(name, code, schedule=CRON, **extra))
    assert res.status_code == 200, res.text
    return res.json()


def finished(client, prun_id, timeout=30):
    return wait_for(
        lambda: (r := client.get(f"/pipeline-runs/{prun_id}").json())["status"] in {"success", "failed", "cancelled"} and r,
        timeout=timeout,
    )


def run_params(client, prun, task):
    return client.get(f"/runs/{prun['tasks'][task]['run_id']}").json()["params"]


DIAMOND = {
    "pipeline": "diamond",
    "params": {"REGION": "eu"},
    "tasks": [
        {"name": "extract", "job": "extract"},
        {"name": "left", "job": "left", "depends_on": ["extract"]},
        {"name": "right", "job": "right", "depends_on": ["extract"]},
        {"name": "join", "job": "join", "depends_on": ["left", "right"]},
    ],
}


@pytest.fixture
def diamond(client):
    job(client, "extract", emit("rows", {"count": 42}))
    job(client, "left", "print('left')")
    job(client, "right", "import time; time.sleep(0.3); print('right')")
    job(client, "join", "import os; print('got ' + os.environ.get('HYDRA_UPSTREAM_OUTPUTS', '-'))")
    res = client.post("/pipelines/apply", json=DIAMOND)
    assert res.status_code == 200, res.text
    return res.json()


def test_a_pipeline_runs_its_tasks_in_order_and_passes_outputs_down(client, diamond):
    assert diamond["created"] is True and diamond["tasks"][0]["job_id"]
    res = client.post("/pipelines/diamond/run", json={"params": {"DAY": "2026-12-01"}})
    assert res.status_code == 200, res.text
    prun = finished(client, res.json()["pipeline_run_id"])
    assert prun["status"] == "success", {n: (t["state"], t.get("reason")) for n, t in prun["tasks"].items()}
    assert {t["state"] for t in prun["tasks"].values()} == {"success"}
    assert prun["tasks"]["extract"]["outputs"] == {"rows": {"count": 42}}

    left = run_params(client, prun, "left")
    assert json.loads(left["HYDRA_UPSTREAM_OUTPUTS"]) == {"extract": {"rows": {"count": 42}}}
    assert left["REGION"] == "eu" and left["DAY"] == "2026-12-01" and left["HYDRA_PIPELINE_TASK"] == "left"
    assert "HYDRA_UPSTREAM_OUTPUTS" not in run_params(client, prun, "join")  # left and right emitted nothing

    # the join started only after both branches ended
    runs = {t: client.get(f"/runs/{prun['tasks'][t]['run_id']}").json() for t in ("left", "right", "join")}
    assert runs["join"]["start_ts"] >= max(runs["left"]["end_ts"], runs["right"]["end_ts"])
    assert runs["join"]["pipeline_run_id"] == prun["id"] and runs["join"]["pipeline_task"] == "join"
    assert client.get("/pipelines/diamond/runs").json()[0]["id"] == prun["id"]
    assert [n["id"] for n in client.get("/pipelines/diamond/graph").json()["nodes"]][0] == "extract"


def test_a_failure_stops_the_branch_and_a_rerun_finishes_the_run(client, tmp_path):
    flag = tmp_path / "ok"
    job(client, "first", "print('first')")
    job(client, "flaky", f"import pathlib, sys; sys.exit(0 if pathlib.Path({str(flag)!r}).exists() else 1)")
    job(client, "last", "print('last')")
    job(client, "cleanup", "print('cleanup')")
    client.post(
        "/pipelines/apply",
        json={
            "pipeline": "chain",
            "tasks": [
                {"name": "first", "job": "first"},
                {"name": "flaky", "job": "flaky", "depends_on": ["first"]},
                {"name": "last", "job": "last", "depends_on": ["flaky"]},
                {"name": "cleanup", "job": "cleanup", "depends_on": ["last"], "trigger_rule": "all_done"},
            ],
        },
    )
    prun_id = client.post("/pipelines/chain/run", json={}).json()["pipeline_run_id"]
    prun = finished(client, prun_id)
    assert prun["status"] == "failed"
    assert {n: t["state"] for n, t in prun["tasks"].items()} == {
        "first": "success",
        "flaky": "failed",
        "last": "upstream_failed",
        "cleanup": "success",
    }
    first_run = prun["tasks"]["first"]["run_id"]

    flag.write_text("ok")
    res = client.post(f"/pipeline-runs/{prun_id}/rerun", json={})
    assert res.status_code == 200 and res.json()["tasks"] == ["flaky", "last", "cleanup"]
    prun = finished(client, prun_id)
    assert prun["status"] == "success" and prun["rerun_count"] == 1
    assert prun["tasks"]["first"]["run_id"] == first_run  # not run again
    assert len(prun["tasks"]["flaky"]["previous_run_ids"]) == 1
    assert client.post(f"/pipeline-runs/{prun_id}/rerun", json={"from_task": "nope"}).status_code == 422


def test_a_retried_task_stays_in_progress_and_does_not_fire_depends_on(client, tmp_path):
    marker = tmp_path / "tries"
    job(
        client,
        "retry-me",
        f"import pathlib, sys; p = pathlib.Path({str(marker)!r}); n = int(p.read_text()) if p.exists() else 0;"
        " p.write_text(str(n + 1)); sys.exit(0 if n else 1)",
        max_retries=1,
        retry_delay_seconds=0,
    )
    listener = job(client, "listener", "print('should not run')")
    retry_job = next(j for j in client.get("/jobs/").json() if j["name"] == "retry-me")
    client.put(f"/jobs/{listener['_id']}", json={"depends_on": [retry_job["_id"]]})
    client.post("/pipelines/apply", json={"pipeline": "retry", "tasks": [{"name": "t", "job": "retry-me"}]})
    prun = finished(client, client.post("/pipelines/retry/run", json={}).json()["pipeline_run_id"])
    assert prun["status"] == "success"
    assert len(prun["tasks"]["t"]["previous_run_ids"]) == 1
    assert client.get(f"/jobs/{listener['_id']}/runs").json() == []


def test_max_active_runs_and_cancel(client):
    job(client, "slow", "import time; time.sleep(30)")
    client.post("/pipelines/apply", json={"pipeline": "one-at-a-time", "tasks": [{"name": "a", "job": "slow"}]})
    first = client.post("/pipelines/one-at-a-time/run", json={}).json()
    second = client.post("/pipelines/one-at-a-time/run", json={}).json()
    assert first["status"] == "running" and second["status"] == "queued"
    res = client.post(f"/pipeline-runs/{second['pipeline_run_id']}/cancel")
    assert res.status_code == 200
    assert client.get(f"/pipeline-runs/{second['pipeline_run_id']}").json()["status"] == "cancelled"
    assert client.post(f"/pipeline-runs/{second['pipeline_run_id']}/cancel").status_code == 409
    assert client.delete("/pipelines/one-at-a-time").status_code == 409  # the first run is still going
    run_id = client.get(f"/pipeline-runs/{first['pipeline_run_id']}").json()["tasks"]["a"]["run_id"]
    wait_for(lambda: client.get(f"/runs/{run_id}").json()["status"] == "running")
    client.post(f"/runs/{run_id}/kill")
    assert finished(client, first["pipeline_run_id"])["status"] == "failed"


def test_validation_and_job_delete_guard(client):
    job(client, "only", "print(1)")
    bad = client.post("/pipelines/validate", json={"pipeline": "x", "tasks": [{"name": "a", "job": "missing"}]}).json()
    assert bad["valid"] is False and "missing" in bad["errors"][0]
    cyc = client.post(
        "/pipelines/validate",
        json={"pipeline": "x", "tasks": [{"name": "a", "job": "only", "depends_on": ["a"]}]},
    ).json()
    assert cyc["valid"] is False
    assert client.post("/pipelines/apply", json={"pipeline": "x", "tasks": [{"name": "a", "job": "missing"}]}).status_code == 422
    client.post("/pipelines/apply", json={"pipeline": "uses-only", "tasks": [{"name": "a", "job": "only"}]})
    only = next(j for j in client.get("/jobs/").json() if j["name"] == "only")
    res = client.delete(f"/jobs/{only['_id']}")
    assert res.status_code == 409 and "uses-only" in res.text


def test_store_level_outputs_limit(daemon):
    store = daemon.store
    job_ = store.create_job({"name": "j", "executor": {"type": "python", "code": "pass"}})
    pipeline, _ = store.save_pipeline(
        {"name": "p", "max_active_runs": 1, "params": {}, "tasks": [{"name": "a", "job": "j", "job_id": job_["_id"]}]}
    )
    pipelines = Pipelines(store)
    prun_id = pipelines.create_run(pipeline)
    run = store.get_run(store.get_pipeline_run(prun_id)["tasks"]["a"]["run_id"])
    assert pipelines.record_output(run, "big", {"x": "y" * (OUTPUT_MAX_BYTES + 1)})
    assert pipelines.record_output(run, "ok", {"n": 1}) is None
    entry = store.get_pipeline_run(prun_id)["tasks"]["a"]
    assert entry["outputs"] == {"ok": {"n": 1}} and len(entry["output_warnings"]) == 1


def test_a_scheduled_pipeline_makes_a_run_per_tick(daemon):
    from datetime import datetime, timezone

    store = daemon.store
    job_ = store.create_job({"name": "j", "executor": {"type": "python", "code": "pass"}})
    due = datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)
    pipeline, _ = store.save_pipeline(
        {
            "name": "nightly",
            "max_active_runs": 5,
            "params": {},
            "schedule": {"mode": "cron", "cron": "0 2 * * *", "next_run_at": due.isoformat()},
            "tasks": [{"name": "a", "job": "j", "job_id": job_["_id"]}],
        }
    )
    pipelines = Pipelines(store)
    assert pipelines.trigger_due(datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc)) == 1
    [prun] = store.list_pipeline_runs(pipeline["_id"])
    assert prun["trigger"] == "schedule" and prun["execution_date"] == "2026-12-02"
    run = store.get_run(prun["tasks"]["a"]["run_id"])
    assert run["params"]["HYDRA_EXECUTION_DATE"] == "2026-12-02" and run["scheduled_ts"].startswith("2026-12-02T02:00")
    assert pipelines.trigger_due(datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc)) == 0


def test_a_stop_before_the_schedule_moves_on_makes_no_second_pipeline_run(daemon, monkeypatch):
    from datetime import datetime, timezone

    store = daemon.store
    job_ = store.create_job({"name": "j2", "executor": {"type": "python", "code": "pass"}})
    due = datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)
    pipeline, _ = store.save_pipeline(
        {
            "name": "nightly-2",
            "max_active_runs": 5,
            "params": {},
            "schedule": {"mode": "cron", "cron": "0 2 * * *", "next_run_at": due.isoformat()},
            "tasks": [{"name": "a", "job": "j2", "job_id": job_["_id"]}],
        }
    )
    pipelines = Pipelines(store)
    real = store.advance_pipeline_schedule

    def stopped(*_a, **_k):
        raise RuntimeError("daemon stopped")

    monkeypatch.setattr(store, "advance_pipeline_schedule", stopped)
    now = datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc)
    assert pipelines.trigger_due(now) == 1  # the run was made, then the stop: logged, schedule unchanged
    assert len(store.list_pipeline_runs(pipeline["_id"])) == 1
    monkeypatch.setattr(store, "advance_pipeline_schedule", real)
    assert pipelines.trigger_due(now) == 0  # same tick, same id: no second run, and now the schedule moves on
    assert len(store.list_pipeline_runs(pipeline["_id"])) == 1
    assert pipelines.trigger_due(now) == 0
