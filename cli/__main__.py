"""kubectl-style command-line interface for Hydra Jobs."""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

import yaml

from cli import __version__
from cli._client import APIError, HydraClient
from cli._output import write_document, write_error, write_table

TABLES = {
    "jobs": [("NAME", "name"), ("ID", "_display_id"), ("SCHEDULE", "_schedule"), ("ENABLED", "enabled"), ("DOMAIN", "domain")],
    "runs": [("RUN", "_display_id"), ("JOB", "job_id"), ("STATUS", "status"), ("WORKER", "worker_id"), ("STARTED", "start_ts")],
    "pipelines": [
        ("NAME", "name"),
        ("ID", "_display_id"),
        ("TASKS", "_task_count"),
        ("SCHEDULE", "_schedule"),
        ("LAST RUN", "_last"),
    ],
    "pipelineruns": [
        ("RUN", "_display_id"),
        ("PIPELINE", "pipeline_name"),
        ("STATUS", "status"),
        ("TASKS", "_task_counts"),
        ("CREATED", "created_ts"),
    ],
    "workers": [
        ("WORKER", "_display_id"),
        ("DOMAIN", "domain"),
        ("CONNECTIVITY", "connectivity_status"),
        ("STATE", "dispatch_status"),
        ("RUNNING", "current_running"),
    ],
}


# Stable exit codes for scripts and integrating applications. 2 is argparse's own usage-error code.
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_UNREACHABLE = 3
EXIT_NOT_FOUND = 4
EXIT_RUN_FAILED = 5  # `run --wait` finished with a non-success status


def exit_code_for(exc: APIError) -> int:
    if exc.status is None and "could not reach" in str(exc):
        return EXIT_UNREACHABLE
    if exc.status == 404:
        return EXIT_NOT_FOUND
    return EXIT_ERROR


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hydra-ctl", description="Operate a Hydra Jobs deployment")
    parser.add_argument("--api-url", default=os.getenv("HYDRA_API_URL", "http://localhost:8000"))
    parser.add_argument("--token", default=os.getenv("HYDRA_TOKEN") or os.getenv("API_TOKEN"))
    parser.add_argument("--domain", default=os.getenv("HYDRA_DOMAIN") or os.getenv("DOMAIN"))
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    output_parent = argparse.ArgumentParser(add_help=False)
    output_parent.add_argument("-o", "--output", choices=("table", "json", "yaml"), default="table")

    get = commands.add_parser("get", parents=[output_parent], help="List or fetch resources")
    get.add_argument("resource", choices=("jobs", "runs", "workers", "pipelines", "pipelineruns"))
    get.add_argument("name", nargs="?", help="One resource; for pipelineruns, the pipeline whose runs to list")
    get.add_argument("--search")
    get.add_argument("--limit", type=int, default=100)

    describe = commands.add_parser("describe", parents=[output_parent], help="Show one resource")
    describe.add_argument("resource", choices=("job", "run", "worker", "pipeline", "pipelinerun"))
    describe.add_argument("name")

    logs = commands.add_parser("logs", help="Print a run's logs")
    logs.add_argument("run_id")
    logs.add_argument("-f", "--follow", action="store_true")

    run = commands.add_parser("run", parents=[output_parent], help="Trigger a job")
    run.add_argument("job")
    run.add_argument("--param", action="append", default=[], metavar="KEY=VALUE")
    run.add_argument("--wait", action="store_true", help="Wait for the newly-created run to finish")
    run.add_argument("--wait-timeout", type=float, default=60, help="Maximum seconds to wait (default: 60)")

    apply = commands.add_parser(
        "apply", parents=[output_parent], help="Create a job, or create or update a pipeline, from YAML or JSON"
    )
    apply.add_argument("-f", "--filename", required=True)

    validate = commands.add_parser("validate", parents=[output_parent], help="Validate a job or pipeline YAML or JSON document")
    validate.add_argument("-f", "--filename", required=True)

    delete = commands.add_parser("delete", parents=[output_parent], help="Delete a resource")
    delete.add_argument("resource", choices=("job", "pipeline"))
    delete.add_argument("name")

    kill = commands.add_parser("kill", parents=[output_parent], help="Terminate a run")
    kill.add_argument("run_id")
    kill.add_argument("--wait", action="store_true", help="Wait for the run to become terminal")
    kill.add_argument("--wait-timeout", type=float, default=60)

    retry = commands.add_parser("retry", parents=[output_parent], help="Queue the job that produced a previous run")
    retry.add_argument("run_id")

    backfill = commands.add_parser("backfill", parents=[output_parent], help="Backfill a scheduled job")
    backfill.add_argument("job")
    backfill.add_argument("--from", dest="from_time", required=True)
    backfill.add_argument("--to", dest="to_time", required=True)

    pipeline = commands.add_parser("pipeline", parents=[output_parent], help="Run, rerun, cancel or backfill pipelines")
    pipeline_commands = pipeline.add_subparsers(dest="pipeline_command", required=True)
    p_run = pipeline_commands.add_parser("run", parents=[output_parent], help="Start a pipeline run")
    p_run.add_argument("pipeline")
    p_run.add_argument("--param", action="append", default=[], metavar="KEY=VALUE")
    p_run.add_argument("--wait", action="store_true", help="Wait for the pipeline run to finish")
    p_run.add_argument("--wait-timeout", type=float, default=600, help="Maximum seconds to wait (default: 600)")
    p_rerun = pipeline_commands.add_parser(
        "rerun", parents=[output_parent], help="Run a finished pipeline run's failed tasks and everything below them again"
    )
    p_rerun.add_argument("pipeline_run_id")
    p_rerun.add_argument("--from", dest="from_task", help="Rerun this task and everything below it instead")
    p_cancel = pipeline_commands.add_parser("cancel", parents=[output_parent], help="Cancel a pipeline run")
    p_cancel.add_argument("pipeline_run_id")
    p_backfill = pipeline_commands.add_parser("backfill", parents=[output_parent], help="Backfill a pipeline")
    p_backfill.add_argument("pipeline")
    p_backfill.add_argument("--from", dest="from_time", required=True)
    p_backfill.add_argument("--to", dest="to_time", required=True)
    p_backfill.add_argument("--param", action="append", default=[], metavar="KEY=VALUE")

    worker = commands.add_parser("worker", parents=[output_parent], help="Manage workers")
    worker_commands = worker.add_subparsers(dest="worker_command", required=True)
    state = worker_commands.add_parser("state", parents=[output_parent], help="Set dispatch state")
    state.add_argument("worker_id")
    state.add_argument("state", choices=("online", "draining", "offline"))
    spawn = worker_commands.add_parser("spawn", parents=[output_parent], help="Start worker processes (lite edition)")
    spawn.add_argument("--count", type=int, default=1)
    spawn.add_argument("--tag", action="append", default=[], help="Worker tag (repeatable)")
    spawn.add_argument("--max-concurrency", type=int)
    stop = worker_commands.add_parser("stop", parents=[output_parent], help="Drain and stop a supervised worker (lite edition)")
    stop.add_argument("worker_id")
    detach = worker_commands.add_parser("detach", parents=[output_parent], help="Detach a worker")
    detach.add_argument("worker_id")
    drain = worker_commands.add_parser(
        "drain", parents=[output_parent], help="Drain a worker and optionally wait for active jobs"
    )
    drain.add_argument("worker_id")
    drain.add_argument("--wait", action="store_true")
    drain.add_argument("--wait-timeout", type=float, default=60)

    overview = commands.add_parser("overview", parents=[output_parent], help="Show cluster health")
    overview.add_argument("view", nargs="?", default="statistics", choices=("statistics", "queue", "pressure"))

    token = commands.add_parser("token", parents=[output_parent], help="Manage the current domain token")
    token_commands = token.add_subparsers(dest="token_command", required=True)
    token_commands.add_parser("rotate", parents=[output_parent], help="Rotate the current domain token")

    commands.add_parser("doctor", parents=[output_parent], help="Read-only API, queue, and worker diagnostic report")

    from hydra_lite import cli_lite

    cli_lite.register(commands, output_parent)

    watch = commands.add_parser("watch", parents=[output_parent], help="Show repeated read-only job, run, worker, or queue state")
    watch.add_argument("resource", choices=("run", "worker", "queue", "health"))
    watch.add_argument("name", nargs="?")
    watch.add_argument("--interval", type=float, default=2)
    watch.add_argument("--count", type=int, default=1, help="Snapshots to print; 0 means until interrupted")

    audit = commands.add_parser("audit", parents=[output_parent], help="Export domain-scoped run history")
    audit_commands = audit.add_subparsers(dest="audit_command", required=True)
    export = audit_commands.add_parser("export", parents=[output_parent], help="Write the API-visible run history")
    # A distinct dest from the top-level --domain (shared by client_factory
    # below): argparse applies a subparser argument's own default even when
    # the user didn't pass it on that subcommand, so reusing "domain" here
    # would silently overwrite an already-parsed top-level --domain with
    # None the moment `audit export` runs, regardless of what came before it
    # on the command line.
    export.add_argument("--domain", dest="audit_domain", default=None, help="Admin-only domain filter (defaults to --domain)")
    return parser


def main(argv: list[str] | None = None, client_factory: type[HydraClient] = HydraClient) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "lite":
        from hydra_lite import cli_lite

        return cli_lite.dispatch(args, client_factory)
    if not args.token:
        # A loopback API URL with no explicit token: use the local lite daemon's token file, if any.
        from hydra_lite import cli_lite

        args.token = cli_lite.local_token(args.api_url)
    client = client_factory(args.api_url, token=args.token, domain=args.domain, timeout=args.timeout)
    try:
        if args.command == "get":
            return _get(client, args)
        if args.command == "describe":
            return _describe(client, args)
        if args.command == "logs":
            return _logs(client, args)
        if args.command == "run":
            job_id = _resolve_job(client, args.job)
            known_runs = {_id(run) for run in _items(client.job_runs(job_id), "runs")} if args.wait else set()
            result = client.run(job_id, _params(args.param))
            if args.wait:
                run_id = result.get("run_id")
                result["run"] = (
                    _wait_for_run(client, str(run_id), args.wait_timeout)
                    if run_id
                    else _wait_for_new_run(client, job_id, known_runs, args.wait_timeout)
                )
            _show(result, args.output)
            if args.wait and result["run"].get("status") != "success":
                return EXIT_RUN_FAILED
        elif args.command == "apply":
            document = _load_document(args.filename)
            if _is_pipeline(document):
                _show(client.request("POST", "/pipelines/apply", body=document), args.output)
            else:
                _show(client.submit(document), args.output)
        elif args.command == "validate":
            document = _load_document(args.filename)
            if _is_pipeline(document):
                result = client.request("POST", "/pipelines/validate", body=document)
                _show(result, args.output)
                if isinstance(result, dict) and result.get("valid") is False:
                    return EXIT_ERROR
            else:
                _show(client.validate(document), args.output)
        elif args.command == "delete":
            if args.resource == "pipeline":
                _show(client.request("DELETE", f"/pipelines/{_quote(args.name)}"), args.output)
            else:
                job_id = _resolve_job(client, args.name)
                _show(client.request("DELETE", f"/jobs/{_quote(job_id)}"), args.output)
        elif args.command == "pipeline":
            return _pipeline(client, args)
        elif args.command == "kill":
            result = client.cancel(args.run_id)
            if args.wait:
                result["run"] = _wait_for_run(client, args.run_id, args.wait_timeout)
            _show(result, args.output)
        elif args.command == "retry":
            run = client.run_details(args.run_id)
            job_id = run.get("job_id")
            if not job_id:
                raise APIError(f"run {args.run_id!r} does not contain a job_id")
            _show(client.run(str(job_id)), args.output)
        elif args.command == "backfill":
            job_id = _resolve_job(client, args.job)
            body = {"start_date": args.from_time, "end_date": args.to_time}
            _show(client.request("POST", f"/jobs/{_quote(job_id)}/backfill", body=body), args.output)
        elif args.command == "worker":
            if args.worker_command in {"state", "drain"}:
                state = args.state if args.worker_command == "state" else "draining"
                result = client.set_worker_state(args.worker_id, state)
                if args.worker_command == "drain" and args.wait:
                    result["worker"] = _wait_for_worker_drain(client, args.worker_id, args.wait_timeout)
                _show(result, args.output)
            elif args.worker_command == "spawn":
                body: dict[str, Any] = {"count": args.count}
                if args.tag:
                    body["tags"] = args.tag
                if args.max_concurrency:
                    body["max_concurrency"] = args.max_concurrency
                _show(client.request("POST", "/workers/spawn", body=body), args.output)
            elif args.worker_command == "stop":
                _show(client.request("POST", f"/workers/{_quote(args.worker_id)}/stop"), args.output)
            else:
                _show(client.request("POST", f"/workers/{_quote(args.worker_id)}/detach"), args.output)
        elif args.command == "overview":
            _show(client.request("GET", f"/overview/{args.view}"), args.output)
        elif args.command == "token":
            _show(client.rotate_token(), args.output)
        elif args.command == "doctor":
            _show(_doctor(client), args.output)
        elif args.command == "watch":
            _watch(client, args)
        elif args.command == "audit":
            domain = args.audit_domain if args.audit_domain is not None else args.domain
            _show(_complete_history(client, domain), args.output)
        return 0
    except APIError as exc:
        write_error(str(exc))
        return exit_code_for(exc)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        write_error(str(exc))
        return EXIT_ERROR


def _complete_history(client: HydraClient, domain: str | None) -> list:
    rows = []
    seen = set()
    cursor = None
    while True:
        query = {"domain": domain, "paged": "true", "limit": 200}
        if cursor:
            query["cursor"] = cursor
        page = client.request("GET", "/history/", query=query)
        if isinstance(page, list):
            return page  # older server without the paged shape
        rows.extend(page["items"])
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            return rows
        if cursor in seen:
            raise APIError("history endpoint repeated a cursor; export stopped")
        seen.add(cursor)


def _get(client: HydraClient, args: argparse.Namespace) -> int:
    if args.name and args.resource != "pipelineruns":
        singular = args.resource.removesuffix("s")
        return _describe(client, argparse.Namespace(resource=singular, name=args.name, output=args.output))
    path = {
        "jobs": "/jobs/",
        "runs": "/history/",
        "workers": "/workers/",
        "pipelines": "/pipelines/",
        "pipelineruns": f"/pipelines/{_quote(args.name)}/runs" if args.name else "/pipeline-runs/",
    }[args.resource]
    if args.resource in ("workers", "pipelines"):
        query = None
    elif args.resource == "pipelineruns":
        query = {"limit": args.limit}
    else:
        query = {"limit": args.limit, "search": args.search}
    payload = client.request("GET", path, query=query)
    rows = _items(payload, args.resource)
    if args.output != "table":
        write_document(payload, args.output)
    else:
        write_table((_display_row(item, args.resource) for item in rows), TABLES[args.resource])
    return 0


def _describe(client: HydraClient, args: argparse.Namespace) -> int:
    if args.resource == "job":
        item = client.request("GET", f"/jobs/{_quote(_resolve_job(client, args.name))}")
    elif args.resource == "run":
        item = client.request("GET", f"/runs/{_quote(args.name)}")
    elif args.resource == "pipeline":
        item = client.request("GET", f"/pipelines/{_quote(args.name)}")
    elif args.resource == "pipelinerun":
        item = client.request("GET", f"/pipeline-runs/{_quote(args.name)}")
    else:
        workers = _items(client.request("GET", "/workers/"), "workers")
        item = next((worker for worker in workers if str(_id(worker)) == args.name), None)
        if item is None:
            raise APIError(f"worker {args.name!r} was not found", 404)
    write_document(item, "yaml" if args.output == "table" else args.output)
    return 0


def _logs(client: HydraClient, args: argparse.Namespace) -> int:
    if args.follow:
        for event, payload in client.stream_sse(f"/runs/{_quote(args.run_id)}/stream"):
            if event == "log_chunk" and isinstance(payload, dict):
                print(payload.get("text", ""), end="", flush=True)
            elif event in {"error", "run_error"}:
                write_error(str(payload))
        return 0
    if _print_paged_logs(client, args.run_id):
        return 0
    # Older schedulers have no /runs/{id}/logs: print what the run document holds.
    run = client.run_details(args.run_id)
    stdout = run.get("stdout") or ""
    stderr = run.get("stderr") or ""
    if stdout:
        print(stdout, end="" if stdout.endswith("\n") else "\n")
    if stderr:
        print(stderr, end="" if stderr.endswith("\n") else "\n", file=sys.stderr)
    return 0


def _print_paged_logs(client: HydraClient, run_id: str) -> bool:
    """Print a run's whole output by paging ``/runs/{id}/logs`` until the offsets stop moving.

    Returns False, having printed nothing, when the server has no such endpoint.
    """
    path = f"/runs/{_quote(run_id)}/logs"
    out_offset = err_offset = 0
    last_out = last_err = ""
    while True:
        try:
            page = client.request("GET", path, query={"out_offset": out_offset, "err_offset": err_offset})
        except APIError as exc:
            if exc.status == 404 and out_offset == 0 and err_offset == 0:
                return False
            raise
        page = page or {}
        next_out = int(page.get("out_offset", out_offset) or 0)
        next_err = int(page.get("err_offset", err_offset) or 0)
        if next_out > out_offset and page.get("stdout"):
            last_out = page["stdout"]
            print(last_out, end="", flush=True)
        if next_err > err_offset and page.get("stderr"):
            last_err = page["stderr"]
            print(last_err, end="", file=sys.stderr, flush=True)
        if next_out <= out_offset and next_err <= err_offset:
            break
        out_offset, err_offset = next_out, next_err
    if last_out and not last_out.endswith("\n"):
        print()
    if last_err and not last_err.endswith("\n"):
        print(file=sys.stderr)
    return True


_TERMINAL_RUN_STATES = {"success", "failed", "timed_out", "cancelled", "canceled"}


def _wait_for_run(client: HydraClient, run_id: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.run_details(run_id)
        if run.get("status") in _TERMINAL_RUN_STATES:
            return run
        time.sleep(0.5)
    raise APIError(f"timed out waiting for run {run_id}")


def _wait_for_new_run(client: HydraClient, job_id: str, known_runs: set[Any], timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    run_id: str | None = None
    while time.monotonic() < deadline:
        runs = _items(client.job_runs(job_id), "runs")
        new = [run for run in runs if _id(run) not in known_runs]
        if len(new) > 1:
            raise APIError("legacy scheduler returned no run ID and multiple runs appeared; inspect job history")
        if new:
            run_id = str(_id(new[0]))
            break
        time.sleep(0.25)
    if run_id is None:
        raise APIError(f"timed out waiting for job {job_id} to create a run")
    return _wait_for_run(client, run_id, max(0.1, deadline - time.monotonic()))


def _wait_for_worker_drain(client: HydraClient, worker_id: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        workers = _items(client.workers(), "workers")
        worker = next((item for item in workers if str(_id(item)) == worker_id), None)
        if worker is None:
            raise APIError(f"worker {worker_id!r} disappeared while draining")
        if int(worker.get("current_running", 0)) == 0:
            return worker
        time.sleep(0.5)
    raise APIError(f"timed out waiting for worker {worker_id} to drain")


def _doctor(client: HydraClient) -> dict[str, Any]:
    return {
        "health": client.health(),
        "orchestration": client.request("GET", "/health/orchestration"),
        "queue": client.overview("queue"),
        "pressure": client.overview("pressure"),
        "workers": client.workers(),
    }


def _watch(client: HydraClient, args: argparse.Namespace) -> int:
    if args.interval <= 0 or args.count < 0:
        raise ValueError("watch interval must be positive and count cannot be negative")
    snapshot = 0
    while args.count == 0 or snapshot < args.count:
        if args.resource == "run":
            if not args.name:
                raise ValueError("watch run requires a run ID")
            value = client.run_details(args.name)
        elif args.resource == "worker":
            if not args.name:
                raise ValueError("watch worker requires a worker ID")
            workers = _items(client.workers(), "workers")
            value = next((item for item in workers if str(_id(item)) == args.name), None)
            if value is None:
                raise APIError(f"worker {args.name!r} was not found", 404)
        elif args.resource == "queue":
            value = client.overview("queue")
        else:
            value = client.health()
        write_document(value, args.output)
        snapshot += 1
        if args.count == 0 or snapshot < args.count:
            time.sleep(args.interval)
    return 0


def _resolve_job(client: HydraClient, value: str) -> str:
    try:
        job = client.request("GET", f"/jobs/{_quote(value)}")
        return str(_id(job))
    except APIError as exc:
        if exc.status != 404:
            raise
    # The server can filter exact names before the catalog cap. Older servers
    # ignore the name field, so keep the search and the final exact match here.
    matches = _items(client.request("GET", "/jobs/", query={"name": value, "search": value, "limit": 100}), "jobs")
    exact = [job for job in matches if job.get("name") == value]
    if len(exact) == 1:
        return str(_id(exact[0]))
    if not exact:
        raise APIError(f"job {value!r} was not found", 404)
    raise APIError(f"job name {value!r} is ambiguous; use its ID")


PIPELINE_RUN_DONE = {"success", "failed", "cancelled"}


def _is_pipeline(document: dict[str, Any]) -> bool:
    """A pipeline file names itself with ``pipeline:`` (or ``kind: pipeline``); a job file never has either."""
    return str(document.get("kind", "")).lower() == "pipeline" or "pipeline" in document


def _pipeline(client: HydraClient, args: argparse.Namespace) -> int:
    command = args.pipeline_command
    if command == "run":
        result = client.request("POST", f"/pipelines/{_quote(args.pipeline)}/run", body={"params": _params(args.param)})
        if args.wait:
            result["pipeline_run"] = _wait_for_pipeline_run(client, result["pipeline_run_id"], args.wait_timeout)
        _show(result, args.output)
        if args.wait and result["pipeline_run"].get("status") != "success":
            return EXIT_RUN_FAILED
    elif command == "rerun":
        body = {"from_task": args.from_task} if args.from_task else {}
        _show(client.request("POST", f"/pipeline-runs/{_quote(args.pipeline_run_id)}/rerun", body=body), args.output)
    elif command == "cancel":
        _show(client.request("POST", f"/pipeline-runs/{_quote(args.pipeline_run_id)}/cancel", body={}), args.output)
    else:
        body = {"start_date": args.from_time, "end_date": args.to_time, "params": _params(args.param)}
        _show(client.request("POST", f"/pipelines/{_quote(args.pipeline)}/backfill", body=body), args.output)
    return 0


def _wait_for_pipeline_run(client: HydraClient, pipeline_run_id: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        run = client.request("GET", f"/pipeline-runs/{_quote(pipeline_run_id)}")
        if run.get("status") in PIPELINE_RUN_DONE:
            return run
        if time.monotonic() >= deadline:
            raise APIError(f"pipeline run {pipeline_run_id} did not finish within {timeout:g}s (it is {run.get('status')})")
        time.sleep(1)


def _load_document(filename: str) -> dict[str, Any]:
    text = sys.stdin.read() if filename == "-" else Path(filename).read_text(encoding="utf-8")
    document = yaml.safe_load(text)
    if not isinstance(document, dict):
        raise ValueError("job definition must be a YAML or JSON object")
    return document


# Run params become environment variables, so names must be valid variable names.
# Keep in sync with scheduler/api/jobs.py (PARAM_KEY_PATTERN) and ui/src/utils/params.ts.
PARAM_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PARAM_KEY_MAX_LENGTH = 128


def _params(entries: list[str]) -> dict[str, str]:
    """Parse --param KEY=VALUE entries. Values are always sent as strings
    (they become environment variables, and the API only accepts strings)."""
    result: dict[str, str] = {}
    for entry in entries:
        if "=" not in entry:
            raise ValueError(f"invalid parameter {entry!r}; expected KEY=VALUE")
        key, value = entry.split("=", 1)
        if not key:
            raise ValueError("parameter name cannot be empty")
        if len(key) > PARAM_KEY_MAX_LENGTH or not PARAM_KEY_PATTERN.match(key):
            raise ValueError(
                f"invalid parameter name {key!r}: use letters, digits and underscores, "
                f"not starting with a digit (max {PARAM_KEY_MAX_LENGTH} characters)"
            )
        result[key] = value
    return result


def _items(payload: Any, resource: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in (resource, "items", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    raise APIError(f"unexpected response shape for {resource}")


def _display_row(item: dict[str, Any], resource: str) -> dict[str, Any]:
    row = dict(item)
    row["_display_id"] = _id(item)
    schedule = item.get("schedule")
    if resource in ("jobs", "pipelines") and isinstance(schedule, dict):
        row["_schedule"] = schedule.get("cron") or schedule.get("mode") or schedule.get("interval_seconds")
    if resource == "pipelines":
        row["_task_count"] = len(item.get("tasks") or [])
        row["_last"] = (item.get("latest_run") or {}).get("status")
    if resource == "pipelineruns":
        counts = item.get("task_counts") or {}
        row["_task_counts"] = " ".join(f"{state}={n}" for state, n in sorted(counts.items()))
    return row


def _id(item: dict[str, Any]) -> Any:
    return item.get("_id") or item.get("id") or item.get("worker_id")


def _quote(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


def _show(payload: Any, output: str) -> None:
    write_document(payload, "yaml" if output == "table" else output)


def entrypoint() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()
