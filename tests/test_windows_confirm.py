"""Temporary: shows the Windows bugs from the audit on Windows CI before the fixes land (removed by the fix commit)."""

import shutil
import subprocess
import sys

import pytest

from worker.executor import execute_job

STREAM = {"log_callback_out": lambda _l: None, "log_callback_err": lambda _l: None}


def _py(code, timeout=30):
    return {"executor": {"type": "python", "code": code, "interpreter": sys.executable}, "timeout": timeout}


def test_confirm_w1_accented_output_is_kept_and_does_not_hang():
    code = "import sys; sys.stdout.buffer.write('Á ✓\\n'.encode()); sys.stdout.buffer.write(b'x'*200000 + b'\\nend\\n')"
    rc, out, err = execute_job(_py(code), **STREAM)
    assert rc == 0 and "Á ✓" in out and out.rstrip().endswith("end"), (rc, out[:80], err[-300:])


def test_confirm_w2_python_job_with_cafe():
    rc, out, err = execute_job(_py("print('café')"), **STREAM)
    assert rc == 0 and "café" in out, (rc, out, err[-300:])


@pytest.mark.skipif(shutil.which("bash") is None, reason="no bash")
def test_confirm_w2_multi_line_bash_script():
    job = {"executor": {"type": "shell", "shell": "bash", "script": "cd .\necho one\necho two\n"}, "timeout": 60}
    rc, out, err = execute_job(job, **STREAM)
    assert rc == 0 and "\r" not in err and "two" in out, (rc, out, err)


@pytest.mark.skipif(shutil.which("bash") is None, reason="no bash")
def test_confirm_w2_check_mark_in_bash_script():
    job = {"executor": {"type": "shell", "shell": "bash", "script": "echo done ✓"}, "timeout": 60}
    rc, out, err = execute_job(job, **STREAM)
    assert rc == 0 and "done ✓" in out, (rc, out, err)


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe")
def test_confirm_cmd_shell_job():
    job = {"executor": {"type": "shell", "shell": "cmd", "script": "@echo off\necho one\necho two\n"}, "timeout": 60}
    rc, out, err = execute_job(job, **STREAM)
    assert rc == 0 and "two" in out, (rc, out, err)


def test_confirm_w4_service_data_dir_with_a_space():
    from hydra_lite.service import ServiceSpec
    from hydra_lite.service.windows import build_command
    from worker.windows_tasks import build_register_script

    cmd = build_command(ServiceSpec(python="C:\\Program Files\\Py\\python.exe", data_dir="C:\\Users\\Jane Doe\\h"))
    assert '"C:\\Users\\Jane Doe\\h"' in cmd, cmd
    script = build_register_script("\\Hydra\\T", cmd)
    assert "-Execute 'C:\\Program Files\\Py\\python.exe'" in script, [line for line in script.splitlines() if "Execute" in line]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows kill semantics")
def test_confirm_timeout_kills_the_jobs_child(tmp_path):
    pid_file = tmp_path / "child.pid"
    code = (
        "import subprocess, sys, time\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(c.pid))\n"
        "time.sleep(120)\n"
    )
    rc, _, _ = execute_job(_py(code, timeout=8), **STREAM)
    pid = pid_file.read_text()
    found = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)
    assert rc == 124 and pid not in found, (rc, found)


@pytest.mark.skipif(shutil.which("bash") is None, reason="no bash")
def test_confirm_w5_bash_login_start_time():
    import time

    times = {}
    for flags in (["-c"], ["-l", "-c"]):
        t = time.monotonic()
        subprocess.run([shutil.which("bash"), *flags, "true"], check=True)
        times[" ".join(flags)] = round(time.monotonic() - t, 2)
    print("bash start times:", times)
    assert times["-l -c"] < 5, times
