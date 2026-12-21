import json
import subprocess
import sys
import threading
from unittest.mock import Mock

import pytest

from worker import executor
from worker.utils import sandbox

IMAGE = "localhost/hydra-python@sha256:" + "1" * 64
PREFIX = ("/opt/podman", "--remote=false")
RUNTIME = (PREFIX, IMAGE)
JOB = {"execution_mode": "sandboxed", "executor": {"type": "shell", "script": "echo ok"}}


@pytest.mark.parametrize(
    "job",
    [
        {**JOB, "source": {"url": "/var/lib/fixtures"}},
        {**JOB, "executor": {"type": "shell", "script": "echo ok", "env": {"PRIVATE": "test"}}},
        {**JOB, "executor": {"type": "shell", "script": "echo ok", "kerberos": {"keytab": "/elsewhere"}}},
        {**JOB, "executor": {"type": "external", "command": "other"}},
        {**JOB, "completion": {"exit_codes": [125]}},
        {**JOB, "timeout": True},
        {**JOB, "executor": {"type": "shell", "script": "a" * (128 * 1024 + 1)}},
        {**JOB, "execution_mode": "other"},
    ],
)
def test_rejected_before_runtime_or_host_work(monkeypatch, job):
    for target, key in ((sandbox, "_probe"), (executor, "run_external"), (executor, "get_workspace_cache")):
        monkeypatch.setattr(target, key, Mock(side_effect=AssertionError("must not perform host work")))
    assert executor.execute_job(job)[0] == 125


def test_permitted_sandbox_unavailable_never_falls_back(monkeypatch):
    monkeypatch.setattr(sandbox, "_probe", lambda: None)
    monkeypatch.setattr(executor, "_write_script", Mock(side_effect=AssertionError("host script was prepared")))
    assert executor.execute_job(JOB)[0] == 125


@pytest.mark.parametrize("kind, key", [("shell", "script"), ("python", "code")])
def test_safe_container_argv_and_stdin_are_separate(monkeypatch, kind, key):
    controls = Mock()
    inspect = Mock()
    attach = Mock(return_value=(0, "ok", ""))
    monkeypatch.setattr(sandbox, "_probe", lambda: RUNTIME)
    monkeypatch.setattr(sandbox, "_control", controls)
    monkeypatch.setattr(sandbox, "_check_container", inspect)
    monkeypatch.setattr(sandbox, "_run_with_callbacks", attach)
    monkeypatch.setenv("WORKER_JOB_ENV", "inherit")
    monkeypatch.setenv("HYDRA_TOKEN", "fixture")
    monkeypatch.setenv("https_proxy", "https://local.fixture")
    script = "inline payload\r\n"
    assert executor.execute_job({**JOB, "executor": {"type": kind, key: script}, "timeout": 800}) == (0, "ok", "")
    args = controls.call_args_list[0].args
    assert args[0] == PREFIX
    for item in [
        "create", IMAGE, "--pull=never", "--net=none", "--http-proxy=false", "--unsetenv-all",
        "--read-only", "--user=65534:65534", "--cap-drop=all", "--security-opt=no-new-privileges",
        "--memory=256m", "--pids-limit=64", "--timeout=305",
    ]:
        assert item in args
    assert not any(str(arg).startswith(("--mount", "--volume", "--env-host", "--privileged")) for arg in args)
    assert script not in args
    name = inspect.call_args.args[1]
    assert attach.call_args.args[:2] == ([*PREFIX, "start", "--attach", "--interactive", name], 300)
    assert attach.call_args.kwargs["input_text"] == "inline payload\n"
    assert "HYDRA_TOKEN" not in attach.call_args.kwargs["exact_env"]
    assert "https_proxy" not in attach.call_args.kwargs["exact_env"]
    assert controls.call_args.args == (PREFIX, "rm", "--force", "--ignore", "--time=0", name)


@pytest.mark.parametrize("outcome", ["bad_inspect", "create_error", "attach_error", "cancelled", "timeout"])
def test_cleanup_on_each_unhappy_path(monkeypatch, outcome):
    event = threading.Event()
    flags = {}

    def inspect(*_args):
        if outcome == "bad_inspect":
            raise ValueError()
        if outcome == "cancelled":
            event.set()

    def control(*args):
        if outcome == "create_error" and args[1] == "create":
            raise subprocess.TimeoutExpired("create", 10)

    def attach(*args, **kwargs):
        if outcome == "attach_error":
            raise OSError()
        assert outcome == "timeout"
        kwargs["timed_out_holder"]["timed_out"] = True
        return 124, "", ""

    fn = Mock(side_effect=control)
    run = Mock(side_effect=attach)
    monkeypatch.setattr(sandbox, "_probe", lambda: RUNTIME)
    monkeypatch.setattr(sandbox, "_control", fn)
    monkeypatch.setattr(sandbox, "_check_container", inspect)
    monkeypatch.setattr(sandbox, "_run_with_callbacks", run)
    assert executor.execute_job(JOB, kill_event=event, timed_out_holder=flags)[0] == {
        "cancelled": 130,
        "timeout": 124,
    }.get(outcome, 125)
    assert fn.call_args.args[1:5] == ("rm", "--force", "--ignore", "--time=0")
    assert flags == ({"timed_out": True} if outcome == "timeout" else {})
    assert run.called == (outcome in {"attach_error", "timeout"})


def _inspection():
    return {
        "Mounts": [],
        "Config": {"User": "65534:65534", "Env": ["PATH=/usr/local/bin:/usr/bin:/bin"]},
        "HostConfig": {
            "NetworkMode": "none", "Privileged": False, "ReadonlyRootfs": True,
            "Memory": 268435456, "MemorySwap": 268435456, "PidsLimit": 64,
        },
    }


@pytest.mark.parametrize("path, value", [
    (("Mounts",), [{"Type": "bind", "Destination": "/workspace"}]),
    (("Config", "Env"), ["TOKEN=fixture"]),
    (("HostConfig", "Devices"), ["/dev/test"]),
    (("HostConfig", "Memory"), 0),
    (("HostConfig", "NetworkMode"), "host"),
    (("HostConfig", "Privileged"), True),
])
def test_rejects_oci_configuration_drift(monkeypatch, path, value):
    output = _inspection()
    element = output if len(path) == 1 else output[path[0]]
    element[path[-1]] = value
    monkeypatch.setattr(sandbox, "_control", lambda *_: Mock(stdout=json.dumps([output])))
    with pytest.raises(ValueError):
        sandbox._check_container(PREFIX, "fixture")


@pytest.mark.parametrize("host", ["Linux", "Windows"])
def test_runtime_must_be_local_linux_or_named_rootless_machine(monkeypatch, host):
    def control(prefix, *args):
        if args[0] == "machine":
            assert args == ("machine", "inspect", "rootless-fixture")
            return Mock(stdout=json.dumps([{"Rootful": False, "State": "running"}]))
        assert prefix[-1] == ("--remote=false" if host == "Linux" else "rootless-fixture")
        return Mock(stdout=json.dumps({
            "host": {
                "security": {"rootless": True, "seccompEnabled": True},
                "cgroupVersion": "v2",
                "cgroupControllers": ["memory", "cpu", "pids"],
            }
        }))

    monkeypatch.setattr(sandbox, "_control", control)
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: PREFIX[0])
    monkeypatch.setattr(sandbox.platform, "system", lambda: host)
    monkeypatch.setenv("HYDRA_SANDBOX_PODMAN_IMAGE", IMAGE)
    monkeypatch.setenv("HYDRA_SANDBOX_PODMAN_MACHINE", "rootless-fixture")
    prefix, image = sandbox._runtime()
    assert image == IMAGE
    assert prefix[1:] == (("--remote=false",) if host == "Linux" else ("--connection", "rootless-fixture"))


def test_smoke_exercises_both_runtimes_before_advertising(monkeypatch):
    execute = Mock(return_value=(0, "hydra-sandbox-ok\n", ""))
    monkeypatch.setenv("HYDRA_SANDBOX_PODMAN_IMAGE", IMAGE)
    monkeypatch.setattr(sandbox, "_runtime", lambda: RUNTIME)
    monkeypatch.setattr(sandbox, "_execute", execute)
    sandbox._probe.cache_clear()
    try:
        assert sandbox.sandbox_capability() == "sandbox_podman_v1"
        assert [call.args[1] for call in execute.call_args_list] == ["python", "shell"]
        assert sandbox.sandbox_capability() == "sandbox_podman_v1"
        assert execute.call_count == 2
    finally:
        sandbox._probe.cache_clear()



def test_sandbox_only_worker_blocks_legacy_before_host_exec(monkeypatch):
    monkeypatch.setenv("HYDRA_WORKER_SANDBOX_ONLY", "true")
    monkeypatch.setattr(executor, "_write_script", Mock(side_effect=AssertionError("host script was prepared")))
    assert executor.execute_job({"executor": JOB["executor"]})[0] == 125


def test_real_client_subprocess_streams_raw_utf8_input(monkeypatch):
    monkeypatch.setenv("WORKER_JOB_ENV", "inherit")
    monkeypatch.setenv("HYDRA_TOKEN", "fixture")
    capture = Mock()
    rc, out, err = sandbox._run_with_callbacks(
        [sys.executable, "-c", "import os, sys; print(repr(sys.stdin.buffer.read())); print(os.getenv('HYDRA_TOKEN'))"],
        5, None, None, on_stdout=capture, input_text="☃\n", exact_env=sandbox._client_env(),
    )
    assert rc == 0 and not err
    assert out.splitlines() == [repr("☃\n".encode("utf-8")), "None"]
    assert capture.call_count == 2
