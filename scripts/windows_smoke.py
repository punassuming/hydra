#!/usr/bin/env python3
"""End-to-end check of the lite edition on a real Windows host (run by .github/workflows/windows.yml).

Installs the built wheel into a fresh virtualenv under a folder whose name has a space, then:

1. starts the daemon with real worker processes and runs a multi-line bash (Git Bash), cmd, Windows PowerShell,
   PowerShell 7 and Python job, each printing non-ASCII text, and checks every one succeeds with its text intact;
2. starts a job that runs a child process, asks the daemon to exit, and checks that the daemon, its worker, the job
   and the job's child are all gone afterwards (nothing left running on its own);
3. registers the daemon as a Task Scheduler task with ``hydra-ctl lite service install --data-dir <spaced path>``,
   checks it comes up and runs a job, then ``service stop`` (a hard kill) leaves no worker behind, and removes it.

    uv build && python scripts/windows_smoke.py [--wheel-dir dist] [--skip-service]
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEXT = "café ✓"


def log(message: str) -> None:
    print(message, flush=True)


def sh(cmd, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, capture_output=True, encoding="utf-8", errors="replace", **kw)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def pid_alive(pid: int) -> bool:
    handle = ctypes.windll.kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED
    if not handle:
        return False
    try:
        return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def wait(predicate, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
        except (OSError, urllib.error.URLError, ValueError, KeyError) as exc:
            last = exc
        if last and not isinstance(last, Exception):
            return last
        time.sleep(0.5)
    raise SystemExit(f"FAIL: timed out waiting for {what} (last: {last!r})")


class Api:
    def __init__(self, port: int, token_file: Path):
        self.base = f"http://127.0.0.1:{port}"
        self.token_file = token_file

    def call(self, method: str, path: str, body=None):
        token = self.token_file.read_text(encoding="utf-8").strip()
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("x-api-key", token)
        req.add_header("content-type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - loopback
            return json.loads(resp.read().decode("utf-8") or "null")

    def healthy(self) -> bool:
        try:
            with urllib.request.urlopen(self.base + "/health", timeout=5) as resp:  # noqa: S310
                return resp.status == 200
        except (OSError, urllib.error.URLError):
            return False

    def run_job(self, name: str, executor: dict, timeout: float = 180) -> dict:
        job = self.call(
            "POST", "/jobs/", {"name": name, "executor": executor, "schedule": {"mode": "cron", "cron": "0 0 1 1 *"}}
        )
        run_id = self.call("POST", f"/jobs/{job['_id']}/run", {})["run_id"]
        return wait(
            lambda: (r := self.call("GET", f"/runs/{run_id}"))["status"] in {"success", "failed", "timed_out"} and r,
            timeout,
            f"run of {name}",
        )


def install(base: Path, wheel_dir: Path) -> Path:
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("uv is required")
    wheels = sorted(wheel_dir.glob("*.whl"))
    if not wheels:
        raise SystemExit(f"no wheel in {wheel_dir}; run `uv build` first")
    venv = base / "venv"
    sh([uv, "venv", str(venv)])
    py = venv / "Scripts" / "python.exe"
    sh([uv, "pip", "install", "--python", str(py), str(wheels[-1])])
    log(f"installed {wheels[-1].name} into {venv}")
    return venv


def check_jobs(api: Api) -> None:
    jobs = {
        "bash": {"type": "shell", "shell": "bash", "script": f"cd .\nname='{TEXT}'\necho \"bash $name\"\necho done\n"},
        "cmd": {"type": "shell", "shell": "cmd", "script": f"@echo off\necho cmd {TEXT}\necho done\n"},
        "batch": {"type": "batch", "shell": "cmd", "script": f"@echo off\necho batch {TEXT}\necho done\n"},
        "powershell": {
            "type": "shell",
            "shell": "powershell",
            "script": f"Write-Output 'powershell {TEXT}'\nWrite-Output done\n",
        },
        "pwsh": {"type": "shell", "shell": "pwsh", "script": f"Write-Output 'pwsh {TEXT}'\nWrite-Output done\n"},
        "python": {"type": "python", "code": f"print('python {TEXT}')\nprint('done')\n"},
    }
    failures = []
    for name, executor in jobs.items():
        run = api.run_job(f"smoke-{name}", executor)
        out = run.get("stdout") or ""
        ok = run["status"] == "success" and f"{name} {TEXT}" in out and "done" in out
        err = (run.get("stderr") or "").strip()[:300]
        log(f"{'ok  ' if ok else 'FAIL'} {name}: status={run['status']} stdout={out.strip()!r} stderr={err!r}")
        if not ok:
            failures.append(name)
    if failures:
        raise SystemExit(f"FAIL: jobs that did not run cleanly: {failures}")


def check_stop_leaves_nothing_behind(api: Api, daemon: subprocess.Popen, base: Path) -> None:
    child_pid_file, job_pid_file = base / "child.pid", base / "job.pid"
    code = (
        "import os, subprocess, sys, time\n"
        f"open({str(job_pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
        f"open({str(child_pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(600)\n"
    )
    job = api.call(
        "POST",
        "/jobs/",
        {
            "name": "smoke-long",
            "executor": {"type": "python", "code": code},
            "schedule": {"mode": "cron", "cron": "0 0 1 1 *"},
        },
    )
    api.call("POST", f"/jobs/{job['_id']}/run", {})
    wait(
        lambda: child_pid_file.exists() and child_pid_file.read_text(encoding="utf-8").strip(),
        60,
        "the long job to start",
    )
    workers = [w["pid"] for w in api.call("GET", "/workers/")]
    pids = {
        "job": int(job_pid_file.read_text(encoding="utf-8")),
        "child": int(child_pid_file.read_text(encoding="utf-8")),
    }
    pids.update({f"worker {p}": p for p in workers})
    api.call("POST", "/system/shutdown")
    daemon.wait(timeout=90)
    log(f"daemon exited with {daemon.returncode}")
    wait(lambda: not any(pid_alive(p) for p in pids.values()), 30, f"every process to end ({pids})")
    log(f"ok   stop: nothing left running ({', '.join(pids)})")


def check_service(venv: Path, base: Path) -> None:
    ctl = venv / "Scripts" / "hydra-ctl.exe"
    data = base / "service data"
    port = free_port()
    api = Api(port, data / "token")
    env = {
        **os.environ,
        "HYDRA_DATA_DIR": str(data),
        "HYDRA_PORT": str(port),
        "HYDRA_API_URL": f"http://127.0.0.1:{port}",
    }
    sh([str(ctl), "lite", "service", "install", "--data-dir", str(data), "--port", str(port)], env=env)
    try:
        try:
            wait(lambda: api.healthy(), 120, "the Task Scheduler daemon to answer")
        except SystemExit:
            status = subprocess.run(
                [str(ctl), "lite", "service", "status", "-o", "json"],
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
            )
            log(f"service status: {status.stdout.strip()} {status.stderr.strip()}")
            info = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-ScheduledTask -TaskPath '\\Hydra\\' | Format-List *; "
                 "Get-ScheduledTaskInfo -TaskPath '\\Hydra\\' -TaskName Daemon | Format-List *; whoami; query user"],
                capture_output=True, encoding="utf-8", errors="replace",
            )  # fmt: skip
            log(info.stdout + info.stderr)
            daemon_log = data / "daemon.log"
            if daemon_log.exists():
                log(daemon_log.read_text(encoding="utf-8", errors="replace")[-3000:])
            raise
        log(f"ok   service: daemon answers on port {port} with data dir {data}")
        run = api.run_job("svc-python", {"type": "python", "code": f"print('svc {TEXT}')"})
        if run["status"] != "success" or f"svc {TEXT}" not in (run.get("stdout") or ""):
            raise SystemExit(f"FAIL: job under the service: {run}")
        workers = [w["pid"] for w in api.call("GET", "/workers/") if w.get("pid")]
        sh([str(ctl), "lite", "service", "stop"], env=env)  # Stop-ScheduledTask: a hard kill of the daemon
        wait(lambda: not api.healthy(), 60, "the service to stop")
        wait(lambda: not any(pid_alive(p) for p in workers), 30, f"the service's workers to end ({workers})")
        log("ok   service: stop leaves no worker behind")
    finally:
        result = subprocess.run(
            [str(ctl), "lite", "service", "remove"], env=env, capture_output=True, encoding="utf-8", errors="replace"
        )
        log(f"service remove: {result.returncode} {result.stdout.strip()} {result.stderr.strip()}")


def main(argv: list[str]) -> int:
    # The console and CI logs on Windows default to the ANSI code page, which cannot print the non-ASCII text
    # these checks are about.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    if sys.platform != "win32":
        print("windows_smoke.py runs on Windows only", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheel-dir", default=str(ROOT / "dist"))
    parser.add_argument("--skip-service", action="store_true")
    args = parser.parse_args(argv)

    base = Path(tempfile.mkdtemp(prefix="hydra smoke "))  # a space on purpose
    venv = install(base, Path(args.wheel_dir))
    py = venv / "Scripts" / "python.exe"
    port = free_port()
    data = base / "data dir"
    env = {
        **os.environ,
        "HYDRA_DATA_DIR": str(data),
        "HYDRA_CONFIG_DIR": str(base / "cfg"),
        "HYDRA_PORT": str(port),
        "HYDRA_WORKER_MODE": "subprocess",
        "HYDRA_DEFAULT_WORKERS": "1",
    }
    daemon = subprocess.Popen(
        [str(py), "-m", "hydra_lite", "--service"],
        env=env,
        cwd=base,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    api = Api(port, data / "token")
    try:
        wait(lambda: api.healthy(), 120, "the daemon to answer")
        wait(lambda: [w for w in api.call("GET", "/workers/") if w["connectivity_status"] == "online"], 120, "a worker")
        check_jobs(api)
        check_stop_leaves_nothing_behind(api, daemon, base)
    finally:
        if daemon.poll() is None:
            daemon.kill()
        log_file = data / "daemon.log"
        if log_file.exists():
            log(
                "--- daemon.log (tail) ---\n"
                + "\n".join(log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
            )
    if not args.skip_service:
        check_service(venv, base)
    shutil.rmtree(base, ignore_errors=True)
    log("OK: Windows smoke passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
