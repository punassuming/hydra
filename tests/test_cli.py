import io
import json
import urllib.error
from pathlib import Path

import pytest

from cli.__main__ import main
from cli._client import APIError, HydraClient


class FakeClient:
    def __init__(self, responses=None, events=None):
        self.responses = responses or {}
        self.events = events or []
        self.calls = []

    def request(self, method, path, *, body=None, query=None):
        self.calls.append((method, path, body, query))
        response = self.responses.get((method, path))
        if callable(response):
            response = response(query)
        if isinstance(response, Exception):
            raise response
        if response is None and (method, path) not in self.responses:
            raise AssertionError(f"unexpected request: {method} {path}")
        return response

    def stream_sse(self, path):
        self.calls.append(("STREAM", path, None, None))
        yield from self.events

    def submit(self, document):
        return self.request("POST", "/jobs/", body=document)

    def validate(self, document):
        return self.request("POST", "/jobs/validate", body=document)

    def rotate_token(self):
        return self.request("POST", "/domain/token/rotate", body={})

    def run(self, job_id, params=None):
        return self.request("POST", f"/jobs/{job_id}/run", body={"params": params or {}})

    def run_details(self, run_id):
        return self.request("GET", f"/runs/{run_id}")

    def job_runs(self, job_id):
        return self.request("GET", f"/jobs/{job_id}/runs")

    def cancel(self, run_id):
        return self.request("POST", f"/runs/{run_id}/kill", body={})

    def workers(self):
        return self.request("GET", "/workers/")

    def health(self):
        return self.request("GET", "/health")

    def overview(self, view):
        return self.request("GET", f"/overview/{view}")

    def set_worker_state(self, worker_id, state):
        return self.request("POST", f"/workers/{worker_id}/state", body={"state": state})


def invoke(client, *args):
    return main(list(args), client_factory=lambda *unused, **also_unused: client)


def test_get_jobs_renders_a_table(capsys):
    client = FakeClient({("GET", "/jobs/"): [{"_id": "job-1", "name": "nightly", "enabled": True, "domain": "prod"}]})

    assert invoke(client, "get", "jobs") == 0

    output = capsys.readouterr().out
    assert "NAME" in output
    assert "nightly" in output
    assert "job-1" in output
    assert client.calls == [("GET", "/jobs/", None, {"limit": 100, "search": None})]


def test_get_resources_can_emit_json(capsys):
    workers = [{"worker_id": "worker-1", "domain": "prod"}]
    client = FakeClient({("GET", "/workers/"): workers})

    assert invoke(client, "get", "workers", "-o", "json") == 0

    assert json.loads(capsys.readouterr().out) == workers


def test_params_are_always_sent_as_strings_and_validated():
    from cli.__main__ import _params

    # Values stay opaque strings (no JSON coercion): the API only accepts strings.
    assert _params(["A=1", "B=true", 'C={"x": 1}', "D=a=b", "E="]) == {
        "A": "1", "B": "true", "C": '{"x": 1}', "D": "a=b", "E": "",
    }
    for bad in ("1BAD=x", "has-dash=x", "has space=x", "PATH;rm=x", "=x"):
        with pytest.raises(ValueError):
            _params([bad])
    with pytest.raises(ValueError):
        _params(["NOEQUALS"])
    with pytest.raises(ValueError):
        _params(["A" * 129 + "=x"])


def test_cli_and_api_param_key_rules_match():
    from cli.__main__ import PARAM_KEY_MAX_LENGTH as cli_max
    from cli.__main__ import PARAM_KEY_PATTERN as cli_pat
    from scheduler.api.jobs import PARAM_KEY_MAX_LENGTH as api_max
    from scheduler.api.jobs import PARAM_KEY_PATTERN as api_pat

    assert cli_pat.pattern == api_pat.pattern
    assert cli_max == api_max


def test_run_resolves_exact_job_name_and_parses_params(capsys):
    client = FakeClient(
        {
            ("GET", "/jobs/nightly"): APIError("not found", 404),
            ("GET", "/jobs/"): [{"_id": "job-1", "name": "nightly"}],
            ("POST", "/jobs/job-1/run"): {"job_id": "job-1", "queued": True},
        }
    )

    assert invoke(client, "run", "nightly", "--param", "date=2026-07-22", "--param", "retries=2", "-o", "json") == 0

    assert client.calls[-1] == (
        "POST",
        "/jobs/job-1/run",
        {"params": {"date": "2026-07-22", "retries": "2"}},
        None,
    )
    assert json.loads(capsys.readouterr().out)["queued"] is True


def test_apply_reads_yaml(capsys):
    definition = Path(__file__).parent / "fixtures" / "cli_job.yaml"
    client = FakeClient({("POST", "/jobs/"): {"_id": "job-2", "name": "report"}})

    assert invoke(client, "apply", "-f", str(definition), "-o", "json") == 0

    assert client.calls[0][2]["executor"]["script"] == "echo ok"
    assert json.loads(capsys.readouterr().out)["_id"] == "job-2"


def test_validate_reads_yaml(capsys):
    definition = Path(__file__).parent / "fixtures" / "cli_job.yaml"
    client = FakeClient({("POST", "/jobs/validate"): {"valid": True}})

    assert invoke(client, "validate", "-f", str(definition), "-o", "json") == 0

    assert client.calls == [("POST", "/jobs/validate", client.calls[0][2], None)]
    assert json.loads(capsys.readouterr().out) == {"valid": True}


def test_token_rotate_uses_shared_client_method(capsys):
    client = FakeClient({("POST", "/domain/token/rotate"): {"rotated": True}})

    assert invoke(client, "token", "rotate", "-o", "json") == 0

    assert client.calls == [("POST", "/domain/token/rotate", {}, None)]
    assert json.loads(capsys.readouterr().out) == {"rotated": True}


def test_retry_queues_the_job_from_an_existing_run(capsys):
    client = FakeClient(
        {
            ("GET", "/runs/run-1"): {"_id": "run-1", "job_id": "job-1"},
            ("POST", "/jobs/job-1/run"): {"job_id": "job-1", "queued": True},
        }
    )

    assert invoke(client, "retry", "run-1", "-o", "json") == 0

    assert client.calls[-1] == ("POST", "/jobs/job-1/run", {"params": {}}, None)
    assert json.loads(capsys.readouterr().out)["queued"] is True


def test_doctor_aggregates_read_only_health(capsys):
    client = FakeClient(
        {
            ("GET", "/health"): {"status": "ok"},
            ("GET", "/health/orchestration"): {"status": "ok"},
            ("GET", "/overview/queue"): {"pending": 0},
            ("GET", "/overview/pressure"): {"pressure": "low"},
            ("GET", "/workers/"): [],
        }
    )

    assert invoke(client, "doctor", "-o", "json") == 0

    assert json.loads(capsys.readouterr().out)["health"] == {"status": "ok"}


def test_audit_export_is_domain_scoped(capsys):
    client = FakeClient({("GET", "/history/"): [{"_id": "run-1"}]})

    assert invoke(client, "audit", "export", "--domain", "research", "-o", "json") == 0

    assert client.calls == [("GET", "/history/", None, {"domain": "research", "paged": "true", "limit": 200})]


def test_audit_export_falls_back_to_the_global_domain_flag(capsys):
    # A real bug: "audit export"'s own --domain shares an argparse dest with
    # the top-level --domain unless given a distinct one, so parsing
    # "export" (which the user didn't pass --domain to) would silently
    # overwrite an already-parsed top-level value with None.
    client = FakeClient({("GET", "/history/"): [{"_id": "run-1"}]})

    assert invoke(client, "--domain", "research", "audit", "export", "-o", "json") == 0

    assert client.calls == [("GET", "/history/", None, {"domain": "research", "paged": "true", "limit": 200})]


def test_audit_export_domain_overrides_the_global_domain_flag(capsys):
    client = FakeClient({("GET", "/history/"): [{"_id": "run-1"}]})

    assert invoke(client, "--domain", "prod", "audit", "export", "--domain", "research", "-o", "json") == 0

    assert client.calls == [("GET", "/history/", None, {"domain": "research", "paged": "true", "limit": 200})]


def test_logs_falls_back_to_run_details_on_an_older_scheduler(capsys):
    client = FakeClient(
        {
            ("GET", "/runs/run-1/logs"): APIError("not found", 404),
            ("GET", "/runs/run-1"): {"stdout": "done\n", "stderr": "warning\n"},
        }
    )

    assert invoke(client, "logs", "run-1") == 0

    captured = capsys.readouterr()
    assert captured.out == "done\n"
    assert captured.err == "warning\n"


def test_logs_pages_through_the_full_output(capsys):
    out = "a" * 5 + "b" * 5
    page_size = 4

    def logs_page(query):
        o, e = query["out_offset"], query["err_offset"]
        return {
            "stdout": out[o : o + page_size],
            "stderr": "warn" if e == 0 else "",
            "out_offset": min(len(out), o + page_size),
            "err_offset": 4,
            "done": True,
        }

    client = FakeClient({("GET", "/runs/run-1/logs"): logs_page})

    assert invoke(client, "logs", "run-1") == 0

    captured = capsys.readouterr()
    assert captured.out == out + "\n"
    assert captured.err == "warn\n"
    offsets = [query["out_offset"] for _m, path, _b, query in client.calls if path == "/runs/run-1/logs"]
    assert offsets == [0, 4, 8, 10]


def test_follow_logs_prints_stream_chunks(capsys):
    events = [("log_chunk", {"stream": "stdout", "text": "one\n"}), ("log_chunk", {"stream": "stderr", "text": "two\n"})]
    client = FakeClient(events=events)

    assert invoke(client, "logs", "run-1", "--follow") == 0

    assert capsys.readouterr().out == "one\ntwo\n"
    assert client.calls == [("STREAM", "/runs/run-1/stream", None, None)]


def test_backfill_uses_api_date_field_names(capsys):
    client = FakeClient(
        {
            ("GET", "/jobs/job-1"): {"_id": "job-1"},
            ("POST", "/jobs/job-1/backfill"): {"queued_count": 2},
        }
    )

    assert invoke(client, "backfill", "job-1", "--from", "2026-07-20", "--to", "2026-07-21") == 0

    assert client.calls[-1][2] == {"start_date": "2026-07-20", "end_date": "2026-07-21"}
    assert "queued_count: 2" in capsys.readouterr().out


def test_api_errors_have_a_nonzero_exit(capsys):
    client = FakeClient({("GET", "/history/"): APIError("API returned 503: unavailable", 503)})

    assert invoke(client, "get", "runs") == 1

    assert "503" in capsys.readouterr().err


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        return None

    def read(self):
        return json.dumps(self.payload).encode()


def test_http_client_sends_auth_headers_and_query(monkeypatch):
    seen = {}

    def urlopen(request, timeout):
        seen["request"] = request
        seen["timeout"] = timeout
        return FakeResponse({"ok": True})

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    client = HydraClient("https://hydra.example/", token="secret", domain="billing", timeout=12)

    assert client.request("GET", "/jobs/", query={"search": "daily report"}) == {"ok": True}

    assert seen["request"].full_url == "https://hydra.example/jobs/?search=daily+report"
    assert seen["request"].get_header("X-api-key") == "secret"
    assert seen["request"].get_header("X-domain") == "billing"
    assert seen["timeout"] == 12


def test_http_client_decodes_api_error(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            403,
            "Forbidden",
            {},
            io.BytesIO(b'{"detail":"wrong domain"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", urlopen)

    with pytest.raises(APIError, match="wrong domain") as raised:
        HydraClient("https://hydra.example").request("GET", "/jobs/")

    assert raised.value.status == 403
    assert raised.value.body == {"detail": "wrong domain"}
    assert raised.value.method == "GET"
    assert raised.value.path == "/jobs/"


# ----------------------------------------------------------------------------------------------- pipelines

PIPELINE_YAML = """\
pipeline: nightly
schedule: {mode: cron, cron: "0 2 * * *"}
tasks:
  - {name: extract, job: extract}
  - {name: load, job: load, depends_on: [extract]}
"""


def test_apply_and_validate_send_a_pipeline_file_to_the_pipeline_api(tmp_path, capsys):
    path = tmp_path / "nightly.yaml"
    path.write_text(PIPELINE_YAML, encoding="utf-8")
    client = FakeClient(
        {
            ("POST", "/pipelines/apply"): {"id": "p1", "name": "nightly", "created": True},
            ("POST", "/pipelines/validate"): {"valid": False, "errors": ["task 'load': no job named 'load'"]},
        }
    )
    assert invoke(client, "apply", "-f", str(path), "-o", "json") == 0
    method, url, body, _ = client.calls[0]
    assert (method, url) == ("POST", "/pipelines/apply") and body["tasks"][1]["depends_on"] == ["extract"]
    assert invoke(client, "validate", "-f", str(path)) == 1  # invalid: non-zero exit for scripts
    assert "no job named" in capsys.readouterr().out


def test_a_kind_pipeline_file_is_a_pipeline_too():
    from cli.__main__ import _is_pipeline

    assert _is_pipeline({"kind": "Pipeline", "name": "x", "tasks": []})
    assert not _is_pipeline({"name": "job", "executor": {"type": "shell"}})


def test_get_pipelines_and_their_runs(capsys):
    client = FakeClient(
        {
            ("GET", "/pipelines/"): [{"id": "p1", "name": "nightly", "tasks": [{}, {}], "latest_run": {"status": "failed"}}],
            ("GET", "/pipelines/nightly/runs"): [
                {"id": "r1", "pipeline_name": "nightly", "status": "failed", "task_counts": {"success": 1, "failed": 1}}
            ],
        }
    )
    assert invoke(client, "get", "pipelines") == 0
    out = capsys.readouterr().out
    assert "nightly" in out and "failed" in out
    assert invoke(client, "get", "pipelineruns", "nightly") == 0
    assert "failed=1 success=1" in capsys.readouterr().out


def test_pipeline_run_waits_and_returns_the_run_failed_code(monkeypatch):
    monkeypatch.setattr("cli.__main__.time.sleep", lambda s: None)
    states = iter(["running", "failed"])
    client = FakeClient(
        {
            ("POST", "/pipelines/nightly/run"): {"pipeline_run_id": "r1", "status": "running"},
            ("GET", "/pipeline-runs/r1"): lambda q: {"id": "r1", "status": next(states)},
        }
    )
    assert invoke(client, "pipeline", "run", "nightly", "--param", "DAY=1", "--wait") == 5
    assert client.calls[0][2] == {"params": {"DAY": "1"}}


def test_pipeline_rerun_cancel_backfill_and_delete():
    client = FakeClient(
        {
            ("POST", "/pipeline-runs/r1/rerun"): {"tasks": ["load"]},
            ("POST", "/pipeline-runs/r1/cancel"): {"cancelled": True},
            ("POST", "/pipelines/nightly/backfill"): {"queued_count": 3},
            ("DELETE", "/pipelines/nightly"): {"deleted": True},
        }
    )
    assert invoke(client, "pipeline", "rerun", "r1", "--from", "load") == 0
    assert client.calls[-1][2] == {"from_task": "load"}
    assert invoke(client, "pipeline", "cancel", "r1") == 0
    assert invoke(client, "pipeline", "backfill", "nightly", "--from", "2026-12-01", "--to", "2026-12-03") == 0
    assert client.calls[-1][2] == {"start_date": "2026-12-01", "end_date": "2026-12-03", "params": {}}
    assert invoke(client, "delete", "pipeline", "nightly") == 0


def test_run_wait_polls_the_exact_id_even_with_a_concurrent_run(capsys):
    client = FakeClient({
        ("GET", "/jobs/nightly"): {"_id": "job-1", "name": "nightly"},
        ("GET", "/jobs/job-1/runs"): [{"_id": "concurrent-run", "status": "success"}],
        ("POST", "/jobs/job-1/run"): {"run_id": "requested-run", "queued": True},
        ("GET", "/runs/requested-run"): {"_id": "requested-run", "status": "failed"},
    })
    assert invoke(client, "run", "nightly", "--wait", "-o", "json") == 5
    assert json.loads(capsys.readouterr().out)["run"]["_id"] == "requested-run"
    assert client.calls[-1][:2] == ("GET", "/runs/requested-run")


def test_legacy_run_wait_refuses_to_guess_when_multiple_runs_appear(capsys):
    snapshots = iter([[], [{"_id": "a"}, {"_id": "b"}]])
    client = FakeClient({
        ("GET", "/jobs/nightly"): {"_id": "job-1", "name": "nightly"},
        ("GET", "/jobs/job-1/runs"): lambda _query: next(snapshots),
        ("POST", "/jobs/job-1/run"): {"queued": True},
    })
    assert invoke(client, "run", "nightly", "--wait") == 1
    assert "multiple runs appeared" in capsys.readouterr().err
