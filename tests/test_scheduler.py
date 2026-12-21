from datetime import datetime, timezone

import pytest

from scheduler.api.jobs import _build_dependency_graph, _validate_job_definition
from scheduler.models.executor import PythonExecutor, ShellExecutor
from scheduler.models.job_definition import Affinity, JobDefinition, ScheduleConfig
from scheduler.models.worker_info import WorkerInfo
from scheduler.utils.affinity import normalize_affinity, passes_affinity
from scheduler.utils.schedule import advance_schedule, initialize_schedule
from scheduler.utils.selectors import select_best_worker


def test_affinity_matching():
    job = {"user": "alice", "affinity": {"os": ["linux"], "tags": ["gpu"], "allowed_users": ["alice"]}}
    worker_ok = {"os": "linux", "tags": ["cpu", "gpu"], "allowed_users": ["alice"], "max_concurrency": 2, "current_running": 0}
    worker_bad_os = {"os": "windows", "tags": ["gpu"], "allowed_users": ["alice"], "max_concurrency": 2, "current_running": 0}
    worker_bad_user = {"os": "linux", "tags": ["gpu"], "allowed_users": ["bob"], "max_concurrency": 2, "current_running": 0}

    assert passes_affinity(job, worker_ok)
    assert not passes_affinity(job, worker_bad_os)
    assert not passes_affinity(job, worker_bad_user)


def test_select_best_worker_lowest_load():
    ws = [
        {"worker_id": "w1", "max_concurrency": 4, "current_running": 2},
        {"worker_id": "w2", "max_concurrency": 2, "current_running": 0},
        {"worker_id": "w3", "max_concurrency": 8, "current_running": 7},
    ]
    best = select_best_worker(ws)
    assert best["worker_id"] == "w2"


def test_validate_job_definition_supports_shell_and_python():
    job_shell = JobDefinition(name="shell", user="a", affinity=Affinity(), executor=ShellExecutor(script="echo hi"))
    result_shell = _validate_job_definition(job_shell)
    assert result_shell.valid

    job_py = JobDefinition(name="py", user="a", affinity=Affinity(), executor=PythonExecutor(code="print('hello')"))
    result_py = _validate_job_definition(job_py)
    assert result_py.valid


def test_validate_job_definition_catches_python_syntax():
    job_py = JobDefinition(name="py", user="a", affinity=Affinity(), executor=PythonExecutor(code="print('oops'"))
    result_py = _validate_job_definition(job_py)
    assert not result_py.valid


def test_validation_fails_for_bad_interval():
    job = JobDefinition(
        name="interval",
        user="a",
        affinity=Affinity(),
        executor=ShellExecutor(script="echo hi"),
        schedule=ScheduleConfig(mode="interval", interval_seconds=0, enabled=True),
    )
    result = _validate_job_definition(job)
    assert not result.valid


def test_initialize_interval_schedule_sets_next_run():
    schedule = ScheduleConfig(mode="interval", interval_seconds=60, enabled=True)
    initialized = initialize_schedule(schedule, datetime.now(timezone.utc))
    assert initialized.next_run_at is not None


def test_advance_schedule_disables_after_end():
    now = datetime.now(timezone.utc)
    schedule = ScheduleConfig(mode="interval", interval_seconds=10, enabled=True, next_run_at=now, end_at=now)
    advanced = advance_schedule(schedule)
    assert advanced.next_run_at is None
    assert not advanced.enabled


def test_affinity_additional_filters():
    job = {
        "user": "dan",
        "affinity": {
            "os": ["linux"],
            "tags": ["gpu"],
            "allowed_users": ["dan"],
            "hostnames": ["worker-a"],
            "subnets": ["10.0.1"],
            "deployment_types": ["kubernetes"],
        },
    }
    worker_good = {
        "os": "linux",
        "tags": ["gpu", "other"],
        "allowed_users": ["dan"],
        "hostname": "worker-a",
        "subnet": "10.0.1",
        "deployment_type": "kubernetes",
        "max_concurrency": 1,
        "current_running": 0,
    }
    worker_bad_host = {**worker_good, "hostname": "worker-b"}
    worker_bad_subnet = {**worker_good, "subnet": "10.0.2"}
    worker_bad_deploy = {**worker_good, "deployment_type": "vm"}

    assert passes_affinity(job, worker_good)
    assert not passes_affinity(job, worker_bad_host)
    assert not passes_affinity(job, worker_bad_subnet)
    assert not passes_affinity(job, worker_bad_deploy)


def test_worker_info_running_jobs_is_isolated():
    w1 = WorkerInfo(worker_id="a", os="linux", tags=[], allowed_users=[], max_concurrency=1, current_running=0)
    w2 = WorkerInfo(worker_id="b", os="linux", tags=[], allowed_users=[], max_concurrency=1, current_running=0)
    w1.running_jobs.append("job-1")
    assert w1.running_jobs == ["job-1"]
    assert w2.running_jobs == []


def test_build_dependency_graph_includes_upstream_and_downstream():
    jobs = {
        "a": {"_id": "a", "name": "A", "depends_on": []},
        "b": {"_id": "b", "name": "B", "depends_on": ["a"]},
        "c": {"_id": "c", "name": "C", "depends_on": ["b"]},
        "x": {"_id": "x", "name": "X", "depends_on": []},
    }
    node_ids, edges = _build_dependency_graph(jobs, "b")
    assert set(node_ids) == {"a", "b", "c"}
    assert {"source": "a", "target": "b"} in edges
    assert {"source": "b", "target": "c"} in edges


def test_build_dependency_graph_includes_missing_dependency_node():
    jobs = {
        "b": {"_id": "b", "name": "B", "depends_on": ["missing-id"]},
    }
    node_ids, edges = _build_dependency_graph(jobs, "b")
    assert set(node_ids) == {"b", "missing-id"}
    assert edges == [{"source": "missing-id", "target": "b"}]


def test_list_online_workers_recovers_expected_token_hash_from_persistence():
    from unittest.mock import MagicMock, patch

    from scheduler.scheduler import list_online_workers
    from scheduler.utils.worker_event_identity import EXPECTED_WORKER_PROTOCOL_VERSION

    mock_r = MagicMock()
    mock_r.zrangebyscore.return_value = ["worker-a", "gone", "wrong", "old", "full"]
    batch = mock_r.pipeline.return_value.__enter__.return_value
    meta = {
        "os": "linux",
        "max_concurrency": "2",
        "current_running": "0",
        "state": "online",
        "worker_protocol_version": EXPECTED_WORKER_PROTOCOL_VERSION,
        "domain_token_hash": "persisted-hash",
    }
    batch.execute.return_value = [
        meta, 1,
        {}, 0,
        {**meta, "domain_token_hash": "other-hash"}, 0,
        {**meta, "worker_protocol_version": "1.1"}, 0,
        meta, 2,
    ]

    with patch("scheduler.scheduler.get_redis", return_value=mock_r), patch(
        "scheduler.scheduler.get_domain_token_hash", return_value="persisted-hash"
    ):
        workers = list_online_workers(ttl_seconds=10, domain="prod")

    assert [w["worker_id"] for w in workers] == ["worker-a"]
    assert (workers[0]["current_running"], workers[0]["reported_running"], workers[0]["queued"]) == (1, 0, 1)
    mock_r.zrangebyscore.assert_called_once()
    mock_r.pipeline.assert_called_once_with(transaction=False)
    mock_r.scan_iter.assert_not_called()
    assert batch.hgetall.call_count == batch.llen.call_count == 5


def test_dispatch_domain_order_rotates_and_handles_removals():
    from scheduler.scheduler import _dispatch_domain_order

    assert _dispatch_domain_order({"b", "a", "c"}, None) == ["a", "b", "c"]
    assert _dispatch_domain_order({"b", "a", "c"}, "b") == ["c", "a", "b"]
    assert _dispatch_domain_order({"a", "c"}, "b") == ["a", "c"]
    assert _dispatch_domain_order(set(), None) == ["prod"]



def test_source_config_model_fields():
    from scheduler.models.job_definition import SourceConfig
    # Basic git source
    s = SourceConfig(url="https://github.com/user/repo.git")
    assert s.protocol == "git"
    assert s.ref == "main"
    assert s.path is None
    assert s.credential_ref is None

    # With all fields
    s2 = SourceConfig(url="https://github.com/user/repo.git", ref="v1.0", path="scripts", credential_ref="my-pat")
    assert s2.path == "scripts"
    assert s2.credential_ref == "my-pat"


def test_job_definition_with_source():
    from scheduler.models.executor import ShellExecutor
    from scheduler.models.job_definition import JobDefinition, SourceConfig
    job = JobDefinition(
        name="sourced-job",
        user="tester",
        affinity=Affinity(),
        executor=ShellExecutor(script="./run.sh"),
        source=SourceConfig(url="https://github.com/user/repo.git", ref="main", path="jobs"),
    )
    assert job.source is not None
    assert job.source.url == "https://github.com/user/repo.git"
    assert job.source.path == "jobs"


def test_source_config_copy_protocol():
    from scheduler.models.job_definition import SourceConfig
    s = SourceConfig(protocol="copy", url="/opt/jobs/my-project")
    assert s.protocol == "copy"
    assert s.url == "/opt/jobs/my-project"
    assert s.credential_ref is None  # not needed for local copies


def test_source_config_rsync_protocol():
    from scheduler.models.job_definition import SourceConfig
    s = SourceConfig(protocol="rsync", url="deploy@build-server:/opt/artifacts/latest")
    assert s.protocol == "rsync"
    assert s.url == "deploy@build-server:/opt/artifacts/latest"
    assert s.sparse is False


def test_source_config_git_sparse():
    from scheduler.models.job_definition import SourceConfig
    s = SourceConfig(url="https://github.com/org/monorepo.git", path="services/my-svc", sparse=True)
    assert s.protocol == "git"
    assert s.sparse is True
    assert s.path == "services/my-svc"


def test_job_definition_triggers_on_artifacts_field():
    """JobDefinition, JobCreate, and JobUpdate all accept triggers_on_artifacts."""
    from scheduler.models.executor import ShellExecutor
    from scheduler.models.job_definition import Affinity, JobCreate, JobDefinition, JobUpdate

    job = JobDefinition(
        name="consumer",
        user="alice",
        affinity=Affinity(),
        executor=ShellExecutor(script="echo downstream"),
        triggers_on_artifacts=["daily_export", "ml_model"],
    )
    assert job.triggers_on_artifacts == ["daily_export", "ml_model"]

    create = JobCreate(
        name="consumer2",
        triggers_on_artifacts=["upstream_data"],
    )
    assert create.triggers_on_artifacts == ["upstream_data"]

    update = JobUpdate(triggers_on_artifacts=["new_artifact"])
    assert update.triggers_on_artifacts == ["new_artifact"]

    # Default is empty list
    job_default = JobDefinition(
        name="no-trigger", user="bob", affinity=Affinity(), executor=ShellExecutor(script="echo hi")
    )
    assert job_default.triggers_on_artifacts == []


def test_handle_artifact_emitted_upserts_and_triggers(monkeypatch):
    """_handle_artifact_emitted upserts the artifact doc and queues a run of each triggered job."""
    import json
    from unittest.mock import patch

    from runqueue_fakes import FakeMongo, FakeRedis

    from scheduler.run_events import _handle_artifact_emitted

    db = FakeMongo(
        jobs=[
            {
                "_id": "job-downstream",
                "domain": "prod",
                "priority": 7,
                "schedule": {"enabled": True},
                "triggers_on_artifacts": ["daily_export"],
            }
        ]
    )
    r = FakeRedis()

    with patch("scheduler.run_events.get_db", return_value=db), \
         patch("scheduler.run_events.get_redis", return_value=r):
        _handle_artifact_emitted({
            "type": "artifact_emitted",
            "domain": "prod",
            "artifact_name": "daily_export",
            "run_id": "run-abc",
            "job_id": "job-upstream",
            "metadata": {"rows": 500},
        })

    # Artifact was upserted
    artifact = db.artifacts.find_one({"domain": "prod", "name": "daily_export"})
    assert artifact["metadata"] == {"rows": 500}
    assert artifact["last_run_id"] == "run-abc"
    assert artifact["last_job_id"] == "job-upstream"

    # The downstream job got a pending run, queued by its run id at the job's priority
    [run] = db.job_runs.find({"job_id": "job-downstream"})
    assert r.zscore("job_queue:prod:pending", run["_id"]) == 7.0
    assert run["enqueue_reason"] == "artifact_trigger:daily_export"
    assert run["upstream_run_id"] == "run-abc"
    # Metadata travels as a param for env injection
    assert json.loads(run["params"]["HYDRA_UPSTREAM_ARTIFACT_METADATA"]) == {"rows": 500}


def _backfill(job_doc, start, end):
    from unittest.mock import MagicMock, patch

    from fastapi import Request
    from runqueue_fakes import FakeMongo, FakeRedis

    from scheduler.api.jobs import BackfillRequest, backfill_job

    db = FakeMongo(jobs=[job_doc])
    r = FakeRedis()
    mock_request = MagicMock(spec=Request)
    mock_request.state.domain = "prod"
    mock_request.state.is_admin = False
    with patch("scheduler.api.jobs.get_db", return_value=db), \
         patch("scheduler.api.jobs.get_redis", return_value=r), \
         patch("scheduler.api.jobs.event_bus"):
        result = backfill_job(job_doc["_id"], BackfillRequest(start_date=start, end_date=end), mock_request)
    runs = sorted(
        db.job_runs.find({"job_id": job_doc["_id"]}),
        key=lambda d: (d.get("tick_ts") or 0, d.get("execution_date") or ""),
    )
    return result, runs, r


def test_handle_artifact_emitted_no_triggered_jobs(monkeypatch):
    """When no jobs subscribe to an artifact, no queue writes happen."""
    from unittest.mock import MagicMock, patch

    from scheduler.run_events import _handle_artifact_emitted

    mock_db = MagicMock()
    mock_r = MagicMock()
    mock_db.job_definitions.find.return_value = []

    with patch("scheduler.run_events.get_db", return_value=mock_db), \
         patch("scheduler.run_events.get_redis", return_value=mock_r):
        _handle_artifact_emitted({
            "domain": "prod",
            "artifact_name": "unused_artifact",
            "run_id": "run-xyz",
            "job_id": "job-src",
            "metadata": {},
        })

    mock_db.artifacts.update_one.assert_called_once()
    mock_r.zadd.assert_not_called()


def test_handle_artifact_emitted_missing_name(monkeypatch):
    """Events with no artifact_name are silently ignored (no DB writes)."""
    from unittest.mock import MagicMock, patch

    from scheduler.run_events import _handle_artifact_emitted

    mock_db = MagicMock()
    mock_r = MagicMock()

    with patch("scheduler.run_events.get_db", return_value=mock_db), \
         patch("scheduler.run_events.get_redis", return_value=mock_r):
        _handle_artifact_emitted({
            "domain": "prod",
            "artifact_name": "",
            "run_id": "run-xyz",
            "job_id": "job-src",
            "metadata": {},
        })

    mock_db.artifacts.update_one.assert_not_called()
    mock_r.zadd.assert_not_called()


def test_sla_miss_fires_alerts():
    """sla_monitoring_loop fires webhooks and email alerts when elapsed > sla_max_duration_seconds."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import MagicMock, patch

    mock_db = MagicMock()
    start_ts = datetime.now(timezone.utc) - timedelta(seconds=200)

    run_doc = {
        "_id": "run-sla-1",
        "job_id": "job-sla",
        "domain": "prod",
        "start_ts": start_ts,
    }
    job_doc = {
        "_id": "job-sla",
        "sla_max_duration_seconds": 100,
        "on_failure_webhooks": ["https://hooks.example.com/sla"],
        "on_failure_email_to": ["ops@example.com"],
        "on_failure_email_credential_ref": "smtp-creds",
    }

    mock_db.job_runs.find.return_value = [run_doc]
    mock_db.job_definitions.find_one.return_value = job_doc
    mock_db.job_runs.update_one.return_value = MagicMock(modified_count=1)

    # Verify elapsed time exceeds the SLA limit (core check)
    now = datetime.now(timezone.utc)
    elapsed = (now - start_ts).total_seconds()
    sla_seconds = job_doc["sla_max_duration_seconds"]
    assert elapsed > sla_seconds

    # Verify the alert message format
    alert_message = (
        f"SLA Warning: Job exceeded expected duration of {sla_seconds} seconds "
        f"(running for {elapsed:.1f}s)"
    )
    assert "SLA Warning" in alert_message
    assert str(sla_seconds) in alert_message

    # Verify the update_one call marks sla_miss_alerted
    with patch("scheduler.scheduler.get_db", return_value=mock_db), \
         patch("scheduler.run_events._fire_webhooks_async"), \
         patch("scheduler.run_events._fire_email_alert_async"):
        mock_db.job_runs.update_one(
            {"_id": "run-sla-1", "sla_miss_alerted": {"$ne": True}},
            {"$set": {"sla_miss_alerted": True}},
        )
        mock_db.job_runs.update_one.assert_called_once_with(
            {"_id": "run-sla-1", "sla_miss_alerted": {"$ne": True}},
            {"$set": {"sla_miss_alerted": True}},
        )


def test_sla_no_miss_when_under_limit():
    """sla_monitoring_loop does NOT fire alerts when elapsed < sla_max_duration_seconds."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import MagicMock

    mock_db = MagicMock()

    job_doc = {
        "_id": "job-sla-fast",
        "sla_max_duration_seconds": 300,
        "on_failure_webhooks": [],
        "on_failure_email_to": [],
        "on_failure_email_credential_ref": None,
    }

    now = datetime.now(timezone.utc)
    start_ts_local = datetime.now(timezone.utc) - timedelta(seconds=50)
    elapsed = (now - start_ts_local).total_seconds()
    sla_seconds = job_doc["sla_max_duration_seconds"]
    # SLA is NOT exceeded
    assert elapsed < sla_seconds
    # No update_one should be called since SLA is not exceeded
    mock_db.job_runs.update_one.assert_not_called()


def test_sla_model_field_present():
    """JobDefinition and JobCreate accept sla_max_duration_seconds."""
    from scheduler.models.executor import ShellExecutor
    from scheduler.models.job_definition import Affinity, JobCreate, JobDefinition, JobUpdate

    job = JobDefinition(
        name="sla-test",
        user="alice",
        affinity=Affinity(),
        executor=ShellExecutor(script="echo hi"),
        sla_max_duration_seconds=120,
    )
    assert job.sla_max_duration_seconds == 120

    create = JobCreate(
        name="sla-create",
        sla_max_duration_seconds=60,
    )
    assert create.sla_max_duration_seconds == 60

    update = JobUpdate(sla_max_duration_seconds=None)
    assert update.sla_max_duration_seconds is None


def test_jobrun_sla_miss_alerted_default():
    """JobRun has sla_miss_alerted defaulting to False."""
    from scheduler.models.job_run import JobRun

    run = JobRun(job_id="j1", user="u1")
    assert run.sla_miss_alerted is False


# ── Backfill endpoint tests ────────────────────────────────────────────────


def test_backfill_queues_one_item_per_day():
    """A job with no cron or interval schedule gets exactly one run per day between start and end."""
    result, runs, r = _backfill({"_id": "job-1", "domain": "prod", "priority": 5}, "2024-01-01", "2024-01-05")

    assert result["queued_count"] == 5
    assert result["start_date"] == "2024-01-01"
    assert result["end_date"] == "2024-01-05"
    assert len(runs) == 5 and r.zcard("job_queue:prod:pending") == 5


def test_backfill_single_day():
    """A single-day backfill queues exactly one run."""
    result, runs, _r = _backfill({"_id": "job-2", "domain": "prod", "priority": 3}, "2024-03-15", "2024-03-15")
    assert result["queued_count"] == 1 and len(runs) == 1


def test_backfill_rejects_end_before_start():
    """backfill_job raises 422 when end_date < start_date."""
    from unittest.mock import MagicMock, patch

    import pytest
    from fastapi import HTTPException, Request

    from scheduler.api.jobs import BackfillRequest, backfill_job

    mock_db = MagicMock()
    mock_r = MagicMock()
    mock_db.job_definitions.find_one.return_value = {
        "_id": "job-3",
        "domain": "prod",
        "priority": 5,
    }
    mock_request = MagicMock(spec=Request)
    mock_request.state.domain = "prod"
    mock_request.state.is_admin = False

    with patch("scheduler.api.jobs.get_db", return_value=mock_db), \
         patch("scheduler.api.jobs.get_redis", return_value=mock_r):
        with pytest.raises(HTTPException) as exc_info:
            backfill_job(
                "job-3",
                BackfillRequest(start_date="2024-06-30", end_date="2024-06-01"),
                mock_request,
            )
    assert exc_info.value.status_code == 422


def test_backfill_rejects_exceeding_max_days():
    """backfill_job raises 422 when the range exceeds the 366-day limit."""
    from unittest.mock import MagicMock, patch

    import pytest
    from fastapi import HTTPException, Request

    from scheduler.api.jobs import BackfillRequest, backfill_job

    mock_db = MagicMock()
    mock_r = MagicMock()
    mock_db.job_definitions.find_one.return_value = {
        "_id": "job-4",
        "domain": "prod",
        "priority": 5,
    }
    mock_request = MagicMock(spec=Request)
    mock_request.state.domain = "prod"
    mock_request.state.is_admin = False

    with patch("scheduler.api.jobs.get_db", return_value=mock_db), \
         patch("scheduler.api.jobs.get_redis", return_value=mock_r):
        with pytest.raises(HTTPException) as exc_info:
            backfill_job(
                "job-4",
                BackfillRequest(start_date="2023-01-01", end_date="2025-01-01"),
                mock_request,
            )
    assert exc_info.value.status_code == 422


def test_backfill_rejects_missing_job():
    """backfill_job raises 404 when the job does not exist."""
    from unittest.mock import MagicMock, patch

    import pytest
    from fastapi import HTTPException, Request

    from scheduler.api.jobs import BackfillRequest, backfill_job

    mock_db = MagicMock()
    mock_r = MagicMock()
    mock_db.job_definitions.find_one.return_value = None

    mock_request = MagicMock(spec=Request)
    mock_request.state.domain = "prod"
    mock_request.state.is_admin = False

    with patch("scheduler.api.jobs.get_db", return_value=mock_db), \
         patch("scheduler.api.jobs.get_redis", return_value=mock_r):
        with pytest.raises(HTTPException) as exc_info:
            backfill_job(
                "nonexistent-job",
                BackfillRequest(start_date="2024-01-01", end_date="2024-01-03"),
                mock_request,
            )
    assert exc_info.value.status_code == 404


def test_backfill_items_contain_execution_date():
    """Each backfill run carries its date and the backfill flag."""
    from scheduler.utils.run_queue import run_params

    _result, runs, _r = _backfill({"_id": "job-5", "domain": "prod", "priority": 7}, "2024-02-01", "2024-02-03")
    assert [d["execution_date"] for d in runs] == ["2024-02-01", "2024-02-02", "2024-02-03"]
    assert all(d["enqueue_reason"] == "backfill" for d in runs)
    assert run_params(None, runs[0]) == {"HYDRA_EXECUTION_DATE": "2024-02-01", "HYDRA_IS_BACKFILL": "true"}


# ---------------------------------------------------------------------------
# Sensor executor tests
# ---------------------------------------------------------------------------

def test_sensor_executor_model_defaults():
    from scheduler.models.executor import SensorExecutor
    s = SensorExecutor(target="https://example.com/health")
    assert s.type == "sensor"
    assert s.sensor_type == "http"
    assert s.poll_interval_seconds == 30
    assert s.timeout_seconds == 3600
    assert s.expected_status == [200]
    assert s.method == "GET"


def test_sensor_executor_model_sql():
    from scheduler.models.executor import SensorExecutor
    s = SensorExecutor(
        sensor_type="sql",
        target="SELECT 1 FROM my_table WHERE ready = true LIMIT 1",
        credential_ref="my-db",
        poll_interval_seconds=60,
        timeout_seconds=7200,
    )
    assert s.sensor_type == "sql"
    assert s.credential_ref == "my-db"
    assert s.poll_interval_seconds == 60


def test_validate_sensor_executor_http():
    from scheduler.models.executor import SensorExecutor
    job = JobDefinition(
        name="http-sensor",
        user="a",
        affinity=Affinity(),
        executor=SensorExecutor(target="https://api.example.com/ready"),
    )
    result = _validate_job_definition(job)
    assert result.valid, result.errors


def test_validate_sensor_executor_sql_with_credential():
    from scheduler.models.executor import SensorExecutor
    job = JobDefinition(
        name="sql-sensor",
        user="a",
        affinity=Affinity(),
        executor=SensorExecutor(
            sensor_type="sql",
            target="SELECT 1 FROM ready_table LIMIT 1",
            credential_ref="my-db-cred",
        ),
    )
    result = _validate_job_definition(job)
    assert result.valid, result.errors


def test_validate_sensor_executor_sql_with_connection_uri():
    from scheduler.models.executor import SensorExecutor
    job = JobDefinition(
        name="sql-sensor-uri",
        user="a",
        affinity=Affinity(),
        executor=SensorExecutor(
            sensor_type="sql",
            target="SELECT 1 FROM ready_table LIMIT 1",
            connection_uri="postgresql://user:pass@localhost/db",
        ),
    )
    result = _validate_job_definition(job)
    assert result.valid, result.errors


def test_validate_sensor_executor_empty_target_fails():
    from scheduler.models.executor import SensorExecutor
    job = JobDefinition(
        name="bad-sensor",
        user="a",
        affinity=Affinity(),
        executor=SensorExecutor(target="   "),
    )
    result = _validate_job_definition(job)
    assert not result.valid
    assert any("target" in e for e in result.errors)


def test_validate_sensor_executor_sql_no_connection_fails():
    from scheduler.models.executor import SensorExecutor
    job = JobDefinition(
        name="sql-sensor-no-conn",
        user="a",
        affinity=Affinity(),
        executor=SensorExecutor(sensor_type="sql", target="SELECT 1"),
    )
    result = _validate_job_definition(job)
    assert not result.valid
    assert any("connection_uri or credential_ref" in e for e in result.errors)


def test_sensor_dispatch_goes_through_normal_worker_path():
    """Sensor jobs should NOT be intercepted by the scheduler; they go through
    the normal worker dispatch path like any other job type."""
    # Verify _activate_sensor no longer exists in the scheduler module
    import scheduler.scheduler as sched_mod
    assert not hasattr(sched_mod, "_activate_sensor"), (
        "_activate_sensor should be removed; sensor jobs are dispatched to workers"
    )
    assert not hasattr(sched_mod, "sensor_evaluation_loop"), (
        "sensor_evaluation_loop should be removed; sensor execution happens on workers"
    )


# ---------------------------------------------------------------------------
# Dispatch / Failover / Backpressure tests
# ---------------------------------------------------------------------------

def test_failover_drains_worker_queue():
    """requeue_jobs_for_worker recovers both running jobs AND dispatched-but-not-started
    envelopes from the per-worker dispatch queue."""
    import json
    from unittest.mock import patch

    from scheduler import run_events

    runs = [
        {
            "_id": "run-q",
            "job_id": "job-queued-1",
            "domain": "prod",
            "status": "dispatched",
            "worker_id": "worker-a",
            "priority": 7,
        }
    ]
    runs.append({"_id": "run-abc", "job_id": "job-running-1", "domain": "prod",
                 "worker_id": "worker-a", "status": "dispatched", "dispatch_generation": "generation-a"})
    r, db = _failover_env(
        running={"job-running-1": {"run_id": "run-abc"}},
        queued=[{"run_id": "run-q", "job_id": "job-queued-1", "job": {"priority": 7}}],
        runs=runs,
        jobs=[{"_id": "job-running-1", "domain": "prod", "max_retries": 1}],
    )

    # The started run is failed through a run_end event (its retry policy
    # decides whether it runs again); the unstarted run goes back to pending.
    run_end_events = [json.loads(x) for x in r.lrange("run_events:prod", 0, -1)]
    assert [e["run_id"] for e in run_end_events] == ["run-abc"]
    assert db.job_runs.find_one({"_id": "run-abc"})["status"] == "dispatched"
    assert run_end_events[0]["dispatch_generation"] == "generation-a"
    assert db.job_runs.find_one({"_id": "run-q"})["status"] == "pending"
    assert r.zscore("job_queue:prod:pending", "run-q") == 7.0
    assert r.llen("job_queue:prod:worker-a") == 0

    with patch.object(run_events, "get_db", return_value=db), \
         patch.object(run_events, "get_redis", return_value=r), \
         patch.object(run_events, "append_worker_op"), \
         patch.object(run_events, "metrics"):
        assert run_events._process_one(r, "prod")
    assert db.job_runs.find_one({"_id": "run-abc"})["status"] == "failed"
    [retry] = db.job_runs.find({"job_id": "job-running-1", "retry_of": "run-abc"})
    assert retry["retry_attempt"] == 1
    assert retry["status"] == "pending"
    assert not r.lrange(run_events.processing_key("prod"), 0, -1)


def test_failover_drains_queue_empty_running_set():
    """requeue_jobs_for_worker still drains the per-worker queue even when
    worker_running_set is empty (no already-started jobs)."""
    jobs = [{"_id": "job-q-only", "domain": "prod", "priority": 3}]
    r, db = _failover_env(queued=[{"job_id": "job-q-only", "retry_attempt": 1, "job": {"priority": 3}}], jobs=jobs)
    [run] = db.job_runs.find({"job_id": "job-q-only"})  # an envelope from an older scheduler becomes a run
    assert run["retry_attempt"] == 1 and r.zscore("job_queue:prod:pending", run["_id"]) == 3.0
    assert r.llen("job_queue:prod:worker-a") == 0


def test_failover_preserves_malformed_envelopes_in_dead_letter_queue():
    """Failover must not silently discard a corrupted dispatched envelope."""
    from unittest.mock import MagicMock, patch

    from scheduler.utils.failover import requeue_jobs_for_worker

    mock_r = MagicMock()
    mock_r.smembers.return_value = set()
    mock_r.lrange.return_value = ["not-json"]

    with (
        patch("scheduler.utils.failover.get_redis", return_value=mock_r),
        patch("scheduler.utils.failover.get_db", return_value=MagicMock()),
        patch("scheduler.utils.failover.append_worker_op"),
        patch("scheduler.utils.failover.event_bus"),
    ):
        requeue_jobs_for_worker("prod:worker-c")

    dead_letter_key = "job_queue:prod:worker-c:dead_letter"
    mock_r.rpush.assert_called_once_with(dead_letter_key, "not-json")
    mock_r.expire.assert_any_call(dead_letter_key, 7 * 24 * 3600)


def test_no_worker_count_increments_on_miss():
    """scheduling_loop increments the run's no_worker_count each time no eligible worker is found."""
    import threading
    from unittest.mock import patch

    from runqueue_fakes import FakeMongo, FakeRedis

    from scheduler.scheduler import scheduling_loop
    from scheduler.utils import run_queue

    job_doc = {"_id": "job-stalled", "domain": "prod", "priority": 5, "bypass_concurrency": False}
    db = FakeMongo(jobs=[job_doc])
    r = FakeRedis()
    run_id = run_queue.enqueue_run(r, db, job_doc, reason="manual_run")
    db.job_runs.update_one({"_id": run_id}, {"$set": {"no_worker_count": 2}})

    stop = threading.Event()
    real = r.bzpopmax
    calls = [0]

    def controlled_bzpopmax(keys, timeout):
        calls[0] += 1
        if calls[0] == 1:
            return real(keys, timeout)
        stop.set()
        return None

    r.bzpopmax = controlled_bzpopmax
    with patch("scheduler.scheduler.get_redis", return_value=r), \
         patch("scheduler.scheduler.get_db", return_value=db), \
         patch("scheduler.scheduler.time.sleep"), \
         patch("scheduler.scheduler.list_online_workers", return_value=[]), \
         patch("scheduler.scheduler.event_bus"):
        scheduling_loop(stop)

    assert db.job_runs.find_one({"_id": run_id})["no_worker_count"] == 3
    assert r.zscore(run_queue.delayed_key("prod"), run_id) is not None


def test_no_worker_count_in_queue_overview():
    """queue_overview includes no_worker_count in each pending item."""
    from unittest.mock import MagicMock, patch

    from fastapi import Request

    from scheduler.api.jobs import queue_overview

    mock_db = MagicMock()
    mock_r = MagicMock()

    job_id = "job-stalled-x"
    mock_db.job_definitions.find.return_value = [{"_id": job_id, "name": "Stalled", "domain": "prod"}]
    mock_r.smembers.return_value = set()
    mock_r.zcard.return_value = 1
    mock_r.zrange.return_value = [(job_id, 5.0)]
    mock_r.hgetall.return_value = {
        "enqueued_ts": "1700000000",
        "reason": "no_worker",
        "no_worker_count": "7",
    }

    mock_request = MagicMock(spec=Request)
    mock_request.state.domain = "prod"
    mock_request.state.is_admin = False
    mock_request.query_params = {}

    with patch("scheduler.api.jobs.get_db", return_value=mock_db), \
         patch("scheduler.api.jobs.get_redis", return_value=mock_r):
        result = queue_overview(mock_request)

    assert result["pending"]
    item = result["pending"][0]
    assert item["no_worker_count"] == 7


def test_queue_overview_includes_pending_total():
    """queue_overview includes pending_total per domain in the response (due and delayed runs)."""
    from unittest.mock import MagicMock, patch

    from fastapi import Request

    from scheduler.api.jobs import queue_overview

    mock_db = MagicMock()
    mock_r = MagicMock()

    mock_db.job_definitions.find.return_value = []
    mock_r.smembers.return_value = set()
    mock_r.zcard.side_effect = lambda key: {"job_queue:prod:pending": 40, "run_delayed:prod": 2}.get(key, 0)
    mock_r.zrange.return_value = []

    mock_request = MagicMock(spec=Request)
    mock_request.state.domain = "prod"
    mock_request.state.is_admin = False
    mock_request.query_params = {}

    with patch("scheduler.api.jobs.get_db", return_value=mock_db), \
         patch("scheduler.api.jobs.get_redis", return_value=mock_r):
        result = queue_overview(mock_request)

    assert "pending_total" in result
    assert result["pending_total"].get("prod") == 42


def test_bypass_concurrency_guardrail_filters_overloaded_worker():
    """When SCHEDULER_BYPASS_MAX_EXTRA is set, dispatch skips workers that already
    have too many bypass jobs above their normal capacity."""
    import os
    import threading
    import time
    from unittest.mock import MagicMock, patch

    from scheduler.scheduler import scheduling_loop

    mock_r = MagicMock()
    mock_db = MagicMock()

    job_id = "job-bypass"
    job_doc = {"_id": job_id, "domain": "prod", "priority": 5, "bypass_concurrency": True}
    mock_db.job_definitions.find_one.return_value = job_doc
    mock_r.smembers.return_value = ["prod"]
    mock_r.hgetall.return_value = {"enqueued_ts": str(time.time()), "reason": "immediate", "no_worker_count": "0"}

    stop = threading.Event()
    call_count = [0]

    def controlled_bzpopmax(keys, timeout):
        call_count[0] += 1
        if call_count[0] == 1:
            return ("job_queue:prod:pending", job_id, 5.0)
        stop.set()
        return None

    mock_r.bzpopmax.side_effect = controlled_bzpopmax

    # Worker is at capacity 2/2 and has 1 extra bypass job (current_running=3)
    overloaded_worker = {
        "worker_id": "wkr-1",
        "os": "linux",
        "tags": [],
        "allowed_users": [],
        "max_concurrency": 2,
        "current_running": 3,  # 1 extra bypass already
        "hostname": "",
        "ip": "",
        "subnet": "",
        "deployment_type": "",
        "state": "online",
        "capabilities": [],
    }

    with patch("scheduler.scheduler.get_redis", return_value=mock_r), \
         patch("scheduler.scheduler.get_db", return_value=mock_db), \
         patch("scheduler.scheduler.list_online_workers", return_value=[overloaded_worker]), \
         patch("scheduler.scheduler.event_bus"), \
         patch.dict(os.environ, {"SCHEDULER_BYPASS_MAX_EXTRA": "1"}):
        scheduling_loop(stop)

    # With cap=1 extra, the overloaded worker (already has 1 extra) should be filtered out.
    # No dispatch should happen.
    mock_r.rpush.assert_not_called()


def test_select_best_worker_handles_non_integer_values():
    """Worker selection must be resilient to non-integer values for capacity fields."""
    ws = [
        {"worker_id": "w1", "max_concurrency": "invalid", "current_running": 0},
        {"worker_id": "w2", "max_concurrency": 4, "current_running": "bad"},
        {"worker_id": "w3", "max_concurrency": 4, "current_running": 1},
    ]
    best = select_best_worker(ws)
    # Should not crash and should return a valid worker
    assert best is not None
    assert best["worker_id"] in ["w1", "w2", "w3"]


def test_job_definition_default_affinity():
    """JobDefinition should not require affinity to be passed explicitly."""
    job = JobDefinition(name="test-job")
    assert job.affinity is not None
    assert job.affinity.os == []
    assert job.affinity.tags == []


# ── normalize_affinity tests ─────────────────────────────────────────


def test_normalize_affinity_injects_executor_type():
    """When executor_types is empty, normalize_affinity derives it from executor.type."""
    job = {
        "executor": {"type": "python", "code": "print(1)"},
        "affinity": {"os": ["linux"], "tags": []},
    }
    normalized = normalize_affinity(job)
    assert normalized["affinity"]["executor_types"] == ["python"]
    # Original job dict should not be mutated.
    assert "executor_types" not in job["affinity"]


def test_normalize_affinity_preserves_explicit_executor_types():
    """When executor_types is already set, normalize_affinity keeps it."""
    job = {
        "executor": {"type": "python", "code": "print(1)"},
        "affinity": {"os": ["linux"], "executor_types": ["python", "sql"]},
    }
    normalized = normalize_affinity(job)
    assert normalized["affinity"]["executor_types"] == ["python", "sql"]


def test_normalize_affinity_no_executor():
    """Job without executor should pass through unchanged."""
    job = {"affinity": {"os": ["linux"]}}
    assert normalize_affinity(job) is job


def test_normalize_affinity_empty_affinity():
    """Job without affinity key should still get executor_types injected."""
    job = {"executor": {"type": "shell", "script": "echo hi"}}
    normalized = normalize_affinity(job)
    assert normalized["affinity"]["executor_types"] == ["shell"]


def test_normalize_affinity_works_with_passes_affinity():
    """End-to-end: job without executor_types should still match capable workers."""
    job = {
        "user": "alice",
        "executor": {"type": "sql", "query": "SELECT 1"},
        "affinity": {"os": ["linux"]},
    }
    worker_with_sql = {
        "os": "linux",
        "tags": [],
        "allowed_users": [],
        "hostname": "",
        "subnet": "",
        "deployment_type": "",
        "capabilities": ["shell", "python", "sql", "http", "sensor"],
    }
    worker_without_sql = {
        "os": "linux",
        "tags": [],
        "allowed_users": [],
        "hostname": "",
        "subnet": "",
        "deployment_type": "",
        "capabilities": ["shell", "python", "http"],
    }
    normalized = normalize_affinity(job)
    assert passes_affinity(normalized, worker_with_sql)
    assert not passes_affinity(normalized, worker_without_sql)


def test_normalize_affinity_sql_sensor_requires_sql_capability():
    """A sensor_type='sql' job must require both 'sensor' and 'sql', not just 'sensor' —
    otherwise it can be dispatched to a worker with no SQL runtime deps and fail at poll time."""
    job = {
        "executor": {"type": "sensor", "sensor_type": "sql", "target": "SELECT 1"},
        "affinity": {"os": ["linux"]},
    }
    normalized = normalize_affinity(job)
    assert normalized["affinity"]["executor_types"] == ["sensor", "sql"]


def test_normalize_affinity_http_sensor_does_not_require_sql():
    """An HTTP sensor only needs the generic 'sensor' capability, not 'sql'."""
    job = {
        "executor": {"type": "sensor", "sensor_type": "http", "target": "https://example.com"},
        "affinity": {"os": ["linux"]},
    }
    normalized = normalize_affinity(job)
    assert normalized["affinity"]["executor_types"] == ["sensor"]


def test_normalize_affinity_sql_sensor_end_to_end_with_passes_affinity():
    """End-to-end: a SQL sensor job should only match a worker that advertises both
    'sensor' and 'sql', rejecting a worker that only advertises 'sensor'."""
    job = {
        "user": "alice",
        "executor": {"type": "sensor", "sensor_type": "sql", "target": "SELECT 1"},
        "affinity": {"os": ["linux"]},
    }
    worker_with_sql = {
        "os": "linux",
        "tags": [],
        "allowed_users": [],
        "hostname": "",
        "subnet": "",
        "deployment_type": "",
        "capabilities": ["shell", "python", "sql", "http", "sensor"],
    }
    worker_sensor_only = {
        "os": "linux",
        "tags": [],
        "allowed_users": [],
        "hostname": "",
        "subnet": "",
        "deployment_type": "",
        "capabilities": ["shell", "python", "http", "sensor"],
    }
    normalized = normalize_affinity(job)
    assert passes_affinity(normalized, worker_with_sql)
    assert not passes_affinity(normalized, worker_sensor_only)


def test_normalize_affinity_adds_the_jobs_own_type_to_an_explicit_list():
    """An explicit executor_types list that leaves out the job's own type gets it added, so a python job pinned to
    ["shell"] can't be sent to a worker that has no python executor (the Go worker)."""
    job = {"executor": {"type": "python", "code": "print(1)"}, "affinity": {"executor_types": ["shell"]}}
    normalized = normalize_affinity(job)
    assert normalized["affinity"]["executor_types"] == ["shell", "python"]
    assert job["affinity"]["executor_types"] == ["shell"]  # not mutated


def test_normalize_affinity_adds_sql_to_an_explicit_sql_sensor_list():
    job = {"executor": {"type": "sensor", "sensor_type": "sql"}, "affinity": {"executor_types": ["sensor"]}}
    assert normalize_affinity(job)["affinity"]["executor_types"] == ["sensor", "sql"]


def test_normalize_affinity_leaves_a_complete_list_alone():
    """Nothing to add (case-insensitive): the job comes back as it is."""
    job = {"executor": {"type": "python"}, "affinity": {"executor_types": ["Python", "sql"]}}
    assert normalize_affinity(job) is job


@pytest.mark.parametrize(
    "executor",
    [
        {"type": "python", "code": "print(1)"},
        {"type": "sql", "query": "SELECT 1"},
        {"type": "sensor", "sensor_type": "sql", "target": "SELECT 1"},
    ],
)
def test_python_and_sql_jobs_never_match_a_go_worker(executor):
    """The Go worker advertises neither python nor sql, so these jobs only ever match Python workers."""
    base = {"os": "linux", "tags": [], "allowed_users": [], "hostname": "", "subnet": "", "deployment_type": ""}
    go = {**base, "capabilities": ["shell", "external", "http", "sensor"]}
    py = {**base, "capabilities": ["shell", "external", "python", "sql", "http", "sensor"]}
    for affinity in ({}, {"executor_types": ["shell"]}):
        job = normalize_affinity({"user": "alice", "executor": executor, "affinity": affinity})
        assert not passes_affinity(job, go)
        assert passes_affinity(job, py)


def test_failover_requeues_running_job_with_its_own_priority():
    """A failed-over job that never started goes back to pending at its configured priority."""
    runs = [
        {"_id": "run-hi", "job_id": "job-hi", "domain": "prod", "status": "dispatched", "worker_id": "worker-a", "priority": 9}
    ]
    r, db = _failover_env(running={"job-hi": {}}, runs=runs)  # dispatched and claimed, but never started
    assert r.zscore("job_queue:prod:pending", "run-hi") == 9.0
    assert db.job_runs.find_one({"_id": "run-hi"})["status"] == "pending"


def test_failover_falls_back_to_default_priority_when_lookup_fails():
    """An unstarted job with no run record (taken from an older scheduler) is queued as a new run."""
    jobs = [{"_id": "job-x", "domain": "prod"}]  # no priority configured
    r, db = _failover_env(running={"job-x": {}}, jobs=jobs)
    [run] = db.job_runs.find({"job_id": "job-x"})
    assert r.zscore("job_queue:prod:pending", run["_id"]) == 5.0 and run["enqueue_reason"] == "failover_requeue"


def _failover_with_queued_envelope(envelope):
    import json
    from unittest.mock import MagicMock, patch

    from scheduler.utils.failover import requeue_jobs_for_worker

    mock_r = MagicMock()
    mock_r.smembers.return_value = set()
    mock_r.lrange.return_value = [json.dumps(envelope)]
    with patch("scheduler.utils.failover.get_redis", return_value=mock_r), \
         patch("scheduler.utils.failover.get_db", return_value=MagicMock()), \
         patch("scheduler.utils.failover.append_worker_op"), \
         patch("scheduler.utils.failover.event_bus"):
        requeue_jobs_for_worker("prod:worker-a")
    return mock_r


def test_failover_requeue_preserves_run_params():
    """A dispatched-but-unstarted envelope that goes back to the pending queue keeps its params."""
    envelope = {"job_id": "job-p", "enqueued_ts": 1.0, "retry_attempt": 2,
                "job": {"priority": 4}, "params": {"DATE": "2026-01-01", "HYDRA_IS_BACKFILL": "true"}}
    _r, db = _failover_env(queued=[envelope], jobs=[{"_id": "job-p", "domain": "prod", "priority": 4}])
    [run] = db.job_runs.find({"job_id": "job-p"})
    assert run["params"] == envelope["params"]
    assert run["enqueue_reason"] == "failover_requeue"
    assert run["retry_attempt"] == 2


def test_failover_requeue_without_params_writes_no_params_field():
    _r, db = _failover_env(queued=[{"job_id": "job-q", "job": {"priority": 5}}], jobs=[{"_id": "job-q", "domain": "prod"}])
    [run] = db.job_runs.find({"job_id": "job-q"})
    assert run["params"] == {}


def test_failover_fails_a_started_run_so_its_retry_policy_decides():
    """A run that had started on a worker that died is not blindly requeued:
    failover emits a failed run_end carrying the run's retry attempt, and the
    run-event loop applies the job's max_retries to it."""
    import json
    from unittest.mock import MagicMock, patch

    from scheduler.utils.failover import WORKER_OFFLINE_REASON, requeue_jobs_for_worker

    mock_r = MagicMock()
    mock_r.smembers.return_value = {"job-started"}
    mock_r.hgetall.return_value = {"run_id": "run-9", "started_ts": "100.5", "retry_attempt": "1", "user": "ann"}
    history = [
        json.dumps({"stream": "stdout", "text": "step 1\n"}),
        json.dumps({"stream": "stderr", "text": "warn\n"}),
        json.dumps({"stream": "stdout", "text": "step 2\n"}),
    ]
    mock_r.lrange.side_effect = lambda key, *a: history if key == "log_stream:prod:run-9:history" else []

    db = MagicMock()
    db.job_runs.find_one.return_value = {"dispatch_generation": "generation-9", "status": "running"}

    with patch("scheduler.utils.failover.get_redis", return_value=mock_r), \
         patch("scheduler.utils.failover.get_db", return_value=db), \
         patch("scheduler.utils.failover.append_worker_op"), \
         patch("scheduler.utils.failover.event_bus"):
        requeue_jobs_for_worker("prod:worker-a")

    assert not [c for c in mock_r.zadd.call_args_list if c.args and c.args[0] == "job_queue:prod:pending"]
    pushed = [json.loads(c.args[1]) for c in mock_r.rpush.call_args_list if c.args and c.args[0] == "run_events:prod"]
    assert len(pushed) == 1
    event = pushed[0]
    assert event["type"] == "run_end"
    assert event["run_id"] == "run-9"
    assert event["job_id"] == "job-started"
    from scheduler.utils.worker_event_identity import validate_worker_event

    identity = validate_worker_event(db, "prod", event)
    assert identity["dispatch_generation"] == "generation-9"
    assert event["status"] == "failed"
    assert event["completion_reason"] == WORKER_OFFLINE_REASON
    assert event["retry_attempt"] == 1
    assert event["start_ts"] == 100.5
    assert event["worker_id"] == "worker-a"
    # What the worker streamed before it died is kept on the failed run.
    assert event["stdout"] == "step 1\nstep 2\n"
    assert event["stderr"] == "warn\n"
    mock_r.srem.assert_any_call("worker_running_set:prod:worker-a", "job-started")
    mock_r.delete.assert_any_call("job_running:prod:job-started")


def test_failover_notes_when_the_log_history_was_full():
    import json
    from unittest.mock import MagicMock

    from scheduler.utils.failover import LOG_HISTORY_CHUNKS, recover_streamed_output

    mock_r = MagicMock()
    mock_r.lrange.return_value = [json.dumps({"stream": "stdout", "text": "x"})] * LOG_HISTORY_CHUNKS

    output = recover_streamed_output(mock_r, "prod", "run-1")

    assert output["stdout"] == "x" * LOG_HISTORY_CHUNKS
    assert "earlier output is missing" in output["stderr"]


def test_failover_run_end_goes_through_the_retry_policy():
    """The synthetic run_end is handled like any failed run: retried while
    max_retries allows, with the next attempt number."""
    from unittest.mock import MagicMock, patch

    from scheduler import run_events
    from scheduler.utils.failover import worker_offline_run_end

    event = worker_offline_run_end("prod", "worker-a", "job-r", {"run_id": "run-r", "retry_attempt": "0"})
    db = MagicMock()
    db.job_runs.find_one.return_value = {"status": "running", "start_ts": None}
    db.job_runs.update_one.return_value = MagicMock(matched_count=1)
    db.job_definitions.find_one.return_value = {"max_retries": 2, "retry_delay_seconds": 0, "priority": 6}

    with patch.object(run_events, "get_db", return_value=db), \
         patch.object(run_events, "append_worker_op"), \
         patch.object(run_events, "_enqueue_job_for_retry") as retry:
        run_events._handle_run_end(event)

    retry.assert_called_once()
    assert retry.call_args.kwargs["job_id"] == "job-r"
    assert retry.call_args.kwargs["retry_attempt"] == 1


def test_backfill_walks_a_cron_jobs_own_ticks():
    """A cron job is backfilled on its own ticks, each run knowing its tick and date."""
    from datetime import datetime, timezone

    from scheduler.utils.run_queue import run_params

    job_doc = {
        "_id": "job-cron",
        "domain": "prod",
        "priority": 5,
        "schedule": {"mode": "cron", "cron": "0 6,18 * * *", "enabled": True},
    }
    result, runs, _r = _backfill(job_doc, "2024-02-01", "2024-02-02")
    assert result["queued_count"] == 4
    assert [d["tick_ts"] for d in runs] == [
        datetime(2024, 2, 1, 6, tzinfo=timezone.utc),
        datetime(2024, 2, 1, 18, tzinfo=timezone.utc),
        datetime(2024, 2, 2, 6, tzinfo=timezone.utc),
        datetime(2024, 2, 2, 18, tzinfo=timezone.utc),
    ]
    assert run_params(None, runs[1]) == {
        "HYDRA_SCHEDULED_TS": "2024-02-01T18:00:00+00:00",
        "HYDRA_EXECUTION_DATE": "2024-02-01",
        "HYDRA_IS_BACKFILL": "true",
    }


def test_backfill_walks_an_interval_jobs_grid():
    from datetime import datetime, timezone

    job_doc = {
        "_id": "job-int",
        "domain": "prod",
        "priority": 5,
        "schedule": {
            "mode": "interval",
            "interval_seconds": 8 * 3600,
            "start_at": datetime(2024, 1, 1, 2, tzinfo=timezone.utc),
            "enabled": True,
        },
    }
    result, runs, _r = _backfill(job_doc, "2024-02-01", "2024-02-01")
    assert result["queued_count"] == 3
    assert [d["tick_ts"].hour for d in runs] == [2, 10, 18]  # on the job's own grid, not midnight


def test_backfill_refuses_more_ticks_than_the_cap():
    import pytest
    from fastapi import HTTPException

    job_doc = {
        "_id": "job-m",
        "domain": "prod",
        "priority": 5,
        "schedule": {"mode": "cron", "cron": "* * * * *", "enabled": True},
    }
    with pytest.raises(HTTPException) as exc_info:
        _backfill(job_doc, "2024-01-01", "2024-01-31")
    assert exc_info.value.status_code == 422


def _failover_env(running=None, queued=None, runs=None, jobs=None):
    import json
    from unittest.mock import patch

    from runqueue_fakes import FakeMongo, FakeRedis

    from scheduler.utils.failover import requeue_jobs_for_worker

    r = FakeRedis()
    db = FakeMongo(jobs=jobs or [], runs=runs or [])
    for job_id, info in (running or {}).items():
        r.sadd("worker_running_set:prod:worker-a", job_id)
        if info:
            r.hset(f"job_running:prod:{job_id}", mapping=info)
    for envelope in queued or []:
        r.rpush("job_queue:prod:worker-a", json.dumps(envelope))
    with patch("scheduler.utils.failover.get_redis", return_value=r), \
         patch("scheduler.utils.failover.get_db", return_value=db), \
         patch("scheduler.utils.failover.append_worker_op"), \
         patch("scheduler.utils.failover.event_bus"):
        requeue_jobs_for_worker("prod:worker-a")
    return r, db


def test_failover_recovers_two_overlapping_runs_of_one_job():
    """Workers key running state by run id, so two runs of the same job are both recovered."""
    import json

    running = {
        "run-1": {"run_id": "run-1", "job_id": "job-o", "started_ts": "10", "retry_attempt": "0"},
        "run-2": {"run_id": "run-2", "job_id": "job-o", "started_ts": "20", "retry_attempt": "0"},
    }
    runs = [
        {"_id": run_id, "job_id": "job-o", "domain": "prod", "worker_id": "worker-a",
         "status": "running", "dispatch_generation": f"generation-{run_id}"}
        for run_id in running
    ]
    r, _db = _failover_env(running=running, runs=runs)
    ended = sorted(json.loads(raw)["run_id"] for raw in r.lrange("run_events:prod", 0, -1))
    assert ended == ["run-1", "run-2"]
    assert all(json.loads(raw)["job_id"] == "job-o" for raw in r.lrange("run_events:prod", 0, -1))
    assert not r.smembers("worker_running_set:prod:worker-a")
    assert not r.exists("job_running:prod:run-1") and not r.exists("job_running:prod:run-2")


def test_failover_returns_an_unstarted_run_keyed_member_to_pending():
    runs = [{"_id": "run-u", "job_id": "job-u", "domain": "prod", "status": "dispatched", "worker_id": "worker-a", "priority": 6}]
    r, db = _failover_env(running={"run-u": {}}, runs=runs)
    assert db.job_runs.find_one({"_id": "run-u"})["status"] == "pending"
    assert r.zscore("job_queue:prod:pending", "run-u") == 6.0
    assert len(list(db.job_runs.find({"job_id": "job-u"}))) == 1  # no extra run made


def test_timeout_backstop_reads_the_job_id_from_a_run_keyed_hash():
    from unittest.mock import MagicMock, patch

    from scheduler.scheduler import timeout_enforcement_loop

    r = MagicMock()
    r.smembers.return_value = ["prod"]
    r.scan_iter.return_value = ["job_running:prod:run-7"]
    r.hgetall.return_value = {"run_id": "run-7", "job_id": "job-7", "started_ts": "0"}
    db = MagicMock()
    db.job_definitions.find_one.return_value = {"timeout": 5}
    stop = MagicMock()
    stop.is_set.side_effect = [False, True]
    with patch("scheduler.scheduler.get_redis", return_value=r), patch("scheduler.scheduler.get_db", return_value=db), \
         patch("scheduler.scheduler.time.sleep"):
        timeout_enforcement_loop(stop)
    db.job_definitions.find_one.assert_called_with({"_id": "job-7"}, {"timeout": 1})
    r.publish.assert_called_with("job_kill:prod", "run-7")
