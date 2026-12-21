import json
import os
import platform
import tempfile
import threading
import time
from typing import Callable

from redis.exceptions import RedisError

from ..config import get_domain
from ..redis_client import get_redis

_IS_WINDOWS = platform.system().lower().startswith("win")

# /tmp does not exist on Windows (it resolves to \\tmp on the current drive), so the file went nowhere there.
# portable-ok: Windows uses its temp folder
_DEFAULT_HEARTBEAT_DIR = tempfile.gettempdir() if _IS_WINDOWS else "/tmp"  # noqa: S108 - container liveness probe path
HEARTBEAT_FILE = os.getenv("WORKER_HEARTBEAT_FILE", os.path.join(_DEFAULT_HEARTBEAT_DIR, "hydra_worker_heartbeat"))


def _touch_heartbeat_file() -> None:
    """Update the local liveness file used by the container HEALTHCHECK.

    This reflects only "is the heartbeat loop thread still executing" —
    intentionally independent of Redis reachability, which the loop already
    tolerates and retries on its own. It is a narrow liveness signal for
    catching a hung/deadlocked process, not a readiness check.
    """
    try:
        with open(HEARTBEAT_FILE, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except OSError:
        # Liveness file is best-effort; never let it take down the worker.
        pass


def _collect_process_metrics_linux() -> dict:
    """
    Collect process/memory metrics from the worker container namespace.
    We sum VmRSS across visible /proc entries so child execution processes are included.
    """
    total_rss_kb = 0
    process_count = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        # portable-ok: Linux-only metrics; Windows uses _collect_process_metrics_windows
        status_path = f"/proc/{entry}/status"
        try:
            vm_rss_kb = 0
            with open(status_path, "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            vm_rss_kb = int(parts[1])
                        break
            process_count += 1
            total_rss_kb += vm_rss_kb
        except (FileNotFoundError, PermissionError, ProcessLookupError, OSError, ValueError):
            # Process exited between listing /proc and opening status; skip safely.
            continue
    load_1m = None
    load_5m = None
    try:
        # portable-ok: Linux-only metrics; Windows uses _collect_process_metrics_windows
        load_avg = os.getloadavg()
        load_1m = round(float(load_avg[0]), 2)
        load_5m = round(float(load_avg[1]), 2)
    except (AttributeError, OSError):
        try:
            # portable-ok: Linux-only metrics; Windows uses _collect_process_metrics_windows
            with open("/proc/loadavg", "r", encoding="utf-8") as f:
                parts = f.read().strip().split()
                if len(parts) >= 2:
                    load_1m = round(float(parts[0]), 2)
                    load_5m = round(float(parts[1]), 2)
        except Exception:
            load_1m = None
            load_5m = None
    return {
        "process_count": process_count,
        "memory_rss_mb": round(total_rss_kb / 1024.0, 2),
        "load_1m": load_1m,
        "load_5m": load_5m,
    }


def _collect_process_metrics_windows() -> dict:
    """
    Collect process/memory metrics on Windows.

    Memory is read via the Win32 GetProcessMemoryInfo API (no subprocess
    overhead).  Process count includes the current process plus any direct
    child processes (job executors), counted from a Toolhelp process snapshot.
    Load average is not available on Windows and is reported as None.
    """
    import ctypes
    import ctypes.wintypes

    # --- RSS memory via GetProcessMemoryInfo ---
    memory_rss_mb = 0.0
    try:

        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.wintypes.DWORD),
                ("PageFaultCount", ctypes.wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        h_proc = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(h_proc, ctypes.byref(pmc), pmc.cb):
            memory_rss_mb = round(pmc.WorkingSetSize / (1024 * 1024), 2)
    except Exception:
        pass

    # --- Child process count via a Toolhelp snapshot (wmic is gone from current Windows releases) ---
    process_count = 1 + _count_child_processes_windows(os.getpid())

    return {
        "process_count": process_count,
        "memory_rss_mb": memory_rss_mb,
        "load_1m": None,
        "load_5m": None,
    }


def _count_child_processes_windows(parent_pid: int) -> int:
    """Number of live processes whose parent is ``parent_pid`` (0 if the snapshot fails)."""
    import ctypes
    import ctypes.wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.wintypes.DWORD),
            ("cntUsage", ctypes.wintypes.DWORD),
            ("th32ProcessID", ctypes.wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.wintypes.DWORD),
            ("cntThreads", ctypes.wintypes.DWORD),
            ("th32ParentProcessID", ctypes.wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    TH32CS_SNAPPROCESS = 0x00000002
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
    invalid = ctypes.wintypes.HANDLE(-1).value
    try:
        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snapshot or snapshot == invalid:
            return 0
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            count = 0
            ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while ok:
                if entry.th32ParentProcessID == parent_pid and entry.th32ProcessID != parent_pid:
                    count += 1
                ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
            return count
        finally:
            kernel32.CloseHandle(snapshot)
    except Exception:
        return 0


def _collect_process_metrics() -> dict:
    """Collect process/memory metrics, dispatching to the platform implementation."""
    if _IS_WINDOWS:
        return _collect_process_metrics_windows()
    return _collect_process_metrics_linux()


def _ensure_worker_registration(r, domain: str, worker_id: str, refresh_registration: Callable[[], None] | None = None) -> bool:
    if refresh_registration is None:
        return False
    worker_key = f"workers:{domain}:{worker_id}"
    if r.hexists(worker_key, "domain_token_hash"):
        return False
    try:
        refresh_registration()
    except Exception as exc:
        print(f"Worker registration refresh failed for {worker_id}: {exc}")
        return False
    return True


def start_heartbeat(
    worker_id: str,
    get_active_jobs: Callable[[], list],
    interval: float = 2.0,
    refresh_registration: Callable[[], None] | None = None,
) -> threading.Thread:
    r = get_redis()
    domain = get_domain()
    sample_interval = max(float(os.getenv("WORKER_METRICS_SAMPLE_SECONDS", "15")), interval)
    window_seconds = max(int(os.getenv("WORKER_METRICS_WINDOW_SECONDS", "1800")), 60)
    max_samples = max(int(window_seconds / sample_interval), 1)

    def _beat():
        last_sample_at = 0.0
        while True:
            try:
                now = time.time()
                r.zadd(f"worker_heartbeats:{domain}", {worker_id: now})
                _ensure_worker_registration(r, domain, worker_id, refresh_registration)
                # Keep current_running in sync with the number of active runs for UI accuracy
                active_runs = get_active_jobs()
                r.hset(f"workers:{domain}:{worker_id}", mapping={"current_running": len(active_runs)})
                # Heartbeat each running run's job_running hash (keyed by run id since 0.6)
                for run_id in active_runs:
                    r.hset(f"job_running:{domain}:{run_id}", mapping={"worker_id": worker_id, "heartbeat": now})

                if now - last_sample_at >= sample_interval:
                    try:
                        metrics = _collect_process_metrics()
                        metrics["ts"] = now
                        history_key = f"worker_metrics:{domain}:{worker_id}:history"
                        r.rpush(history_key, json.dumps(metrics))
                        r.ltrim(history_key, -max_samples, -1)
                        r.expire(history_key, max(window_seconds * 2, 3600))
                        r.hset(
                            f"workers:{domain}:{worker_id}",
                            mapping={
                                "process_count": metrics["process_count"],
                                "memory_rss_mb": metrics["memory_rss_mb"],
                                "load_1m": metrics["load_1m"] if metrics.get("load_1m") is not None else "",
                                "load_5m": metrics["load_5m"] if metrics.get("load_5m") is not None else "",
                                "metrics_ts": now,
                            },
                        )
                    except Exception:
                        # Metrics collection should never take down the heartbeat loop.
                        pass
                    last_sample_at = now
            except RedisError as exc:
                # Transient Redis/network errors must not terminate heartbeat.
                print(f"Heartbeat Redis error for {worker_id}: {exc}")
            # Runs regardless of Redis outcome above — proves the loop thread is alive.
            _touch_heartbeat_file()
            time.sleep(interval)

    t = threading.Thread(target=_beat, daemon=True)
    t.start()
    return t
