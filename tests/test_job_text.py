"""Job output and script text on every OS.

These run everywhere, but they exist for Windows: without an explicit encoding Python reads child output and writes
script files in the Windows ANSI code page and with CRLF line endings. One accented character then lost a job's
output and hung it until its timeout, a check mark crashed a run before it started, and bash saw a stray ``\\r`` at
the end of every line.
"""

import platform
import shutil
import subprocess
import sys

import pytest
from pydantic import ValidationError

from scheduler.models.executor import PythonExecutor, ShellExecutor
from worker.executor import _write_script, execute_job
from worker.utils.os_exec import resolve_output_encoding

IS_WINDOWS = platform.system().lower().startswith("win")
BASH = shutil.which("bash")
POWERSHELL = shutil.which("pwsh") or (shutil.which("powershell") if IS_WINDOWS else None)

# Each mode: execute_job keyword arguments. "stream" is the path lite and the Python worker use (log callbacks);
# "plain" is the buffered path.
MODES = {"stream": {"log_callback_out": lambda _line: None, "log_callback_err": lambda _line: None}, "plain": {}}


def _py(code, **executor):
    return {"executor": {"type": "python", "code": code, "interpreter": sys.executable, **executor}, "timeout": 60}


@pytest.mark.parametrize("mode", MODES)
def test_utf8_output_with_accents_is_kept_whole_and_does_not_hang(mode):
    # 0x81 (inside the UTF-8 for "Á") has no character in cp1252: that byte killed the output reader on Windows.
    code = (
        "import sys\n"
        "sys.stdout.buffer.write('Á ā Ł 日本 ✓\\n'.encode('utf-8'))\n"
        "sys.stdout.buffer.write(b'x' * 200000 + b'\\n')\n"
        "sys.stdout.buffer.write(b'end\\n')\n"
    )
    rc, out, err = execute_job(_py(code), **MODES[mode])
    assert rc == 0, err
    assert "Á ā Ł 日本 ✓" in out and out.rstrip().endswith("end")


@pytest.mark.parametrize("mode", MODES)
def test_bytes_that_are_not_utf8_are_replaced_not_fatal(mode):
    code = "import sys; sys.stdout.buffer.write(b'A\\x81\\xffB\\n'); sys.stdout.flush(); print('end')"
    rc, out, err = execute_job(_py(code), **MODES[mode])
    assert rc == 0, err
    assert out.startswith("A") and "B" in out and "end" in out


@pytest.mark.parametrize("mode", MODES)
def test_python_job_can_print_and_contain_non_ascii(mode):
    rc, out, err = execute_job(_py("print('café ✓')"), **MODES[mode])
    assert rc == 0, err
    assert "café ✓" in out


@pytest.mark.parametrize("mode", MODES)
def test_output_encoding_reads_a_legacy_code_page(mode):
    code = "import sys; sys.stdout.buffer.write('café'.encode('cp1252'))"
    rc, out, err = execute_job(_py(code, output_encoding="cp1252"), **MODES[mode])
    assert rc == 0, err
    assert out == "café"


def test_unknown_output_encoding_fails_the_run_clearly():
    rc, _, err = execute_job(_py("print(1)", output_encoding="no-such-codec"))
    assert rc == 1 and "output_encoding" in err


@pytest.mark.skipif(BASH is None, reason="no bash on this host")
@pytest.mark.parametrize("mode", MODES)
def test_multi_line_bash_script_with_non_ascii_runs_cleanly(mode):
    script = "cd .\nname='café'\necho \"hello $name ✓\"\necho second line\n"
    job = {"executor": {"type": "shell", "shell": "bash", "script": script}, "timeout": 60}
    rc, out, err = execute_job(job, **MODES[mode])
    assert rc == 0, err
    assert "\r" not in err and "\r" not in out
    assert "hello café ✓" in out and "second line" in out


@pytest.mark.skipif(not IS_WINDOWS, reason="cmd.exe is Windows-only")
@pytest.mark.parametrize("executor_type", ["batch", "shell"])
def test_cmd_script_runs_lines_and_prints_utf8(executor_type):
    script = "@echo off\necho first\necho café\nexit /b 3\n"
    job = {"executor": {"type": executor_type, "shell": "cmd", "script": script}, "timeout": 60}
    rc, out, err = execute_job(job, **MODES["stream"])
    assert rc == 3, err
    assert "first" in out and "café" in out


@pytest.mark.skipif(POWERSHELL is None, reason="no PowerShell on this host")
@pytest.mark.parametrize("shell", ["pwsh", "powershell"])
def test_powershell_script_prints_utf8_and_keeps_its_exit_code(shell):
    if shell == "powershell" and not IS_WINDOWS:
        pytest.skip("Windows PowerShell 5.1 exists only on Windows")
    script = "Write-Output 'first'\nWrite-Output 'café ✓'\nexit 4\n"
    job = {"executor": {"type": "shell", "shell": shell, "script": script}, "timeout": 120}
    rc, out, err = execute_job(job, **MODES["stream"])
    assert rc == 4, err
    assert "first" in out and "café ✓" in out


@pytest.mark.skipif(POWERSHELL is None, reason="no PowerShell on this host")
def test_powershell_script_with_a_param_block_still_takes_arguments():
    script = "param([string]$Name)\nWrite-Output \"hi $Name\"\n"
    shell = "pwsh" if shutil.which("pwsh") else "powershell"
    job = {"executor": {"type": "shell", "shell": shell, "script": script, "args": ["-Name", "ada"]}, "timeout": 120}
    rc, out, err = execute_job(job)
    assert rc == 0, err
    assert "hi ada" in out


def _read(path):
    with open(path, "rb") as handle:
        return handle.read()


def test_scripts_are_written_with_the_line_endings_and_encoding_their_interpreter_reads(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_TEMP_DIR", str(tmp_path))
    text = "a\nb ✓\r\nc"
    assert _read(_write_script(text, ".sh", "t-", "utf-8")) == "a\nb ✓\nc".encode()
    assert _read(_write_script(text, ".py", "t-", "utf-8")) == "a\nb ✓\nc".encode()
    ps1 = _read(_write_script("Write-Output 'é'\n", ".ps1", "t-", "utf-8"))
    assert ps1.startswith(b"\xef\xbb\xbf[Console]::OutputEncoding") and ps1.endswith("Write-Output 'é'\r\n".encode())
    assert b"\n" not in ps1.replace(b"\r\n", b"")
    with_param = _read(_write_script("param($x)\nWrite-Output $x", ".ps1", "t-", "utf-8"))
    assert with_param == b"\xef\xbb\xbfparam($x)\r\nWrite-Output $x"  # param() must stay the first statement
    assert _read(_write_script("echo hi\n", ".bat", "t-", "utf-8")) == b"echo hi\r\n"
    assert _read(_write_script("echo é\n", ".bat", "t-", "utf-8")) == "@chcp 65001 >nul 2>nul\r\necho é\r\n".encode()
    assert _read(_write_script("echo é\n", ".bat", "t-", "cp1252")) == b"echo \xe9\r\n"


def test_output_encoding_names():
    assert resolve_output_encoding(None) == "utf-8"
    assert resolve_output_encoding("") == "utf-8"
    assert resolve_output_encoding("CP1252") == "cp1252"
    assert resolve_output_encoding("locale")
    assert resolve_output_encoding("oem")
    with pytest.raises(LookupError):
        resolve_output_encoding("no-such-codec")


def test_executor_model_validates_output_encoding():
    assert ShellExecutor(script="x").output_encoding is None
    assert ShellExecutor(script="x", output_encoding=" OEM ").output_encoding == "oem"
    assert PythonExecutor(code="x", output_encoding="Shift_JIS").output_encoding == "shift_jis"
    with pytest.raises(ValidationError):
        ShellExecutor(script="x", output_encoding="klingon")


@pytest.mark.skipif(not IS_WINDOWS, reason="process trees are killed with taskkill on Windows")
def test_timeout_on_windows_kills_the_jobs_children_too(tmp_path):
    pid_file = tmp_path / "child.pid"
    code = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(120)\n"
    )
    job = _py(code)
    job["timeout"] = 5
    rc, out, _ = execute_job(job, **MODES["stream"])
    assert rc == 124 and "started" in out
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    found = subprocess.run(
        ["tasklist", "/FI", f"PID eq {child_pid}", "/NH"], capture_output=True, encoding="utf-8", errors="replace"
    ).stdout
    assert str(child_pid) not in found, f"the job's child {child_pid} outlived the timeout"
