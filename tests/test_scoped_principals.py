"""Safe, synthetic checks for the optional REST operator credential boundary."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scheduler.api import ops
from scheduler.utils import auth, scoped_principals

OBSERVER = "test-observer-credential"
TRIGGER = "test-trigger-credential"
ADMIN = "test-admin-credential"
IDEMPOTENCY = "54e94038-d22a-42ba-ae28-3be665d7bf43"


def _record(name, token, role, jobs=(), hours=1):
    return {
        "name": name, "domain": "alpha", "role": role, "job_ids": jobs,
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(),
    }


@pytest.fixture
def scope(tmp_path, monkeypatch):
    monkeypatch.setattr(scoped_principals, "_principals", {})
    fixture = tmp_path / "operators.json"
    fixture.write_text(json.dumps({"principals": [
        _record("monitor", OBSERVER, "observer"),
        _record("release", TRIGGER, "trigger", ("job-1",)),
        _record("expired", "expired-credential", "observer", hours=-1),
    ]}), encoding="utf-8")
    monkeypatch.setenv("HYDRA_SCOPED_PRINCIPALS_FILE", str(fixture))
    scoped_principals.load_scoped_principals()
    monkeypatch.setattr(auth, "ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(auth, "_validate_domain_token", lambda *_args: None)
    monkeypatch.setenv("HYDRA_TRUSTED_USER_HEADER", "X-Forwarded-Email")
    app = FastAPI()
    app.middleware("http")(auth.enforce_api_key)
    app.include_router(ops.router)
    app.add_api_route("/credentials/", lambda: {"ordinary_route": True}, methods=["GET", "POST"])

    db = MagicMock()
    db.job_runs.find_one.return_value = None
    db.job_definitions.find_one.return_value = {"_id": "job-1", "domain": "alpha"}
    redis = MagicMock()
    redis.eval.return_value = 1
    monkeypatch.setattr(ops, "get_db", lambda: db)
    monkeypatch.setattr(ops, "get_redis", lambda: redis)
    return TestClient(app), db, redis, fixture


def _headers(token, domain="alpha"):
    return {"x-api-key": token, "x-domain": domain}


def test_observer_is_domain_scoped_and_response_never_exposes_raw_run_data(scope):
    client, db, _, _ = scope
    db.job_runs.find_one.return_value = {
        "_id": "run-1", "job_id": "job-1", "status": "success", "stdout": "synthetic-private", "params": {"private": "value"},
    }
    response = client.get("/ops/runs/run-1", headers=_headers(OBSERVER))
    assert response.status_code == 200, response.text
    assert response.json() == {
        "_id": "run-1", "job_id": "job-1", "status": "success", "start_ts": None, "end_ts": None,
    }
    args = db.job_runs.find_one.call_args.args
    assert args[0] == {"domain": "alpha", "_id": "run-1"}
    assert "stdout" not in args[1]
    for response in (
        client.get("/ops/runs/run-1", headers=_headers(OBSERVER, "beta")),
        client.get("/ops/runs/run-1?domain=beta", headers=_headers(OBSERVER)),
        client.get("/ops/runs/run-1", headers={"x-api-key": OBSERVER}),
        client.get("/ops/runs/run-1", headers=_headers("expired-credential")),
        client.get("/credentials/", headers=_headers(OBSERVER)),
        client.post("/ops/jobs/job-1/run", headers=_headers(OBSERVER)),
    ):
        assert response.status_code == 403
    assert db.job_runs.find_one.call_count == 1


def test_scoped_trigger_requires_an_allowed_job_and_cannot_supply_params(scope, monkeypatch, caplog):
    client, db, redis, _ = scope
    headers = {**_headers(TRIGGER), "Idempotency-Key": IDEMPOTENCY, "X-Forwarded-Email": "not-the-principal@example.test"}
    assert client.get("/ops/runs", headers=headers).status_code == 403
    assert client.post("/ops/jobs/wrong/run", headers=headers).status_code == 403
    assert client.post("/ops/jobs/job-1/run", headers=headers, json={"params": {"OPTION": "value"}}).status_code == 422
    assert db.job_runs.insert_one.call_count == 0

    result = client.post("/ops/jobs/job-1/run", headers=headers, json={})
    assert result.status_code == 202, result.text
    assert db.job_runs.insert_one.call_count == 1
    document = db.job_runs.insert_one.call_args.args[0]
    assert document["requested_by"] == "principal:release"
    assert document["params"] == {}
    assert document["_id"] == result.json()["run_id"]

    db.job_runs.find_one.return_value = {"_id": document["_id"]}
    again = client.post("/ops/jobs/job-1/run", headers=headers, json={})
    assert again.json() == result.json()
    assert db.job_runs.insert_one.call_count == 1
    assert redis.eval.call_count == 1
    assert TRIGGER not in caplog.text


def test_trigger_rate_limit_is_fail_closed(scope):
    client, db, redis, _ = scope
    redis.eval.return_value = 31
    result = client.post("/ops/jobs/job-1/run", headers={**_headers(TRIGGER), "Idempotency-Key": IDEMPOTENCY})
    assert result.status_code == 429
    db.job_runs.insert_one.assert_not_called()


def test_config_mistakes_do_not_log_secrets(scope, monkeypatch):
    _, _, _, fixture = scope
    fixture.write_text(json.dumps({"principals": [_record("a", OBSERVER, "observer"), _record("b", OBSERVER, "observer")]}),
                       encoding="utf-8")
    with pytest.raises(RuntimeError, match="invalid HYDRA_SCOPED_PRINCIPALS_FILE"):
        scoped_principals.load_scoped_principals()


def test_matching_admin_key_cannot_escape_scoped_policy(scope, monkeypatch):
    client, _, _, _ = scope
    monkeypatch.setattr(auth, "ADMIN_TOKEN", OBSERVER)
    assert client.post("/credentials/", headers=_headers(OBSERVER)).status_code == 403
    assert client.post("/credentials/", headers=_headers(ADMIN)).status_code != 200


def test_observer_status_listing_is_bounded(scope):
    client, db, _, _ = scope
    cursor = db.job_runs.find.return_value
    cursor.sort.return_value.limit.return_value = [dict(_id="r", status="success", stdout="not exposed")]
    assert client.get("/ops/runs?limit=51", headers=_headers(OBSERVER)).status_code == 422
    assert client.get("/ops/runs?limit=20", headers=_headers(OBSERVER)).json()["runs"][0]["_id"] == "r"
    cursor.sort.return_value.limit.assert_called_once_with(20)
