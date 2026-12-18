"""Tie worker processes to the daemon's life on Windows (a Job Object with "kill on close").

On Windows nothing kills a process's children when it dies. A service stop or a Task Scheduler "end" kills the
daemon outright, and its worker processes, and the job processes they started, kept running with no daemon: the
next start then marked those runs lost and retried them while the first copies were still running. Every worker is
put in one Job Object that the daemon holds open; when the daemon exits, however it exits, Windows closes the handle
and ends every process in the job, including the processes the workers started (children join their parent's job).

POSIX needs none of this (systemd stops the whole cgroup; workers also exit once the daemon is unreachable).
"""

from __future__ import annotations

import logging
import subprocess
import sys
from typing import Optional

log = logging.getLogger("hydra_lite.winjob")

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class KillOnCloseJob:
    """A Job Object; processes assigned to it end when the last handle to it closes."""

    def __init__(self) -> None:
        self._handle: Optional[int] = None
        if sys.platform != "win32":
            return
        try:
            self._handle = self._create()
        except Exception:  # never let this stop the daemon; it only loses the orphan protection
            log.warning("could not create a Windows job object; worker processes will not end with the daemon", exc_info=True)
            self._handle = None

    @staticmethod
    def _create() -> int:
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]  # fmt: skip

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC_LIMIT),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
        ):
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise ctypes.WinError(error)
        return handle

    @property
    def active(self) -> bool:
        return self._handle is not None

    def assign(self, proc: subprocess.Popen) -> bool:
        """Put ``proc`` in the job. Returns False (and logs) when that is not possible."""
        if self._handle is None:
            return False
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            if not kernel32.AssignProcessToJobObject(self._handle, int(proc._handle)):  # type: ignore[attr-defined]
                raise ctypes.WinError(ctypes.get_last_error())
            return True
        except Exception:
            log.warning("could not tie worker pid %s to the daemon's job object", proc.pid, exc_info=True)
            return False
