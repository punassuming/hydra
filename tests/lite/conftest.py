import os
import socket
import sys
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient

from hydra_lite import config as config_module
from hydra_lite.daemon.app import create_app
from hydra_lite.daemon.runtime import Daemon


def make_config(tmp_path, **overrides):
    return config_module.load(
        overrides={"data_dir": tmp_path, "max_concurrency": 2, "worker_mode": "inproc", **overrides},
        env={},
        config_path=tmp_path / "none.toml",
    )


@pytest.fixture()
def daemon(tmp_path):
    return Daemon(make_config(tmp_path))


@pytest.fixture()
def client(daemon):
    app = create_app(daemon)
    with TestClient(app, headers={"x-api-key": daemon.token}) as c:
        yield c


def start_live(daemon):
    """Serve ``daemon`` on a real loopback port (urllib clients and subprocess workers need a socket)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    daemon.config.port = port
    daemon.base_url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(create_app(daemon), host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    return f"http://127.0.0.1:{port}", server, thread


def stop_live(server, thread):
    server.should_exit = True
    thread.join(timeout=30)


@pytest.fixture()
def live_server(daemon):
    """A real uvicorn on a free loopback port (urllib-based hydra-ctl needs a socket)."""
    url, server, thread = start_live(daemon)
    yield url, daemon.token
    stop_live(server, thread)


@pytest.fixture()
def sub_daemon(tmp_path):
    """A daemon that supervises real worker processes (one permanent worker by default)."""
    # Workers beat every 2 s. A 3 s limit leaves one second of slack, which a busy Windows runner can miss; the run
    # is then marked lost though the worker is fine. Scale it like every other wait.
    return Daemon(make_config(tmp_path, worker_mode="subprocess", default_workers=1, max_workers=3, heartbeat_ttl=scaled(3.0)))


@pytest.fixture()
def sub_live(sub_daemon):
    url, server, thread = start_live(sub_daemon)
    from cli._client import HydraClient

    api = HydraClient(url, token=sub_daemon.token, timeout=30)
    wait_for(lambda: any(w["connectivity_status"] == "online" for w in api.request("GET", "/workers/")), timeout=30)
    yield api, sub_daemon
    stop_live(server, thread)


@pytest.fixture()
def proto_client(tmp_path):
    """TestClient on a subprocess-mode daemon that never spawns workers: tests play the worker by hand."""
    d = Daemon(make_config(tmp_path, worker_mode="subprocess", default_workers=0, max_workers=0))
    with TestClient(create_app(d), headers={"x-api-key": d.token}) as c:
        yield c, d


# Windows starts a Python process (every job, every lite worker) several times slower than Linux, and virus
# scanning slows the first run of each new temp file further. Every wait budget in the lite tests is scaled by this
# factor so the same test is as strict about behaviour and not stricter about speed. HYDRA_TEST_TIME_SCALE overrides.
TIME_SCALE = float(os.getenv("HYDRA_TEST_TIME_SCALE") or (3.0 if sys.platform == "win32" else 1.0))


def scaled(seconds: float) -> float:
    return seconds * TIME_SCALE


def wait_for(predicate, timeout=15.0, interval=0.1):
    """Poll ``predicate`` until it returns something truthy; on timeout say what it last returned."""
    budget = scaled(timeout)
    deadline = time.monotonic() + budget
    value = None
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    shown = repr(value)
    if len(shown) > 1500:
        shown = shown[:1500] + "..."
    raise AssertionError(f"condition not met in time ({budget:.0f}s); last value: {shown}")


def pid_alive(pid: int) -> bool:
    """Whether a process is still running, without signalling it (os.kill(pid, 0) kills it on Windows)."""
    if sys.platform == "win32":
        import ctypes

        SYNCHRONIZE, QUERY_LIMITED = 0x00100000, 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE | QUERY_LIMITED, False, pid)
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x00000102  # WAIT_TIMEOUT: still running
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def hard_kill(pid: int) -> None:
    """Kill a process the way a crash would: SIGKILL on POSIX, TerminateProcess on Windows."""
    import signal

    os.kill(pid, signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL)


def py_job(name, code, **extra):
    return {"name": name, "executor": {"type": "python", "code": code}, **extra}
