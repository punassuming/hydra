"""Lite REST and both worker routing paths share the execution-mode wire contract."""

import pytest
from conftest import wait_for

from hydra_common.execution_mode import SANDBOX_CAPABILITY, SANDBOX_ONLY_CAPABILITY
from worker import executor
from worker.utils import sandbox


def _sandboxed():
    return {"name": "isolated", "execution_mode": "sandboxed", "executor": {"type": "shell", "script": "echo marker"}}


@pytest.mark.parametrize(
    "changes",
    [
        {"source": {"url": "/canary", "protocol": "copy"}},
        {"executor": {"type": "shell", "script": "echo marker", "env": {"A": "secret"}}},
        {"executor": {"type": "python", "code": "print('marker')", "environment": {"type": "uv"}}},
        {"executor": {"type": "external", "command": "echo marker"}},
        {"completion": {"exit_codes": [0, 125]}},
        {"completion": {"require_file_exists": ["/canary"]}},
        {"on_failure_webhooks": ["https://example.invalid/"]},
        {"depends_on": ["other"]},
        {"triggers_on_artifacts": ["signal"]},
    ],
)
def test_rejects_host_capabilities_and_automation_edges(proto_client, changes):
    client, _ = proto_client
    response = client.post("/jobs/", json={**_sandboxed(), **changes})
    assert response.status_code == 422
    assert client.get("/jobs/").json() == []


def test_subprocess_claims_only_match_mode_and_review_keeps_mode(proto_client):
    client, daemon = proto_client
    isolated = client.post("/jobs/", json=_sandboxed()).json()
    job_id = isolated["_id"]
    assert not daemon.store.list_runs(job_id=job_id), "creating a manual sandboxed job must not start it"
    assert client.get(f"/jobs/{job_id}/review").json()["execution_mode"] == "sandboxed"
    assert client.put(f"/jobs/{job_id}", json={"execution_mode": "trusted"}).status_code == 422
    assert client.post(f"/jobs/{job_id}/run", json={"params": {"SECRET": "dummy"}}).status_code == 422
    assert client.post("/pipelines/", json={"name": "fused", "tasks": [{"name": "isolated", "job": job_id}]}).status_code == 422
    trusted_dep = {"name": "dependency", "executor": {"type": "shell", "script": "echo marker"}, "depends_on": [job_id]}
    assert client.post("/jobs/", json=trusted_dep).status_code == 422

    dispatched = client.post(f"/jobs/{job_id}/run").json()
    assert "run_id" in dispatched
    client.post("/internal/register", json={"worker_id": "trusted-worker", "meta": {"capabilities": ["shell"]}})
    only = ["shell", SANDBOX_CAPABILITY, SANDBOX_ONLY_CAPABILITY]
    client.post("/internal/register", json={"worker_id": "isolated-worker", "meta": {"capabilities": only}})
    trusted_claims = client.post("/internal/claim", json={"worker_id": "trusted-worker", "wait": 0}).json()
    assert trusted_claims == {"runs": []}
    claimed = client.post("/internal/claim", json={"worker_id": "isolated-worker", "wait": 0}).json()["runs"]
    assert len(claimed) == 1 and claimed[0]["run_id"] == dispatched["run_id"]
    assert claimed[0]["job"]["execution_mode"] == "sandboxed"
    trusted = {"name": "trusted", "executor": {"type": "shell", "script": "echo marker"}}
    assert client.post("/jobs/", json=trusted).status_code == 200
    assert client.post("/internal/claim", json={"worker_id": "isolated-worker", "wait": 0}).json() == {"runs": []}


def test_inline_runner_treats_sandbox_output_as_inert(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from hydra_lite import config
    from hydra_lite.daemon.app import create_app
    from hydra_lite.daemon.runtime import Daemon

    monkeypatch.setattr(sandbox, "sandbox_capability", lambda: SANDBOX_CAPABILITY)
    captured = []

    def adapter(job, log_out, *_args):
        captured.append(job)
        log_out('__HYDRA_ARTIFACT__: {"name":"inert","metadata":{}}')
        return 0, "", ""

    monkeypatch.setattr(executor, "execute_sandboxed_job", adapter)
    cfg = config.load(overrides={"data_dir": tmp_path, "worker_mode": "inproc"}, env={}, config_path=tmp_path / "none.toml")
    daemon = Daemon(cfg)
    with TestClient(create_app(daemon), headers={"x-api-key": daemon.token}) as client:
        job_id = client.post("/jobs/", json=_sandboxed()).json()["_id"]
        run_id = client.post(f"/jobs/{job_id}/run").json()["run_id"]
        wait_for(lambda: client.get(f"/runs/{run_id}").json()["status"] == "success")
        assert len(captured) == 1
        assert "__HYDRA_ARTIFACT__" in client.get(f"/runs/{run_id}/logs").json()["stdout"]
        assert not client.get("/artifacts/").json()
