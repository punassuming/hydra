"""Single-instance lock, rotating logs, and the real daemon process started the way a service manager does."""

import logging
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from cli._client import APIError, HydraClient
from hydra_lite import logging_setup
from hydra_lite.pidlock import AlreadyRunning, DaemonLock


def test_lock_is_exclusive_and_reusable(tmp_path):
    path = tmp_path / "daemon.lock"
    first = DaemonLock(path).acquire()
    with pytest.raises(AlreadyRunning) as exc:
        DaemonLock(path).acquire()
    assert exc.value.pid == os.getpid() and "already running" in str(exc.value)
    first.release()
    DaemonLock(path).acquire().release()


def test_lock_dies_with_its_process_so_there_are_no_stale_locks(tmp_path):
    path = tmp_path / "daemon.lock"
    code = (
        "from hydra_lite.pidlock import DaemonLock; import os, time; "
        f"DaemonLock({str(path)!r}).acquire(); print('held', os.getpid(), flush=True); time.sleep(60)"
    )
    holder = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, encoding="utf-8")
    try:
        word, pid = holder.stdout.readline().split()
        assert word == "held"
        with pytest.raises(AlreadyRunning) as exc:
            DaemonLock(path).acquire()
        # Not holder.pid: in a Windows virtualenv sys.executable is a launcher that runs the real python as a child.
        assert exc.value.pid == int(pid)
        holder.kill()
        holder.wait()
        DaemonLock(path).acquire().release()  # crash left no stale lock behind
    finally:
        holder.kill()


def test_rotating_file_logging_and_no_console_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(logging_setup, "MAX_BYTES", 2000)
    log_file = tmp_path / "logs" / "daemon.log"
    logging_setup.configure_logging(log_file)
    logger = logging.getLogger("hydra_lite.test")
    for i in range(200):
        logger.info("line %s %s", i, "x" * 40)
    for h in logging.getLogger().handlers:
        h.flush()
    assert log_file.exists() and log_file.with_name("daemon.log.1").exists()
    assert log_file.stat().st_size <= 2000 + 200
    monkeypatch.setattr(sys, "stderr", None)  # pythonw.exe has no stderr
    logging_setup.configure_logging(None)
    logger.info("must not raise")
    logging_setup.configure_logging(None)  # restore a sane root for other tests


def test_rotate_if_large(tmp_path):
    f = tmp_path / "w.log"
    f.write_bytes(b"x" * 50)
    logging_setup.rotate_if_large(f, limit=10)
    assert not f.exists() and (tmp_path / "w.log.1").read_bytes() == b"x" * 50
    logging_setup.rotate_if_large(f, limit=10)  # missing file is fine


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _daemon(tmp_path, port, extra_env=None):
    env = {
        **os.environ,
        "HYDRA_DATA_DIR": str(tmp_path / "data"),
        "HYDRA_CONFIG_DIR": str(tmp_path / "cfg"),
        "HYDRA_WORKER_MODE": "inproc",
        **(extra_env or {}),
    }
    return subprocess.Popen(
        [sys.executable, "-m", "hydra_lite", "--service", "--port", str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_health(port, proc, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"daemon exited early: {proc.stderr.read()}")
        try:
            return HydraClient(f"http://127.0.0.1:{port}", timeout=2).health()
        except APIError:
            time.sleep(0.2)
    raise AssertionError("daemon did not come up")


def test_second_daemon_on_the_same_data_dir_refuses_and_logs_go_to_a_rotating_file(tmp_path):
    port = _free_port()
    first = _daemon(tmp_path, port)
    try:
        assert _wait_health(port, first, timeout=90 if sys.platform == "win32" else 30)["edition"] == "lite"
        second = _daemon(tmp_path, _free_port())
        _, err = second.communicate(timeout=90)
        assert second.returncode == 3 and "already running" in err
        log = (tmp_path / "data" / "daemon.log").read_text(encoding="utf-8")
        assert "Uvicorn running" in log or "Application startup complete" in log  # service mode logs to the file
        if sys.platform == "win32":
            # No SIGTERM on Windows: a service stop or Task Scheduler "end" is TerminateProcess. The OS lock goes
            # with the process, so the next start is not blocked by a stale lock.
            first.terminate()
            first.wait(timeout=40)
        else:
            first.send_signal(signal.SIGTERM)
            # uvicorn finishes its graceful shutdown and then re-raises SIGTERM; systemd treats that as a clean stop
            assert first.wait(timeout=40) in (0, -signal.SIGTERM)
            assert "Finished server process" in (tmp_path / "data" / "daemon.log").read_text(encoding="utf-8")
        # after the first daemon is gone the lock is free again. Windows drops a dead process's byte-range locks
        # asynchronously ("the time it takes ... depends upon available system resources", LockFileEx docs), so a
        # free lock may take a moment to show there.
        lock_deadline = time.time() + (15 if sys.platform == "win32" else 0)
        while True:
            try:
                DaemonLock(tmp_path / "data" / "daemon.lock").acquire().release()
                break
            except AlreadyRunning:
                if time.time() >= lock_deadline:
                    raise
                time.sleep(0.2)
    finally:
        if first.poll() is None:
            first.kill()


def test_port_in_use_fails_loudly(tmp_path):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        proc = _daemon(tmp_path, busy.getsockname()[1])
        _, err = proc.communicate(timeout=40)
    assert proc.returncode != 0
    log = (tmp_path / "data" / "daemon.log").read_text().lower()
    # the OS wording differs (Linux "address already in use", Windows "only one usage of each socket address")
    assert "could not start" in log or "address already in use" in err.lower()


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX: systemd stops the cgroup and workers exit once the daemon is gone")
def test_windows_workers_and_their_jobs_end_when_the_daemon_is_killed(tmp_path):
    """A service stop is TerminateProcess on the daemon; its workers and their job processes must not run on alone."""
    from conftest import pid_alive, wait_for

    port = _free_port()
    daemon = _daemon(tmp_path, port, {"HYDRA_WORKER_MODE": "subprocess", "HYDRA_DEFAULT_WORKERS": "1"})
    try:
        _wait_health(port, daemon, timeout=90)
        token = (tmp_path / "data" / "token").read_text(encoding="utf-8").strip()
        api = HydraClient(f"http://127.0.0.1:{port}", token=token, timeout=30)
        [worker] = wait_for(
            lambda: [w for w in api.request("GET", "/workers/") if w["connectivity_status"] == "online"], timeout=30
        )
        pid_file = tmp_path / "job.pid"
        code = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(300)"
        body = {"name": "long", "executor": {"type": "python", "code": code}, "schedule": {"mode": "cron", "cron": "0 0 1 1 *"}}
        job = api.request("POST", "/jobs/", body=body)
        api.request("POST", f"/jobs/{job['_id']}/run", body={})
        wait_for(lambda: pid_file.exists() and pid_file.read_text(encoding="utf-8").strip(), timeout=30)
        job_pid = int(pid_file.read_text(encoding="utf-8"))
        daemon.terminate()  # what Stop-ScheduledTask does
        daemon.wait(timeout=30)
        wait_for(lambda: not pid_alive(worker["pid"]) and not pid_alive(job_pid), timeout=15)
    finally:
        if daemon.poll() is None:
            daemon.kill()


@pytest.mark.skipif(sys.platform != "linux", reason="Unix lifecycle integration; Windows has its own packaged service smoke")
def test_cli_background_daemon_waits_for_ready_and_exit(tmp_path, monkeypatch, capsys):
    from cli.__main__ import main

    port = _free_port()
    monkeypatch.setenv("HYDRA_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("HYDRA_WORKER_MODE", "inproc")
    monkeypatch.setenv("HYDRA_DEFAULT_WORKERS", "0")
    monkeypatch.delenv("HYDRA_API_URL", raising=False)
    flags = ["--port", str(port), "--data-dir", str(tmp_path / "data")]
    pre = ["--timeout", "12", "lite", "daemon"]
    try:
        assert main(pre + ["start", *flags]) == 0
        assert "started hydra daemon" in capsys.readouterr().out
        assert main(pre + ["stop", *flags]) == 0
        assert "daemon stopped" in capsys.readouterr().out
        # A second invocation at the same location must not race the first daemon's lock.
        assert main(pre + ["start", *flags]) == 0
    finally:
        main(pre + ["stop", *flags])
