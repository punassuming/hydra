import os
import re
from typing import Dict, List, Optional, Tuple

# The line a worker puts in place of the middle of a long output (worker/utils/os_exec.py HeadTailBuffer and the Go
# worker). Output checks must not match the worker's own words, nor text that only spans the cut.
_OMISSION_LINE = re.compile(
    r"\n\[hydra\] \.\.\. \d+ (?:characters|bytes) omitted by the worker \(HYDRA_MAX_LOG_BYTES\) \.\.\.\n"
)


class StreamMatcher:
    """Notes which of some strings appear in a stream fed to it in pieces, however the pieces split them.

    The worker keeps only the head and tail of a long output, so the output-based completion checks look at the
    stream as it goes by instead: a string counts as seen if it appeared anywhere in the full output.
    """

    def __init__(self, needles):
        self.needles = [str(n) for n in (needles or []) if n]
        self.seen: set = set()
        self._keep = max((len(n) for n in self.needles), default=1) - 1
        self._carry = ""

    def feed(self, text: str) -> None:
        if not text or not self.needles or len(self.seen) == len(self.needles):
            return
        window = self._carry + text
        for needle in self.needles:
            if needle not in self.seen and needle in window:
                self.seen.add(needle)
        self._carry = window[-self._keep :] if self._keep else ""


def _matchers_for(criteria: Dict) -> Dict[str, StreamMatcher]:
    return {
        "stdout": StreamMatcher((criteria.get("stdout_contains") or []) + (criteria.get("stdout_not_contains") or [])),
        "stderr": StreamMatcher((criteria.get("stderr_contains") or []) + (criteria.get("stderr_not_contains") or [])),
    }


def completion_matchers(job: Dict) -> Dict[str, StreamMatcher]:
    """Fresh stream matchers for a job's stdout/stderr completion checks (one set per attempt)."""
    return _matchers_for(job.get("completion") or {})


def _kept_parts(text: str) -> List[str]:
    """The pieces of the command's own output in ``text``, without the worker's omission line between them."""
    return _OMISSION_LINE.split(text or "")


def _found(token: str, text: str, seen: Optional[set]) -> bool:
    return any(token in part for part in _kept_parts(text)) or (seen is not None and token in seen)


def _contains_all(text: str, needles: list, seen: Optional[set] = None) -> Tuple[bool, str]:
    for token in needles:
        if not _found(token, text, seen):
            return False, f"missing '{token}'"
    return True, "ok"


def _contains_none(text: str, needles: list, seen: Optional[set] = None) -> Tuple[bool, str]:
    for token in needles:
        if token and _found(token, text, seen):
            return False, f"found forbidden '{token}'"
    return True, "ok"


def evaluate_completion(
    job: Dict, rc: int, stdout: str, stderr: str, matchers: Optional[Dict[str, StreamMatcher]] = None
) -> Tuple[bool, str]:
    """Check exit code and output criteria. ``matchers`` (from :func:`completion_matchers`, fed with the streamed
    output) let the output checks see text that the kept head and tail of a long output no longer hold."""
    criteria = job.get("completion") or {}
    exit_codes = criteria.get("exit_codes") or [0]
    stdout_contains = criteria.get("stdout_contains") or []
    stdout_not_contains = criteria.get("stdout_not_contains") or []
    stderr_contains = criteria.get("stderr_contains") or []
    stderr_not_contains = criteria.get("stderr_not_contains") or []
    seen_out = matchers["stdout"].seen if matchers else None
    seen_err = matchers["stderr"].seen if matchers else None

    if exit_codes and rc not in exit_codes:
        return False, f"exit code {rc} not in {exit_codes}"

    success, reason = _contains_all(stdout, stdout_contains, seen_out)
    if not success:
        return False, f"stdout {reason}"

    success, reason = _contains_none(stdout, stdout_not_contains, seen_out)
    if not success:
        return False, f"stdout {reason}"

    success, reason = _contains_all(stderr, stderr_contains, seen_err)
    if not success:
        return False, f"stderr {reason}"

    success, reason = _contains_none(stderr, stderr_not_contains, seen_err)
    if not success:
        return False, f"stderr {reason}"

    return True, "criteria satisfied"


def evaluate_file_criteria(job: Dict, run_start_time: float) -> Tuple[bool, str]:
    """Check file-based completion criteria after job execution.

    Args:
        job: The job definition dict.
        run_start_time: The job's actual start time as a UTC Unix timestamp (float).

    Returns:
        (success, reason) tuple. success is False if any file check fails.
    """
    criteria = job.get("completion") or {}
    require_exists = criteria.get("require_file_exists") or []
    require_updated = criteria.get("require_file_updated_since_start") or []

    for path in require_exists:
        if not os.path.exists(path):
            return False, f"required file does not exist: {path}"

    for path in require_updated:
        try:
            stat = os.stat(path)
        except OSError:
            return False, f"required file does not exist: {path}"
        if stat.st_mtime < run_start_time:
            return False, f"required file was not updated since job start: {path}"

    return True, "file criteria satisfied"
