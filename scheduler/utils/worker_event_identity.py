"""Bind a Redis worker event to its current, scheduler-owned dispatch."""

from collections.abc import Mapping
from typing import Any

from hydra_common.execution_mode import SANDBOXED

from ..models.job_run import TERMINAL_STATES

EXPECTED_WORKER_PROTOCOL_VERSION = "1.2"

_EVENT_STATES = {
    "run_start": {"dispatched", "running"},
    "run_end": {"dispatched", "running"} | TERMINAL_STATES,
    "artifact_emitted": {"dispatched", "running"},
}
_ID_FIELDS = ("run_id", "job_id", "worker_id", "domain", "dispatch_generation")


class InvalidWorkerEvent(ValueError):
    """A malformed, stale, or out-of-scope worker event; retrying cannot help."""


def validate_worker_event(db, queue_domain: str, payload: Any) -> dict[str, str]:
    """Return exact identity predicates suitable for a Mongo compare-and-set.

    The queue is the Redis ACL boundary. No event can create a run: a scheduler
    dispatch must already exist, match all identities, and be in an allowed
    state. A repeated terminal event can still finish durable follow-ups.
    """
    if not isinstance(payload, Mapping):
        raise InvalidWorkerEvent("event is not an object")
    event_type = payload.get("type")
    if not isinstance(event_type, str) or event_type not in _EVENT_STATES:
        raise InvalidWorkerEvent("unsupported worker event")
    for field in _ID_FIELDS:
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise InvalidWorkerEvent("invalid dispatch identity")
    if payload["domain"] != queue_domain:
        raise InvalidWorkerEvent("event domain does not match queue")
    if event_type == "run_end":
        status = payload.get("status")
        if not isinstance(status, str) or status not in TERMINAL_STATES:
            raise InvalidWorkerEvent("invalid completion status")
    identity = {field: payload[field] for field in _ID_FIELDS if field != "run_id"}
    identity["_id"] = payload["run_id"]
    assignment = db.job_runs.find_one(identity, {"status": 1, "execution_mode": 1})
    if not assignment or assignment.get("status") not in _EVENT_STATES[event_type]:
        raise InvalidWorkerEvent("no matching dispatch for event")
    if event_type == "artifact_emitted" and assignment.get("execution_mode") == SANDBOXED:
        raise InvalidWorkerEvent("sandboxed jobs cannot publish artifact events")
    return identity
