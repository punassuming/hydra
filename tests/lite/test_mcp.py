"""Lite's optional stdio protocol and the narrow REST views it uses."""

import asyncio
import json
import sys
from urllib.parse import urlsplit

import pytest
from conftest import py_job, wait_for

from hydra_lite import config as config_module
from hydra_lite.mcp_server import LiteReader, LiteReadError

RUN_FIELDS = {"run_id", "job_id", "status", "queued_at", "start_ts", "end_ts", "returncode"}


def manual_job(name, code):
    return py_job(name, code, schedule={"mode": "cron", "cron": "0 0 1 1 *", "enabled": False})


def test_summary_routes_exclude_private_run_data_and_keep_existing_api(client, monkeypatch, daemon):
    job = client.post("/jobs/", json=manual_job("mcp-safe", "print('secret-log-content')"))
    assert job.status_code == 200, job.text
    job_id = job.json()["_id"]
    run = client.post(f"/jobs/{job_id}/run", json={"params": {"SECRET": "secret-param-value"}})
    assert run.status_code == 200, run.text
    run_id = run.json()["run_id"]
    wait_for(lambda: client.get(f"/runs/{run_id}").json()["status"] == "success")
    full = client.get(f"/runs/{run_id}").json()
    assert "secret-log-content" in full["stdout"]
    assert full["params"] == {"SECRET": "secret-param-value"}

    # The metadata endpoints must not open the job's log files at all.
    def unexpected_read(*args, **kwargs):
        pytest.fail("Lite's summary views opened a log file")

    monkeypatch.setattr(daemon.logs, "read", unexpected_read)
    summary = client.get(f"/runs/{run_id}/summary")
    assert summary.status_code == 200, summary.text
    assert set(summary.json()) == RUN_FIELDS
    assert summary.json()["status"] == "success"
    recent = client.get("/overview/recent-runs?limit=1")
    assert recent.status_code == 200, recent.text
    assert recent.json() == {"runs": [summary.json()]}
    assert client.get("/overview/recent-runs?limit=51").status_code == 422
    assert client.get("/overview/recent-runs?limit=0").status_code == 422
    for path in (f"/runs/{run_id}/summary", "/overview/recent-runs"):
        rejected = client.get(path, headers={"x-api-key": "invalid"})
        assert rejected.status_code == 401


def test_mcp_reader_rejects_non_loopback_and_out_of_shape_inputs(tmp_path):
    with pytest.raises(LiteReadError, match="loopback"):
        LiteReader(config_module.Config(host="0.0.0.0", data_dir=tmp_path))
    reader = LiteReader(config_module.Config(data_dir=tmp_path))
    with pytest.raises(LiteReadError, match="invalid_input"):
        reader.get_run_status("not-a-run-id")
    with pytest.raises(LiteReadError, match="invalid_input"):
        reader.list_recent_runs(51)
    with pytest.raises(LiteReadError, match="invalid_input"):
        reader.list_recent_runs(True)
    assert not (tmp_path / "token").exists()


def test_mcp_stdio_discovers_and_calls_only_read_tools(live_server, daemon):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from cli._client import HydraClient

    url, token = live_server
    api = HydraClient(url, token=token)
    job = api.request("POST", "/jobs/", body=manual_job("mcp-stdio", "print('hidden-log')"))
    run_id = api.request("POST", f"/jobs/{job['_id']}/run", body={"params": {"HIDDEN": "hidden-param"}})["run_id"]
    wait_for(lambda: api.request("GET", f"/runs/{run_id}")["status"] == "success")
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "hydra_lite.mcp_server", "--port", str(urlsplit(url).port), "--data-dir", str(daemon.config.data_dir)],
        env={"HYDRA_HOST": "127.0.0.1", "HYDRA_TOKEN_FILE": str(daemon.config.token_file)},
    )

    async def check():
        async with stdio_client(server) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = {item.name: item for item in (await session.list_tools()).tools}
                assert set(tools) == {"health", "get_run_status", "list_recent_runs", "queue_summary"}
                assert all(tool.annotations and tool.annotations.readOnlyHint for tool in tools.values())

                async def call(name, args=None):
                    result = await session.call_tool(name, args)
                    assert not result.isError, result
                    assert result.structuredContent is not None
                    encoded = json.dumps(result.structuredContent)
                    assert token not in encoded and "hidden-log" not in encoded and "hidden-param" not in encoded
                    return result.structuredContent

                assert (await call("health"))["edition"] == "lite"
                summary = await call("get_run_status", {"run_id": run_id})
                assert set(summary) == RUN_FIELDS
                assert (summary["run_id"], summary["status"]) == (run_id, "success")
                assert (await call("list_recent_runs", {"limit": 1}))["runs"] == [summary]
                assert (await call("queue_summary"))["running"] == 0
                missing = await session.call_tool("get_run_status", {"run_id": "0" * 32})
                assert missing.isError and "not_found:" in missing.content[0].text
                invalid = await session.call_tool("list_recent_runs", {"limit": 51})
                assert invalid.isError

    asyncio.run(asyncio.wait_for(check(), timeout=25))


def test_mcp_reader_checks_edition_before_sending_credentials(tmp_path, monkeypatch):
    from email.message import Message

    config = config_module.Config(data_dir=tmp_path)
    config.token_file.write_text("example-local-token", encoding="utf-8")
    requests = []

    class WrongEdition:
        status = 200
        length = None
        headers = Message()
        headers["Content-Type"] = "application/json"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, count):
            return b'{"edition":"distributed","status":"ok","workers":1,"pending_jobs":0}'

    class LocalConnection:
        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1" and timeout > 0

        def request(self, method, path, headers):
            requests.append((method, path, headers))

        def getresponse(self):
            return WrongEdition()

        def close(self):
            pass

    monkeypatch.setattr("hydra_lite.mcp_server.http.client.HTTPConnection", LocalConnection)
    with pytest.raises(LiteReadError, match="invalid_response"):
        LiteReader(config).queue_summary()
    assert requests == [("GET", "/health", {"Accept": "application/json"})]


def test_job_review_and_conditional_writes(client):
    job = client.post("/jobs/", json=manual_job("cas-mcp", "print('history marker')")).json()
    route = f"/jobs/{job['_id']}"
    review = client.get(f"{route}/review").json()
    assert review["revision"] == 1 and review["active_work"] == 0 and review["dependent_jobs"] == 0
    assert "executor" not in review and "source" not in review
    change = {"schedule": {"mode": "interval", "interval_seconds": 600, "enabled": False}}
    assert client.put(route, json=change, headers={"If-Match": '"1"'}).status_code == 200
    assert client.put(route, json=change, headers={"If-Match": '"1"'}).status_code == 412
    assert client.delete(route, headers={"If-Match": '"1"'}).status_code == 412
    run_id = client.post(f"{route}/run").json()["run_id"]
    wait_for(lambda: client.get(f"/runs/{run_id}").json()["status"] == "success")
    wait_for(lambda: client.get(f"{route}/review").json()["active_work"] == 0)
    assert client.get(f"{route}/review").json()["run_history"] == 1
    assert client.delete(route, headers={"If-Match": '"2"'}).status_code == 200
    assert client.get(f"/runs/{run_id}").json()["status"] == "success"
    assert "history marker" in client.get(f"/runs/{run_id}/logs").json()["stdout"]


def test_guarded_delete_checks_current_active_work_in_write_transaction(proto_client):
    client, _ = proto_client
    job = client.post("/jobs/", json=manual_job("busy-mcp", "print('do not launch')")).json()
    route = f"/jobs/{job['_id']}"
    assert client.get(f"{route}/review").json()["active_work"] == 0
    assert client.post(f"{route}/run").status_code == 200
    assert client.delete(route, headers={"If-Match": '"1"'}).status_code == 409
    assert client.get(route).status_code == 200


def test_proposal_lifecycle_binds_template_revision_and_requires_local_approval(live_server, daemon, monkeypatch):
    import io

    from hydra_lite.mcp_management import JobManagement, ProposalError, ScheduleChange, approve

    url, _ = live_server
    config = daemon.config
    config.port = urlsplit(url).port
    manager = JobManagement(LiteReader(config), config)
    manager.templates.path.write_text(json.dumps({"hello": manual_job("template", "print('private')")}), encoding="utf-8")

    proposal = manager.prepare_create("hello", "new-name")
    assert proposal.plan.schedule.enabled is False
    assert "print" not in proposal.model_dump_json()

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    with pytest.raises(ProposalError, match="interactive"):
        approve(manager, proposal.proposal_id, io.StringIO(f"APPLY {proposal.proposal_id}\n"), Terminal())

    assert approve(manager, proposal.proposal_id, Terminal("not approved\n"), Terminal()) == 1
    result = manager.apply(manager.proposals.load(proposal.proposal_id))
    with pytest.raises(ProposalError, match="already used"):
        manager.apply(proposal)
    assert manager._job_review(result.job_id).schedule.enabled is False
    assert manager._job_review(result.job_id).run_history == 0

    reschedule = manager.prepare_reschedule(result.job_id, ScheduleChange(mode="interval", interval_seconds=3600, enabled=False))
    assert approve(
        manager, reschedule.proposal_id, Terminal(f"APPLY {reschedule.proposal_id}\n"), Terminal()
    ) == 0
    assert manager._job_review(result.job_id).schedule.interval_seconds == 3600

    remove = manager.prepare_remove(result.job_id)
    assert approve(manager, remove.proposal_id, Terminal(f"APPLY {remove.proposal_id}\n"), Terminal()) == 0
    with pytest.raises(LiteReadError, match="not_found"):
        manager._job_review(result.job_id)

    stale = manager.prepare_create("hello", "second-name")
    manager.templates.path.write_text(json.dumps({"hello": manual_job("template", "print('changed')")}), encoding="utf-8")
    with pytest.raises(ProposalError, match="template changed"):
        manager.apply(stale)

    monkeypatch.setattr("hydra_lite.mcp_management.time.time", lambda: stale.expires_at)
    with pytest.raises(ProposalError, match="expired"):
        manager.proposals.load(stale.proposal_id)
