import codecs
import locale
import os
import platform
import subprocess
import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Sequence, Tuple

from ..runtime import _resolve_shell
from .job_env import base_job_env

IS_WINDOWS = platform.system().lower().startswith("win")

# Job output is read as UTF-8 on every OS. Without an explicit encoding, Python decodes child output with the
# Windows ANSI code page (cp1252 on English systems), where one byte it can't map killed the reader thread: the
# rest of the output was lost and the job hung until its timeout.
DEFAULT_OUTPUT_ENCODING = "utf-8"


def resolve_output_encoding(name: Optional[str]) -> str:
    """Codec used to read a job's output (and to write its script file).

    ``None``/empty means UTF-8. ``"locale"`` is the OS code page (cp1252 and the like on Windows), ``"oem"`` the
    Windows console code page that cmd.exe and older console tools print in (``"locale"`` elsewhere). Any other
    value must be a codec name Python knows, such as ``cp1252`` or ``shift_jis``.
    """
    value = (name or "").strip().lower()
    if not value:
        return DEFAULT_OUTPUT_ENCODING
    if value == "locale":
        return locale.getencoding()  # the OS code page, whatever Python's own UTF-8 mode says
    if value == "oem":
        return "oem" if IS_WINDOWS else locale.getencoding()
    return codecs.lookup(value).name


def child_env_defaults(encoding: str) -> Dict[str, str]:
    """Environment that makes common runtimes print in the codec Hydra reads job output with.

    A Python job on Windows otherwise writes to a pipe in the ANSI code page and fails on the first character it
    can't encode (``print('✓')``). Only set when the host does not already choose.
    """
    if codecs.lookup(encoding).name != "utf-8" or "PYTHONIOENCODING" in os.environ:
        return {}
    return {"PYTHONIOENCODING": "utf-8"}


def kill_process_tree(proc: "subprocess.Popen") -> None:
    """Kill ``proc`` and, on Windows, the processes it started.

    ``Popen.kill`` is ``TerminateProcess`` on Windows, which leaves a job's own children (the commands a bash or
    cmd script runs) running and holding the output pipes. ``taskkill /T`` follows the parent chain while the
    parent is still alive, so it has to come first.
    """
    if proc.poll() is not None:
        return
    if IS_WINDOWS:
        try:
            subprocess.run(  # noqa: S603,S607
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _merged_env(extra: Optional[Dict[str, str]], encoding: str = DEFAULT_OUTPUT_ENCODING) -> Dict[str, str]:
    merged = base_job_env()  # the worker's environment minus Hydra's own credentials (see job_env.py)
    merged.update(child_env_defaults(encoding))
    if extra:
        merged.update({k: str(v) for k, v in extra.items()})
    return merged


def _run(
    cmd: Sequence[str],
    timeout: Optional[int],
    env: Optional[Dict[str, str]],
    workdir: Optional[str],
    timed_out_holder: Optional[Dict[str, bool]] = None,
    encoding: Optional[str] = None,
):
    codec = resolve_output_encoding(encoding)
    proc = subprocess.Popen(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding=codec,
        errors="replace",
        cwd=workdir,
        env=_merged_env(env, codec),
    )
    try:
        out, err = proc.communicate(timeout=timeout if timeout and timeout > 0 else None)
    except subprocess.TimeoutExpired as exc:
        kill_process_tree(proc)
        try:
            # On Windows a grandchild that outlived the kill can keep the pipes open: don't wait for it forever.
            out, err = proc.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            out, err = exc.stdout, exc.stderr
        exc.stdout, exc.stderr = out, err
        # 124 is a portable, conventional sentinel (matches GNU coreutils'
        # `timeout`), but a normally-exiting command can legitimately return
        # 124 for its own reasons too — so it alone can't reliably tell a
        # caller "this timed out" apart from "this exited with code 124".
        # timed_out_holder carries that distinction explicitly for callers
        # that need it (see worker.py's run-status determination); the
        # sentinel return value is kept for existing/backward-compatible
        # callers that only check the return code.
        if timed_out_holder is not None:
            timed_out_holder["timed_out"] = True
        return 124, _as_text(exc.stdout, codec), _as_text(exc.stderr, codec)
    return proc.returncode, out or "", err or ""


def _as_text(value, codec: str) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(codec, errors="replace")
    return value


DEFAULT_MAX_OUTPUT_CHARS = 4 * 1024 * 1024


def max_output_chars() -> int:
    """How much of each stream a worker keeps in memory per command (HYDRA_MAX_LOG_BYTES, default 4 MiB).

    The full output already goes to the run's log stream; this only bounds the copy kept for the run_end and the
    completion checks, so a chatty job can't grow a long-lived worker without limit.
    """
    try:
        value = int(os.getenv("HYDRA_MAX_LOG_BYTES", "") or DEFAULT_MAX_OUTPUT_CHARS)
    except ValueError:
        return DEFAULT_MAX_OUTPUT_CHARS
    return value if value > 0 else DEFAULT_MAX_OUTPUT_CHARS


class HeadTailBuffer:
    """Keeps the first and last ``limit // 2`` characters of a stream written to it, and counts what fell between."""

    def __init__(self, limit: int):
        self.half = max(1, limit // 2)
        self._head: List[str] = []
        self._head_len = 0
        self._tail: Deque[str] = deque()
        self._tail_len = 0
        self.dropped = 0
        self._lock = threading.Lock()

    def append(self, text: str) -> None:
        if not text:
            return
        with self._lock:
            room = self.half - self._head_len
            if room > 0:
                part = text[:room]
                self._head.append(part)
                self._head_len += len(part)
                text = text[room:]
                if not text:
                    return
            self._tail.append(text)
            self._tail_len += len(text)
            while self._tail_len > self.half:
                extra = self._tail_len - self.half
                first = self._tail[0]
                if len(first) <= extra:
                    self._tail.popleft()
                    self._tail_len -= len(first)
                    self.dropped += len(first)
                else:
                    self._tail[0] = first[extra:]
                    self._tail_len -= extra
                    self.dropped += extra

    def text(self) -> str:
        with self._lock:
            head, tail = "".join(self._head), "".join(self._tail)
            if not self.dropped:
                return head + tail
            return f"{head}\n[hydra] ... {self.dropped} characters omitted by the worker (HYDRA_MAX_LOG_BYTES) ...\n{tail}"


def _run_with_callbacks(
    cmd: Sequence[str],
    timeout: Optional[int],
    env: Optional[Dict[str, str]],
    workdir: Optional[str],
    on_stdout: Optional[Callable[[str], None]] = None,
    on_stderr: Optional[Callable[[str], None]] = None,
    kill_event: Optional["threading.Event"] = None,
    timed_out_holder: Optional[Dict[str, bool]] = None,
    encoding: Optional[str] = None,
    input_text: Optional[str] = None,
    exact_env: Optional[Dict[str, str]] = None,
    cancel_without_grace: bool = False,
) -> Tuple[int, str, str]:
    """
    Run a command, streaming stdout/stderr via callbacks while still returning full buffers.
    """
    codec = resolve_output_encoding(encoding)
    proc = subprocess.Popen(
        list(cmd),
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding=codec,
        errors="replace",
        cwd=workdir,
        env=exact_env if exact_env is not None else _merged_env(env, codec),
    )
    stdout_buf = HeadTailBuffer(max_output_chars())
    stderr_buf = HeadTailBuffer(max_output_chars())
    done = threading.Event()

    def _drain(pipe, sink: "HeadTailBuffer", cb: Optional[Callable[[str], None]]):
        # Sandbox output is untrusted and cannot cause unbounded log writes
        # or allocate one arbitrary-length line before clipping.
        stream_budget = 256 if exact_env is not None else None
        for line in iter((lambda: pipe.readline(4096)) if exact_env is not None else pipe.readline, ""):
            sink.append(line)
            if cb and (stream_budget is None or stream_budget > 0):
                try:
                    cb(line)
                except Exception:
                    pass
                if stream_budget is not None:
                    stream_budget -= 1
        pipe.close()

    def _watch_kill():
        if kill_event is None:
            return
        # Wake up now and then so the thread ends with the command instead of waiting for a kill forever.
        while not kill_event.wait(0.5):
            if done.is_set():
                return
        if done.is_set():
            return
        try:
            if cancel_without_grace:
                proc.kill()
                return
            if IS_WINDOWS:
                # terminate() is already a hard kill on Windows; take the job's children with it.
                kill_process_tree(proc)
                return
            proc.terminate()
            time.sleep(2)
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass

    def _write_input():
        try:
            # Text-mode stdin on Windows would otherwise rewrite LFs to CRLF.
            proc.stdin.buffer.write(input_text.encode(codec))
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    threads = []
    if input_text is not None:
        threading.Thread(target=_write_input, daemon=True).start()
    if proc.stdout:
        t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_buf, on_stdout), daemon=True)
        t_out.start()
        threads.append(t_out)
    if proc.stderr:
        t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_buf, on_stderr), daemon=True)
        t_err.start()
        threads.append(t_err)
    if kill_event is not None:
        t_kill = threading.Thread(target=_watch_kill, daemon=True)
        t_kill.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout if timeout and timeout > 0 else None)
    except subprocess.TimeoutExpired:
        timed_out = True
        if cancel_without_grace:
            proc.kill()
        else:
            kill_process_tree(proc)
        proc.wait()
    finally:
        done.set()
    for t in threads:
        t.join(timeout=1)

    if timed_out and timed_out_holder is not None:
        timed_out_holder["timed_out"] = True
    return (124 if timed_out else proc.returncode), stdout_buf.text(), stderr_buf.text()


def run_command(
    command: str,
    shell: str = "bash",
    timeout: Optional[int] = None,
    env: Optional[Dict[str, str]] = None,
    workdir: Optional[str] = None,
    timed_out_holder: Optional[Dict[str, bool]] = None,
    encoding: Optional[str] = None,
) -> Tuple[int, str, str]:
    system = platform.system().lower()
    shell_lc = (shell or "bash").lower()
    shell_path = _resolve_shell(shell_lc)
    if system.startswith("linux") or system == "darwin":
        if shell_lc in ("bash", "cmd", "powershell"):
            cmd = [shell_path, "-lc", command]
        else:
            cmd = [shell_path, "-lc", command]
    elif system.startswith("win"):
        if shell_lc == "powershell":
            cmd = [shell_path, "-NoProfile", "-NonInteractive", "-Command", command]
        elif shell_lc == "cmd":
            cmd = [shell_path, "/c", command]
        elif shell_lc == "bash":
            cmd = [shell_path, "-lc", command]
        else:
            cmd = [_resolve_shell("powershell"), "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        cmd = [shell_path, "-lc", command]

    return _run(cmd, timeout, env, workdir, timed_out_holder=timed_out_holder, encoding=encoding)


def run_python(
    code: str,
    interpreter: str = "python3",
    args: Optional[List[str]] = None,
    timeout: Optional[int] = None,
    env: Optional[Dict[str, str]] = None,
    workdir: Optional[str] = None,
    timed_out_holder: Optional[Dict[str, bool]] = None,
    encoding: Optional[str] = None,
) -> Tuple[int, str, str]:
    cmd = [interpreter, "-c", code]
    if args:
        cmd.extend(args)
    return _run(cmd, timeout, env, workdir, timed_out_holder=timed_out_holder, encoding=encoding)


def run_external(
    binary: str,
    args: Optional[List[str]] = None,
    timeout: Optional[int] = None,
    env: Optional[Dict[str, str]] = None,
    workdir: Optional[str] = None,
    timed_out_holder: Optional[Dict[str, bool]] = None,
    encoding: Optional[str] = None,
) -> Tuple[int, str, str]:
    cmd = [binary]
    if args:
        cmd.extend(args)
    return _run(cmd, timeout, env, workdir, timed_out_holder=timed_out_holder, encoding=encoding)
