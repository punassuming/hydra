"""Prometheus metrics, the KEDA queue endpoint, who may read them, and the login-proxy user on the audit trail.

Runs against the in-memory Redis and Mongo stand-ins in runqueue_fakes.
"""

import json
import logging
import time
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from runqueue_fakes import FakeMongo, FakeRedis

from scheduler import metrics
from scheduler.api.metrics import router as metrics_router
from scheduler.utils import run_queue
from scheduler.utils.auth import enforce_api_key, request_user

ADMIN = "admin-secret"


def _parse(text):
    """{series: value} for every sample line of an exposition."""
    out = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        key, value = line.rsplit(" ", 1)
        out[key] = float(value)
    return out


# ---------------------------------------------------------------------------
# Series names and recording
# ---------------------------------------------------------------------------


def test_series_sorts_and_escapes_labels():
    assert metrics.series("x") == "x"
    assert metrics.series("x", {"b": "2", "a": 'q"u\\o\nte'}) == 'x{a="q\\"u\\\\o\\nte",b="2"}'


def test_counters_accumulate_in_redis():
    r = FakeRedis()
    metrics.record_run_started("prod", r=r)
    metrics.record_run_started("prod", r=r)
    metrics.record_run_finished("prod", "failed", None, r=r)
    metrics.record_retry("prod", r=r)
    metrics.record_sla_miss("dev", r=r)
    stored = r.hgetall(metrics.METRICS_KEY)
    assert float(stored['hydra_runs_started_total{domain="prod"}']) == 2
    assert float(stored['hydra_runs_finished_total{domain="prod",status="failed"}']) == 1
    assert float(stored['hydra_run_retries_total{domain="prod"}']) == 1
    assert float(stored['hydra_sla_misses_total{domain="dev"}']) == 1


def test_histogram_buckets_are_cumulative():
    r = FakeRedis()
    metrics.record_run_finished("prod", "success", 42.0, r=r)
    metrics.record_run_finished("prod", "success", 4.0, r=r)
    got = _parse(metrics.render(r, FakeMongo()))
    bucket = 'hydra_run_duration_seconds_bucket{domain="prod",le="%s"}'
    assert got[bucket % "1"] == 0
    assert got[bucket % "5"] == 1
    assert got[bucket % "30"] == 1
    assert got[bucket % "60"] == 2
    assert got[bucket % "+Inf"] == 2
    assert got['hydra_run_duration_seconds_sum{domain="prod"}'] == 46
    assert got['hydra_run_duration_seconds_count{domain="prod"}'] == 2


def test_recording_never_raises():
    class Broken:
        def hincrbyfloat(self, *a, **k):
            raise ConnectionError("down")

        def pipeline(self, *a, **k):
            raise ConnectionError("down")

    metrics.record_run_started("prod", 1.0, r=Broken())
    metrics.record_run_finished("prod", "success", 3.0, r=Broken())


# ---------------------------------------------------------------------------
# Exposition
# ---------------------------------------------------------------------------


def _seeded():
    r = FakeRedis()
    db = FakeMongo()
    r.sadd("hydra:domains", "prod")
    r.zadd(run_queue.pending_key("prod"), {"run-a": 1, "run-b": 2})
    r.zadd(run_queue.delayed_key("prod"), {"run-c": time.time() + 60})
    db.job_runs.insert_one({"_id": "run-d", "domain": "prod", "status": "dispatched"})
    db.job_runs.insert_one({"_id": "run-e", "domain": "prod", "status": "running"})
    db.job_runs.insert_one({"_id": "run-f", "domain": "prod", "status": "success"})
    now = time.time()
    r.hset("workers:prod:w1", mapping={"state": "online", "max_concurrency": "4", "current_running": "2"})
    r.zadd("worker_heartbeats:prod", {"w1": now})
    r.hset("workers:prod:w2", mapping={"state": "draining", "max_concurrency": "4", "current_running": "1"})
    r.zadd("worker_heartbeats:prod", {"w2": now})
    r.hset("workers:prod:w3", mapping={"state": "online", "max_concurrency": "8"})
    r.zadd("worker_heartbeats:prod", {"w3": now - 3600})
    r.set("hydra:orchestrator:heartbeat", json.dumps({"ts": now - 2, "loops": {}}))
    r.set("hydra:orchestrator:lease", "orch-1")
    return r, db


def test_queue_numbers():
    r, db = _seeded()
    assert metrics.queue_numbers(r, db, "prod") == {
        "pending": 2,
        "delayed": 1,
        "dispatched": 1,
        "running": 1,
        "demand": 4,
    }


def test_render_gauges_and_format():
    r, db = _seeded()
    metrics.record_run_started("prod", 0.7, r=r)
    text = metrics.render(r, db)
    got = _parse(text)
    assert got['hydra_queue_pending{domain="prod"}'] == 2
    assert got['hydra_queue_demand{domain="prod"}'] == 4
    assert got['hydra_runs_active{domain="prod",status="running"}'] == 1
    assert got['hydra_workers{domain="prod",state="online"}'] == 1
    assert got['hydra_workers{domain="prod",state="draining"}'] == 1
    assert got['hydra_workers{domain="prod",state="offline"}'] == 1
    assert got['hydra_worker_slots{domain="prod"}'] == 4
    assert got['hydra_worker_slots_busy{domain="prod"}'] == 2
    assert got["hydra_orchestrator_leader"] == 1
    assert 0 <= got["hydra_orchestrator_heartbeat_age_seconds"] < 60
    assert got["hydra_scrape_errors"] == 0
    assert got['hydra_runs_started_total{domain="prod"}'] == 1
    # One HELP and TYPE per metric family, histogram parts grouped under the base name.
    assert text.count("# TYPE hydra_run_queue_wait_seconds histogram") == 1
    assert "# TYPE hydra_run_queue_wait_seconds_bucket" not in text
    assert text.endswith("\n")


def test_histogram_buckets_render_in_rising_order():
    r = FakeRedis()
    metrics.record_run_started("prod", 0.2, r=r)
    lines = [line for line in metrics.render(r, FakeMongo()).splitlines() if line.startswith("hydra_run_queue_wait")]
    bounds = [line.split('le="')[1].split('"')[0] for line in lines if "_bucket" in line]
    assert bounds == [metrics._format_le(b) for b in metrics.QUEUE_WAIT_BUCKETS] + ["+Inf"]
    assert lines[-2].startswith("hydra_run_queue_wait_seconds_sum")
    assert lines[-1].startswith("hydra_run_queue_wait_seconds_count")


def test_render_counts_groups_it_could_not_read():
    r = FakeRedis()

    class BrokenRuns(FakeMongo):
        pass

    db = BrokenRuns()

    def boom(*a, **k):
        raise RuntimeError("mongo down")

    db.job_runs.count_documents = boom
    got = _parse(metrics.render(r, db))
    assert got["hydra_scrape_errors"] >= 1


# ---------------------------------------------------------------------------
# HTTP: who may read /metrics and /metrics/queue
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    r, db = _seeded()
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN)
    monkeypatch.delenv("HYDRA_METRICS_TOKEN", raising=False)
    monkeypatch.delenv("HYDRA_METRICS_PUBLIC", raising=False)
    app = FastAPI()
    app.middleware("http")(enforce_api_key)
    app.include_router(metrics_router)
    with patch("scheduler.api.metrics.get_redis", return_value=r), patch("scheduler.api.metrics.get_db", return_value=db):
        yield TestClient(app)


def test_metrics_needs_a_token(client):
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_metrics_with_metrics_token(client, monkeypatch):
    monkeypatch.setenv("HYDRA_METRICS_TOKEN", "scrape-me")
    res = client.get("/metrics", headers={"Authorization": "Bearer scrape-me"})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert 'hydra_queue_pending{domain="prod"} 2' in res.text


def test_metrics_with_admin_token(client):
    assert client.get("/metrics", headers={"x-api-key": ADMIN}).status_code == 200


def test_metrics_public(client, monkeypatch):
    monkeypatch.setenv("HYDRA_METRICS_PUBLIC", "true")
    assert client.get("/metrics").status_code == 200


def test_metrics_token_does_not_open_other_paths(client, monkeypatch):
    monkeypatch.setenv("HYDRA_METRICS_TOKEN", "scrape-me")
    assert client.get("/jobs/", headers={"Authorization": "Bearer scrape-me"}).status_code == 401


def test_queue_endpoint_for_keda(client, monkeypatch):
    monkeypatch.setenv("HYDRA_METRICS_TOKEN", "scrape-me")
    headers = {"Authorization": "Bearer scrape-me"}
    res = client.get("/metrics/queue?domain=prod", headers=headers)
    assert res.status_code == 200
    assert res.json() == {"domain": "prod", "pending": 2, "delayed": 1, "dispatched": 1, "running": 1, "demand": 4}
    assert client.get("/metrics/queue", headers=headers).status_code == 422
    assert client.get("/metrics/queue?domain=prod").status_code == 401


# ---------------------------------------------------------------------------
# Run events feed the counters
# ---------------------------------------------------------------------------


def test_run_events_record_start_and_finish():
    from tests.test_pipelines import Harness, make_job, make_pipeline  # noqa: PLC0415

    h = Harness([make_job("a")], make_pipeline([{"name": "a"}]))
    try:
        prun = h.trigger()
        run_id = h.prun(prun)["tasks"]["a"]["run_id"]
        h.start(run_id)
        h.end(run_id, "success")
        got = _parse(metrics.render(h.r, h.db))
        assert got['hydra_runs_started_total{domain="prod"}'] == 1
        assert got['hydra_runs_finished_total{domain="prod",status="success"}'] == 1
        assert got['hydra_run_duration_seconds_count{domain="prod"}'] == 1
    finally:
        h.close()


def test_manual_pipeline_run_records_the_user(monkeypatch):
    from tests.test_pipelines import Harness, make_job, make_pipeline  # noqa: PLC0415

    monkeypatch.setenv("ADMIN_TOKEN", ADMIN)
    monkeypatch.setenv("HYDRA_TRUSTED_USER_HEADER", "X-Forwarded-Email")
    from scheduler.api.pipelines import router as pipelines_router  # noqa: PLC0415

    h = Harness([make_job("a")], make_pipeline([{"name": "a"}]))
    try:
        app = FastAPI()
        app.middleware("http")(enforce_api_key)
        app.include_router(pipelines_router)
        res = TestClient(app).post("/pipelines/p1/run", headers={"x-api-key": ADMIN, "X-Forwarded-Email": "pat@example.com"})
        assert res.status_code == 200, res.text
        assert h.prun(res.json()["pipeline_run_id"])["requested_by"] == "pat@example.com"
    finally:
        h.close()


def test_manual_job_run_records_the_user(monkeypatch):
    from scheduler.api.jobs import _enqueue_job  # noqa: PLC0415

    r, db = FakeRedis(), FakeMongo(jobs=[{"_id": "j1", "name": "j1", "user": "u", "domain": "prod", "priority": 5}])
    with patch("scheduler.api.jobs.get_redis", return_value=r), patch("scheduler.api.jobs.get_db", return_value=db):
        run_id = _enqueue_job(
            "j1",
            reason="manual_run",
            domain="prod",
            job=db.job_definitions.find_one({"_id": "j1"}),
            requested_by="pat@example.com",
        )
    assert db.job_runs.find_one({"_id": run_id})["requested_by"] == "pat@example.com"


# ---------------------------------------------------------------------------
# The login proxy's user on the audit trail
# ---------------------------------------------------------------------------


@pytest.fixture
def audit_app(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN)
    app = FastAPI()
    app.middleware("http")(enforce_api_key)

    @app.post("/jobs/{job_id}/run")
    def run(job_id: str, request: Request):
        return {"user": request_user(request)}

    @app.get("/jobs/")
    def jobs(request: Request):
        return {"user": request_user(request)}

    return TestClient(app)


def test_user_header_ignored_unless_configured(audit_app, monkeypatch):
    monkeypatch.delenv("HYDRA_TRUSTED_USER_HEADER", raising=False)
    res = audit_app.post("/jobs/j1/run", headers={"x-api-key": ADMIN, "X-Forwarded-Email": "rich@example.com"})
    assert res.json() == {"user": None}


def test_user_header_recorded_and_logged(audit_app, monkeypatch, caplog):
    monkeypatch.setenv("HYDRA_TRUSTED_USER_HEADER", "X-Forwarded-Email")
    with caplog.at_level(logging.INFO, logger="scheduler.utils.auth"):
        res = audit_app.post("/jobs/j1/run", headers={"x-api-key": ADMIN, "X-Forwarded-Email": "pat@example.com"})
    assert res.json() == {"user": "pat@example.com"}
    audit = [rec.message for rec in caplog.records if rec.message.startswith("audit ")]
    assert len(audit) == 1
    assert "method=POST" in audit[0] and "/jobs/j1/run" in audit[0] and "user=pat@example.com" in audit[0]


def test_reads_are_not_audited(audit_app, monkeypatch, caplog):
    monkeypatch.setenv("HYDRA_TRUSTED_USER_HEADER", "X-Forwarded-Email")
    with caplog.at_level(logging.INFO, logger="scheduler.utils.auth"):
        res = audit_app.get("/jobs/", headers={"x-api-key": ADMIN, "X-Forwarded-Email": "pat@example.com"})
    assert res.json() == {"user": "pat@example.com"}
    assert not [rec for rec in caplog.records if rec.message.startswith("audit ")]


def test_user_header_does_not_grant_access(audit_app, monkeypatch):
    monkeypatch.setenv("HYDRA_TRUSTED_USER_HEADER", "X-Forwarded-Email")
    res = audit_app.post("/jobs/j1/run", headers={"X-Forwarded-Email": "pat@example.com"})
    assert res.status_code == 401


def test_overlong_user_header_is_ignored(audit_app, monkeypatch):
    monkeypatch.setenv("HYDRA_TRUSTED_USER_HEADER", "X-Forwarded-Email")
    res = audit_app.post("/jobs/j1/run", headers={"x-api-key": ADMIN, "X-Forwarded-Email": "a" * 1000})
    assert res.json() == {"user": None}


def test_ambiguous_user_headers_are_not_recorded(audit_app, monkeypatch):
    monkeypatch.setenv("HYDRA_TRUSTED_USER_HEADER", "X-Forwarded-Email")
    res = audit_app.post(
        "/jobs/j1/run",
        headers=[("x-api-key", ADMIN), ("X-Forwarded-Email", "first@example.test"), ("X-Forwarded-Email", "second@example.test")],
    )
    assert res.json() == {"user": None}


def test_scheduler_requires_header_credentials(audit_app):
    assert audit_app.get("/jobs/", params={"token": ADMIN}).status_code == 401
    assert audit_app.get("/jobs/", headers={"Authorization": f"bEaReR {ADMIN}"}).status_code == 200
    assert audit_app.get("/jobs/", headers={"Authorization": ADMIN}).status_code == 401


def test_sample_dashboard_uses_only_metrics_hydra_serves():
    import pathlib
    import re

    text = (pathlib.Path(__file__).resolve().parent.parent / "deploy" / "grafana" / "hydra-dashboard.json").read_text()
    used = set(re.findall(r"\b(hydra_[a-z_]+)", text))
    known = set(metrics._HELP)
    for name in used:
        base = re.sub(r"_(bucket|sum|count)$", "", name)
        assert name in known or base in known, f"dashboard queries unknown metric {name}"
