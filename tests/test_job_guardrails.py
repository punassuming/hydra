"""API guardrails on job definitions: a job's domain can't be changed, inline secrets stay masked everywhere and
survive the edit form's round trip, HTTP jobs validate, retry edits stick, and unenforced global locks are refused.
"""

import os
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from scheduler.main import app
from scheduler.models.executor import HttpExecutor
from scheduler.models.job_definition import JobDefinition
from scheduler.utils.job_secrets import (
    MASKED_SECRET,
    apply_retry_count_update,
    mask_job_secrets,
    restore_masked_secrets,
)
from scheduler.utils.job_validation import unsupported_field_errors, validate_job_definition

_ADMIN = "test-admin-token-guardrails"
client = TestClient(app)


@pytest.fixture(autouse=True)
def _admin_token():
    os.environ["ADMIN_TOKEN"] = _ADMIN
    yield
    os.environ.pop("ADMIN_TOKEN", None)


def _admin():
    return {"x-api-key": _ADMIN}


def _domain(domain="team-a"):
    return {"x-api-key": "team-a-token", "x-domain": domain}


SQL_URI = "postgres://svc:hunter2@db.internal/app"


def _sql_executor(uri=SQL_URI):
    return {"type": "sql", "dialect": "postgres", "query": "select 1", "connection_uri": uri}


def _job_doc(job_id="job-1", domain="prod", **overrides):
    now = datetime.now(timezone.utc)
    doc = {
        "_id": job_id,
        "name": "test-job",
        "user": "tester",
        "domain": domain,
        "priority": 5,
        "affinity": {"os": [], "tags": [], "allowed_users": []},
        "executor": {"type": "shell", "script": "echo hi"},
        "retries": 0,
        "timeout": 30,
        "schedule": {"mode": "immediate", "enabled": True},
        "completion": {},
        "tags": [],
        "created_at": now,
        "updated_at": now,
    }
    doc.update(overrides)
    return doc


class _Jobs:
    def __init__(self, docs):
        self.docs = {d["_id"]: d for d in docs}

    def find_one(self, query):
        return self.docs.get(query.get("_id"))

    def replace_one(self, query, doc):
        self.docs[query["_id"]] = doc

    def insert_one(self, doc):
        self.docs[doc["_id"]] = doc


class _Sortable(list):
    def sort(self, field, direction=-1):
        list.sort(self, key=lambda d: d.get(field), reverse=direction < 0)
        return self


class _Versions:
    def __init__(self):
        self.docs = []

    def _match(self, query):
        return [d for d in self.docs if all(d.get(k) == v for k, v in query.items())]

    def count_documents(self, query):
        return len(self._match(query))

    def find(self, query, _projection=None):
        return _Sortable(self._match(query))

    def find_one(self, query, *args, **kwargs):
        matches = self._match(query)
        return matches[0] if matches else None

    def insert_one(self, doc):
        self.docs.append(doc)


class FakeDB:
    def __init__(self, jobs=None):
        self.job_definitions = _Jobs(jobs or [])
        self.job_versions = _Versions()


# ── domain is fixed ───────────────────────────────────────────────────────────


def test_domain_token_cannot_move_its_job_to_another_domain():
    db = FakeDB([_job_doc("job-1", "team-a")])
    with (
        patch("scheduler.utils.auth._validate_domain_token", return_value="hash"),
        patch("scheduler.api.jobs.get_db", return_value=db),
    ):
        resp = client.put("/jobs/job-1", json={"domain": "team-b"}, headers=_domain())
    assert resp.status_code == 422
    assert db.job_definitions.docs["job-1"]["domain"] == "team-a"
    assert db.job_versions.docs == []


def test_admin_cannot_change_domain_through_update_either():
    db = FakeDB([_job_doc("job-1", "team-a")])
    with patch("scheduler.api.jobs.get_db", return_value=db):
        resp = client.put("/jobs/job-1", json={"domain": "team-b"}, headers=_admin())
    assert resp.status_code == 422
    assert db.job_definitions.docs["job-1"]["domain"] == "team-a"


def test_update_may_repeat_the_same_domain():
    db = FakeDB([_job_doc("job-1", "team-a")])
    with (
        patch("scheduler.utils.auth._validate_domain_token", return_value="hash"),
        patch("scheduler.api.jobs.get_db", return_value=db),
    ):
        resp = client.put("/jobs/job-1", json={"domain": "team-a", "timeout": 77}, headers=_domain())
    assert resp.status_code == 200
    assert db.job_definitions.docs["job-1"]["timeout"] == 77
    assert db.job_definitions.docs["job-1"]["domain"] == "team-a"


# ── secrets masked ───────────────────────────────────────────────────────────


def test_mask_covers_sensor_uri_http_headers_and_source_url():
    sensor = mask_job_secrets(
        {"executor": {"type": "sensor", "sensor_type": "sql", "target": "select 1", "connection_uri": SQL_URI}}
    )
    assert sensor["executor"]["connection_uri"] == MASKED_SECRET
    http = mask_job_secrets(
        {
            "executor": {
                "type": "http",
                "url": "https://api.example.com",
                "headers": {"Authorization": "Bearer abc", "X-Api-Key": "k", "Accept": "application/json"},
            },
            "source": {"protocol": "git", "url": "https://user:pat123@git.example.com/repo.git"},
        }
    )
    assert http["executor"]["headers"] == {
        "Authorization": MASKED_SECRET,
        "X-Api-Key": MASKED_SECRET,
        "Accept": "application/json",
    }
    assert http["source"]["url"] == f"https://user:{MASKED_SECRET}@git.example.com/repo.git"


def test_mask_returns_a_copy():
    doc = {"executor": {"type": "sql", "query": "select 1", "connection_uri": SQL_URI}}
    mask_job_secrets(doc)
    assert doc["executor"]["connection_uri"] == SQL_URI


def test_restore_keeps_stored_secret_only_for_the_same_target():
    old = {
        "executor": {"type": "http", "url": "https://a", "headers": {"Authorization": "Bearer abc"}},
        "source": {"url": "https://user:pat123@git.example.com/repo.git"},
    }
    shown = mask_job_secrets(old)
    restored = restore_masked_secrets(shown, old)
    assert restored["executor"]["headers"]["Authorization"] == "Bearer abc"
    assert restored["source"]["url"] == old["source"]["url"]
    # A masked value carried to a different URL host is not filled in with the old password.
    moved = mask_job_secrets(old)
    moved["source"]["url"] = f"https://user:{MASKED_SECRET}@evil.example.com/repo.git"
    assert restore_masked_secrets(moved, old)["source"]["url"].endswith("@evil.example.com/repo.git")
    assert "pat123" not in restore_masked_secrets(moved, old)["source"]["url"]


def test_editing_a_sql_job_from_the_form_keeps_its_connection_uri():
    """The form loads the masked job and sends its executor back; the stored URI must survive."""
    db = FakeDB(
        [_job_doc("job-sql", "prod", executor=_sql_executor())]
    )
    with patch("scheduler.api.jobs.get_db", return_value=db):
        shown = client.get("/jobs/job-sql", headers=_admin()).json()
        assert shown["executor"]["connection_uri"] == MASKED_SECRET
        resp = client.put("/jobs/job-sql", json={"executor": shown["executor"], "priority": 7}, headers=_admin())
    assert resp.status_code == 200
    assert resp.json()["executor"]["connection_uri"] == MASKED_SECRET
    stored = db.job_definitions.docs["job-sql"]
    assert stored["executor"]["connection_uri"] == SQL_URI
    assert stored["priority"] == 7


def test_new_connection_uri_replaces_the_stored_one():
    db = FakeDB(
        [_job_doc("job-sql", "prod", executor=_sql_executor())]
    )
    new_uri = "postgres://svc:rotated@db.internal/app"
    with patch("scheduler.api.jobs.get_db", return_value=db):
        executor = {"type": "sql", "dialect": "postgres", "query": "select 1", "connection_uri": new_uri}
        assert client.put("/jobs/job-sql", json={"executor": executor}, headers=_admin()).status_code == 200
    assert db.job_definitions.docs["job-sql"]["executor"]["connection_uri"] == new_uri


def test_version_read_masks_sensor_uri_even_in_old_snapshots():
    db = FakeDB()
    sensor = {"type": "sensor", "sensor_type": "sql", "target": "select 1", "connection_uri": SQL_URI}
    # A snapshot written before sensors were masked holds the URI in clear.
    db.job_versions.docs = [
        {"job_id": "job-1", "version": 1, "domain": "prod", "before": {"executor": sensor}, "after": {"executor": sensor}}
    ]
    with patch("scheduler.api.jobs.get_db", return_value=db):
        body = client.get("/jobs/job-1/versions/1", headers=_admin()).json()
    assert body["before"]["executor"]["connection_uri"] == MASKED_SECRET
    assert body["after"]["executor"]["connection_uri"] == MASKED_SECRET


# ── HTTP jobs ────────────────────────────────────────────────────────────────


def test_http_job_validates():
    job = JobDefinition(name="ping", executor=HttpExecutor(url="https://example.com/health"))
    assert validate_job_definition(job).valid


def test_http_job_needs_a_url_with_a_scheme():
    assert not validate_job_definition(JobDefinition(name="ping", executor=HttpExecutor(url=" "))).valid
    errors = validate_job_definition(JobDefinition(name="ping", executor=HttpExecutor(url="example.com"))).errors
    assert any("http://" in e for e in errors)


# ── retry edits ──────────────────────────────────────────────────────────────


def test_retry_count_edit_is_applied_even_when_the_form_sends_the_old_max_retries():
    db = FakeDB([_job_doc("job-1", "prod", max_retries=1)])
    with patch("scheduler.api.jobs.get_db", return_value=db):
        resp = client.put("/jobs/job-1", json={"retry_count": 4, "max_retries": 1}, headers=_admin())
    assert resp.status_code == 200
    assert db.job_definitions.docs["job-1"]["max_retries"] == 4


def test_explicit_max_retries_change_wins_over_retry_count():
    assert apply_retry_count_update({"retry_count": 4, "max_retries": 2}, {"max_retries": 1}) == {"max_retries": 2}
    assert apply_retry_count_update({"retry_count": 0}, {"max_retries": 3}) == {"max_retries": 0}
    assert apply_retry_count_update({"timeout": 5}, {"max_retries": 3}) == {"timeout": 5}


# ── global locks ─────────────────────────────────────────────────────────────


def test_new_global_locks_are_refused():
    assert unsupported_field_errors({"global_locks": ["db"]})
    assert unsupported_field_errors({"global_locks": []}) == []
    # A job that already holds locks can still be edited as long as the update leaves them alone.
    assert unsupported_field_errors({"global_locks": ["db"]}, {"global_locks": ["db"]}) == []


def test_submit_with_global_locks_is_rejected():
    db = FakeDB()
    with patch("scheduler.api.jobs.get_db", return_value=db):
        resp = client.post(
            "/jobs/",
            json={"name": "locked", "executor": {"type": "shell", "script": "echo hi"}, "global_locks": ["db"]},
            headers=_admin(),
        )
    assert resp.status_code == 422
    assert db.job_definitions.docs == {}


def test_update_adding_global_locks_is_rejected():
    db = FakeDB([_job_doc("job-1", "prod")])
    with patch("scheduler.api.jobs.get_db", return_value=db):
        resp = client.put("/jobs/job-1", json={"global_locks": ["db"]}, headers=_admin())
    assert resp.status_code == 422
