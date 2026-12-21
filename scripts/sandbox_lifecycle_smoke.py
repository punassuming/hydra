#!/usr/bin/env python3
"""Opt-in Lite sandbox smoke on a prepared Linux or Windows Podman host.

This launches a disposable Lite daemon on loopback. It never pulls an image
or talks to an existing Hydra deployment. Use a dedicated runtime identity.
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cli._client import APIError, HydraClient  # noqa: E402

GUEST_PROBE = """\
import os
from pathlib import Path
status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
assert os.getuid() != 0, 'guest process has root UID'
assert int(status['CapEff'].strip(), 16) == 0, 'guest has effective capabilities'
assert status['NoNewPrivs'].strip() == '1', 'no-new-privileges not enforced'
assert status['Seccomp'].strip() == '2', 'seccomp filter not active'
assert set(os.listdir('/sys/class/net')) <= {'lo'}, 'guest has a non-loopback interface'
assert 'HYDRA_SANDBOX_SMOKE_HOST_ONLY' not in os.environ, 'host environment leaked'
assert 'API_TOKEN' not in os.environ and 'REDIS_PASSWORD' not in os.environ, 'worker credentials leaked'
mounts = [line.split() for line in Path('/proc/self/mountinfo').read_text().splitlines()]
assert any(m[4] == '/' and 'ro' in m[5].split(',') for m in mounts), 'guest root is not read-only'
print('HYDRA_ISOLATED_PROBE_OK')
"""


def wait_for(fn, timeout: float, description: str):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            value = fn()
            if value:
                return value
        except (APIError, OSError):
            pass
        time.sleep(0.25)
    raise RuntimeError(f"timed out waiting for {description}")


def submit(client: HydraClient, name: str, code: str, mode: str, timeout: int) -> str:
    job = client.request("POST", "/jobs/", body={
        "name": name,
        "executor": {"type": "python", "code": code},
        "execution_mode": mode,
        "timeout": timeout,
        "schedule": {"mode": "cron", "cron": "0 0 1 1 *", "enabled": False},
    })
    return client.run(job["_id"], {})["run_id"]


def terminal(client: HydraClient, run_id: str, timeout: int = 35) -> dict:
    def finished():
        run = client.run_details(run_id)
        return run if run.get("status") in {"success", "failed", "timed_out"} else None

    return wait_for(finished, timeout, f"terminal run {run_id}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    profile = parser.add_mutually_exclusive_group(required=True)
    profile.add_argument("--image", help="already installed, fully qualified OCI image @sha256 digest")
    profile.add_argument("--verify-unavailable", action="store_true", help="verify fail-closed routing with the engine disabled")
    parser.add_argument("--machine", help="optional Windows Podman Machine name")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="hydra-sandbox-smoke-") as directory:
        root = Path(directory)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        env = {k: v for k, v in os.environ.items() if not k.startswith("HYDRA_")}
        env.update(
            HYDRA_DATA_DIR=str(root / "data"),
            HYDRA_CONFIG_DIR=str(root / "config"),
            HYDRA_PORT=str(port),
            HYDRA_HOST="127.0.0.1",
            HYDRA_DEFAULT_WORKERS="1",
            HYDRA_SANDBOX_PODMAN_IMAGE=args.image or "",
            HYDRA_SANDBOX_SMOKE_HOST_ONLY="this string must stay out of the guest",
        )
        if args.machine:
            env["HYDRA_SANDBOX_PODMAN_MACHINE"] = args.machine
        log_path = root / "daemon.stderr.log"
        with log_path.open("wb") as log:
            proc = subprocess.Popen([sys.executable, "-m", "hydra_lite", "--service"], cwd=ROOT, env=env, stdout=log, stderr=log)
        client = None
        try:
            wait_for(lambda: HydraClient(url, timeout=2).health(), 25, "isolated Lite API")
            token = (root / "data" / "token").read_text(encoding="utf-8").strip()
            client = HydraClient(url, token=token, timeout=3)
            if args.verify_unavailable:
                wait_for(lambda: client.request("GET", "/workers/"), 25, "registered trusted worker")
                rid = submit(client, "sandbox unavailable", "print('THIS MUST NOT RUN ON HOST')", "sandboxed", 15)
                tid = submit(client, "trusted available", "print('HYDRA_HOST_PATH_OK')", "trusted", 15)
                result = terminal(client, tid)
                assert result["status"] == "success" and "HYDRA_HOST_PATH_OK" in (result.get("stdout") or ""), result
                pending = client.run_details(rid)
                assert pending["status"] == "pending" and not pending.get("worker_id") and not pending.get("stdout"), pending
                print("PASS: trusted host job ran; sandboxed job stayed pending without the engine")
                return 0
            wait_for(
                lambda: any("sandbox_podman_v1" in w.get("capabilities", []) for w in client.request("GET", "/workers/")),
                40, "a sandbox worker (check rootless Podman, image and cgroup settings)",
            )
            rid = submit(client, "sandbox smoke isolation", GUEST_PROBE, "sandboxed", 20)
            result = terminal(client, rid)
            assert result["status"] == "success" and "HYDRA_ISOLATED_PROBE_OK" in (result.get("stdout") or ""), result
            rid = submit(client, "trusted smoke compatibility", "print('HYDRA_HOST_PATH_OK')", "trusted", 15)
            result = terminal(client, rid)
            assert result["status"] == "success" and "HYDRA_HOST_PATH_OK" in (result.get("stdout") or ""), result
            rid = submit(client, "sandbox smoke timeout", "import time; time.sleep(30)", "sandboxed", 3)
            assert terminal(client, rid)["status"] == "timed_out"
            rid = submit(client, "sandbox smoke cancellation", "import time; time.sleep(30)", "sandboxed", 25)
            wait_for(lambda: client.run_details(rid)["status"] == "running", 15, "running sandbox")
            client.cancel(rid)
            assert terminal(client, rid)["status"] != "success"
            print("PASS: actual Lite trusted and sandboxed jobs, guest invariants, timeout and cancellation")
            return 0
        finally:
            try:
                if proc.poll() is None and client is not None:
                    client.request("POST", "/system/shutdown")
                    proc.wait(timeout=30)
            except (APIError, OSError, subprocess.TimeoutExpired):
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


if __name__ == "__main__":
    raise SystemExit(main())
