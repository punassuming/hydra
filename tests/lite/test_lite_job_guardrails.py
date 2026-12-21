"""Lite edition: secrets stay masked in version history and survive the edit form's round trip, retry edits
stick, HTTP jobs validate, and unenforced global locks are refused."""

from conftest import py_job

SQL_URI = "postgres://svc:hunter2@db.internal/app"


def _sql_job(name="q"):
    return {
        "name": name,
        "executor": {"type": "sql", "dialect": "postgres", "query": "select 1", "connection_uri": SQL_URI},
        "schedule": {"mode": "cron", "cron": "0 0 1 1 *"},
    }


def test_version_history_masks_secrets(client):
    job = client.post("/jobs/", json=_sql_job()).json()
    version = client.get(f"/jobs/{job['_id']}/versions/1").json()
    assert version["definition"]["executor"]["connection_uri"] == "********"


def test_sensor_uri_is_masked(client):
    body = {
        "name": "wait-for-db",
        "executor": {"type": "sensor", "sensor_type": "sql", "target": "select 1", "connection_uri": SQL_URI},
        "schedule": {"mode": "cron", "cron": "0 0 1 1 *"},
    }
    job = client.post("/jobs/", json=body).json()
    assert job["executor"]["connection_uri"] == "********"
    assert client.get(f"/jobs/{job['_id']}").json()["executor"]["connection_uri"] == "********"


def test_form_round_trip_keeps_the_stored_uri(client, daemon):
    job = client.post("/jobs/", json=_sql_job()).json()
    shown = client.get(f"/jobs/{job['_id']}").json()
    resp = client.put(f"/jobs/{job['_id']}", json={"executor": shown["executor"], "priority": 8})
    assert resp.status_code == 200
    stored = daemon.store.get_job(job["_id"])
    assert stored["executor"]["connection_uri"] == SQL_URI
    assert stored["priority"] == 8


def test_retry_count_edit_sticks(client, daemon):
    job = client.post("/jobs/", json=py_job("r", "pass", max_retries=1, schedule={"mode": "cron", "cron": "0 0 1 1 *"})).json()
    resp = client.put(f"/jobs/{job['_id']}", json={"retry_count": 3, "max_retries": 1})
    assert resp.status_code == 200
    assert daemon.store.get_job(job["_id"])["max_retries"] == 3


def test_http_job_is_accepted(client):
    body = {
        "name": "ping",
        "executor": {"type": "http", "url": "https://example.com/health"},
        "schedule": {"mode": "cron", "cron": "0 0 1 1 *"},
    }
    assert client.post("/jobs/", json=body).status_code == 200


def test_global_locks_are_refused(client):
    body = py_job("locked", "pass", global_locks=["db"], schedule={"mode": "cron", "cron": "0 0 1 1 *"})
    assert client.post("/jobs/", json=body).status_code == 422


def test_url_change_with_a_masked_header_is_refused(client, daemon):
    body = {
        "name": "call-api",
        "executor": {"type": "http", "url": "https://api.internal/ping", "headers": {"Authorization": "Bearer real"}},
        "schedule": {"mode": "cron", "cron": "0 0 1 1 *"},
    }
    job = client.post("/jobs/", json=body).json()
    shown = client.get(f"/jobs/{job['_id']}").json()
    assert shown["executor"]["headers"]["Authorization"] == "********"
    moved = {**shown["executor"], "url": "https://attacker.example/ping"}
    resp = client.put(f"/jobs/{job['_id']}", json={"executor": moved})
    assert resp.status_code == 422
    assert daemon.store.get_job(job["_id"])["executor"]["url"] == "https://api.internal/ping"
    # Same host, new path: the stored header stays.
    same = {**shown["executor"], "url": "https://api.internal/health"}
    assert client.put(f"/jobs/{job['_id']}", json={"executor": same}).status_code == 200
    assert daemon.store.get_job(job["_id"])["executor"]["headers"]["Authorization"] == "Bearer real"
