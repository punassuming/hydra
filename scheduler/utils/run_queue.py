"""The run queue: every run is a ``job_runs`` document before it is anything else.

Each trigger (a cron or interval tick, a manual run, a dependency, an artifact, a retry, a backfill date or a
failover requeue) creates a ``pending`` run document first, then pushes its **run id** onto Redis:

* ``job_queue:<domain>:pending`` -- a sorted set of run ids that are due now, scored by job priority;
* ``run_delayed:<domain>`` -- a sorted set of run ids that are not due yet (a retry waiting out its delay),
  scored by the epoch second they become due.

Mongo is the source of truth and Redis is the fast path. The scheduling loop claims a run with a
compare-and-set (``pending`` -> ``dispatched``), so a run can never be dispatched twice, and
``reconcile_domain`` puts back anything Redis lost: pending runs missing from both sets, and dispatched runs
that no worker holds. This is the same model the lite edition keeps in SQLite.

Before this module the pending set held job ids with a side hash (``job_enqueue_meta:<domain>:<job_id>``) of
dispatch metadata. Entries left in that shape by an older scheduler are turned into run documents when they are
popped (``adopt_legacy_entry``), so an upgrade needs no migration step.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Optional

from worker.utils.execution_mode import TRUSTED

from .logging import setup_logging

log = setup_logging("scheduler.run_queue")

PENDING = "pending"
DISPATCHED = "dispatched"
RUNNING = "running"
# A run in one of these states belongs to the job's current work: overlap checks look for them.
OPEN_STATES = (PENDING, DISPATCHED, RUNNING)
ACTIVE_STATES = (DISPATCHED, RUNNING)

DEFAULT_PRIORITY = 5.0


def pending_key(domain: str) -> str:
    return f"job_queue:{domain}:pending"


def delayed_key(domain: str) -> str:
    # Deliberately outside the job_queue:<domain>:* namespace: worker ACLs grant that pattern and the queue
    # views treat every other job_queue:<domain>:<x> key as a worker's dispatch list.
    return f"run_delayed:{domain}"


def legacy_meta_key(domain: str, job_id: str) -> str:
    return f"job_enqueue_meta:{domain}:{job_id}"


def new_run_id() -> str:
    return uuid.uuid4().hex


SCHEDULED_RUN_NAMESPACE = uuid.UUID("6d1c2f43-6a0e-4c43-9b1e-0f6a5d9a7c21")


def scheduled_run_id(owner_id: str, tick: Any) -> str:
    """The fixed run id for ``owner_id``'s schedule tick ``tick`` (a job or a pipeline).

    The schedule loop creates a tick's run before it moves ``next_run_at`` on. If it stops in between, the next pass
    plans the same tick again and gets the same id, so the run is made once (at-least-once without duplicates).
    """
    when = to_datetime(tick)
    stamp = when.astimezone(timezone.utc).isoformat() if when else str(tick)
    return uuid.uuid5(SCHEDULED_RUN_NAMESPACE, f"{owner_id}|{stamp}").hex


def to_datetime(value: Any) -> Optional[datetime]:
    """An aware UTC datetime from an epoch, a datetime or an ISO string (``None`` when it can't tell)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        try:
            return to_datetime(float(text))
        except ValueError:
            pass
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return to_datetime(datetime.fromisoformat(text))
        except ValueError:
            return None
    return None


def to_epoch(value: Any) -> Optional[float]:
    dt = to_datetime(value)
    return dt.timestamp() if dt else None


def job_priority(job: Optional[dict]) -> float:
    try:
        return float((job or {}).get("priority", DEFAULT_PRIORITY))
    except (TypeError, ValueError):
        return DEFAULT_PRIORITY


def run_params(job: Optional[dict], run: dict) -> Dict[str, str]:
    """The params a run is dispatched with: its own, plus the run dates of a scheduled or backfill run.

    ``HYDRA_SCHEDULED_TS`` is the tick the run belongs to (ISO 8601, UTC) and ``HYDRA_EXECUTION_DATE`` its date
    part, so a job can tell which period it is processing however late it runs. Params the run already carries
    (a backfill's ``HYDRA_EXECUTION_DATE``, or a value a user passed) win.
    """
    params: Dict[str, str] = {}
    scheduled = to_datetime(run.get("tick_ts"))
    if scheduled is not None:
        params["HYDRA_SCHEDULED_TS"] = scheduled.astimezone(timezone.utc).isoformat()
        params["HYDRA_EXECUTION_DATE"] = scheduled.astimezone(timezone.utc).date().isoformat()
    if run.get("execution_date"):
        params["HYDRA_EXECUTION_DATE"] = str(run["execution_date"])
    for key, value in (run.get("params") or {}).items():
        params[str(key)] = "" if value is None else str(value)
    return params


# ---------------------------------------------------------------------------
# Enqueue
# ---------------------------------------------------------------------------


def build_run_doc(
    job: dict,
    *,
    reason: str,
    domain: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    retry_attempt: int = 0,
    not_before: Any = None,
    tick_ts: Any = None,
    execution_date: Optional[str] = None,
    enqueued_ts: Any = None,
    run_id: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> dict:
    now = datetime.now(timezone.utc)
    doc = {
        "_id": run_id or new_run_id(),
        "job_id": job["_id"],
        "user": job.get("user", ""),
        "domain": domain or job.get("domain", "prod"),
        "execution_mode": job.get("execution_mode", TRUSTED),
        "status": PENDING,
        "priority": job_priority(job),
        "enqueued_ts": to_datetime(enqueued_ts) or now,
        "enqueue_reason": reason,
        "params": {str(k): "" if v is None else str(v) for k, v in (params or {}).items()},
        "retry_attempt": int(retry_attempt or 0),
        "not_before": to_datetime(not_before),
        # The schedule tick this run belongs to (cron/interval runs and their retries); shown as the run's
        # scheduled time and passed to the job as HYDRA_SCHEDULED_TS.
        "tick_ts": to_datetime(tick_ts),
        "scheduled_ts": to_datetime(tick_ts),
        "execution_date": execution_date,
        "no_worker_count": 0,
        "worker_id": None,
        "dispatched_ts": None,
        "start_ts": None,
        "end_ts": None,
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "completion_reason": None,
    }
    if extra:
        doc.update(extra)
    return doc


def push_run(r, domain: str, run_id: str, priority: float, not_before: Any = None) -> None:
    """Put a pending run on the due set, or on the delayed set while ``not_before`` is in the future."""
    due_at = to_epoch(not_before)
    if due_at is not None and due_at > time.time():
        r.zadd(delayed_key(domain), {run_id: due_at})
    else:
        r.zadd(pending_key(domain), {run_id: float(priority)})


def enqueue_run(r, db, job: dict, *, reason: str, **kwargs) -> str:
    """Create a pending run of ``job`` and queue it. Returns the run id.

    The document is written first: if Redis is unavailable the run still exists and ``reconcile_domain`` queues
    it later.
    """
    doc = build_run_doc(job, reason=reason, **kwargs)
    db.job_runs.insert_one(doc)
    domain = doc["domain"]
    try:
        r.sadd("hydra:domains", domain)
        push_run(r, domain, doc["_id"], doc["priority"], doc.get("not_before"))
    except Exception as exc:  # the reconcile loop will queue it
        log.warning("Run %s of job %s was recorded but not queued (%s); reconcile will queue it", doc["_id"], job["_id"], exc)
    return doc["_id"]


def open_run(db, job_id: str, states: Iterable[str] = OPEN_STATES, exclude: Optional[str] = None) -> Optional[dict]:
    """A run of ``job_id`` in one of ``states`` (other than ``exclude``), or ``None``."""
    query: Dict[str, Any] = {"job_id": job_id, "status": {"$in": list(states)}}
    if exclude:
        query["_id"] = {"$ne": exclude}
    return db.job_runs.find_one(query, {"_id": 1, "status": 1})


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def claim_run(db, run_id: str, worker_id: str) -> Optional[dict]:
    """Move a pending run to ``dispatched`` for ``worker_id``. ``None`` when someone else got it first."""
    from pymongo import ReturnDocument

    return db.job_runs.find_one_and_update(
        {"_id": run_id, "status": PENDING},
        {
            "$set": {
                "status": DISPATCHED,
                "worker_id": worker_id,
                "dispatched_ts": datetime.now(timezone.utc),
                "dispatch_generation": uuid.uuid4().hex,
            }
        },
        return_document=ReturnDocument.AFTER,
    )


def return_to_pending(r, db, run_id: str, reason: str, *, from_states: Iterable[str] = (DISPATCHED,)) -> bool:
    """Put a dispatched run that never started back on the queue. Returns True when it was moved."""
    from pymongo import ReturnDocument

    doc = db.job_runs.find_one_and_update(
        {"_id": run_id, "status": {"$in": list(from_states)}},
        {
            "$set": {"status": PENDING, "worker_id": None, "dispatched_ts": None, "requeue_reason": reason},
            "$unset": {"dispatch_generation": ""},
        },
        return_document=ReturnDocument.AFTER,
    )
    if not doc:
        return False
    push_run(r, doc.get("domain", "prod"), run_id, float(doc.get("priority", DEFAULT_PRIORITY)), doc.get("not_before"))
    return True


def requeue_envelope(r, db, domain: str, envelope: dict, reason: str) -> Optional[str]:
    """Return an envelope that a worker never started to the queue. Returns the run id it was queued as.

    An envelope from this scheduler carries its run id, so that run goes back to pending. An envelope written by
    an older scheduler has none, so a new run is made from it, keeping its params and retry attempt.
    """
    run_id = envelope.get("run_id")
    if run_id:
        if return_to_pending(r, db, run_id, reason):
            return run_id
        if db.job_runs.find_one({"_id": run_id}, {"_id": 1}):
            return None  # already started, finished or requeued
    job_id = envelope.get("job_id")
    job = db.job_definitions.find_one({"_id": job_id}) if job_id else None
    if not job:
        return None
    return enqueue_run(
        r,
        db,
        job,
        reason=reason,
        domain=domain,
        params=envelope.get("params") or {},
        retry_attempt=int(envelope.get("retry_attempt") or 0),
        enqueued_ts=envelope.get("enqueued_ts"),
        run_id=run_id or None,
    )


def adopt_legacy_entry(r, db, domain: str, job: dict) -> dict:
    """Turn a pending-set entry an older scheduler left (a job id plus its meta hash) into a pending run doc."""
    meta = r.hgetall(legacy_meta_key(domain, job["_id"])) or {}
    r.delete(legacy_meta_key(domain, job["_id"]))
    try:
        params = json.loads(meta["params"]) if meta.get("params") else {}
    except (TypeError, ValueError):
        params = {}
    doc = build_run_doc(
        job,
        reason=meta.get("reason") or "upgrade",
        domain=domain,
        params=params if isinstance(params, dict) else {},
        retry_attempt=int(meta.get("retry_attempt") or 0),
        enqueued_ts=meta.get("enqueued_ts"),
    )
    try:
        doc["no_worker_count"] = int(meta.get("no_worker_count") or 0)
    except (TypeError, ValueError):
        pass
    db.job_runs.insert_one(doc)
    return doc


def cancel_pending_runs(r, db, job_id: str, domain: str) -> int:
    """Drop the runs of a job that never reached a worker (used when the job is deleted)."""
    removed = 0
    for doc in db.job_runs.find({"job_id": job_id, "status": PENDING}, {"_id": 1}):
        run_id = doc["_id"]
        r.zrem(pending_key(domain), run_id)
        r.zrem(delayed_key(domain), run_id)
        removed += db.job_runs.delete_one({"_id": run_id, "status": PENDING}).deleted_count
    # An entry an older scheduler left in the job-id shape.
    r.zrem(pending_key(domain), job_id)
    r.delete(legacy_meta_key(domain, job_id))
    return removed


# ---------------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------------


def promote_due(r, db, domain: str, now: Optional[float] = None, limit: int = 500) -> int:
    """Move delayed runs whose time has come onto the due set."""
    now = time.time() if now is None else now
    moved = 0
    for run_id in r.zrangebyscore(delayed_key(domain), "-inf", now, start=0, num=limit) or []:
        if not r.zrem(delayed_key(domain), run_id):
            continue  # another scheduler moved it
        doc = db.job_runs.find_one({"_id": run_id}, {"status": 1, "priority": 1})
        if not doc or doc.get("status") != PENDING:
            continue
        r.zadd(pending_key(domain), {run_id: float(doc.get("priority", DEFAULT_PRIORITY))})
        moved += 1
    return moved


def _worker_holds(r, domain: str, worker_id: Optional[str], run_id: str, job_id: str) -> bool:
    """True when the worker has ``run_id`` in its dispatch list or is running it."""
    if not worker_id:
        return False
    # job_running is keyed by run id since 0.6 (by job id for older workers).
    if r.hget(f"job_running:{domain}:{run_id}", "run_id") == run_id:
        return True
    if r.hget(f"job_running:{domain}:{job_id}", "run_id") == run_id:
        return True
    for raw in r.lrange(f"job_queue:{domain}:{worker_id}", 0, -1) or []:
        try:
            if json.loads(raw).get("run_id") == run_id:
                return True
        except (TypeError, ValueError, AttributeError):
            continue
    return False


def reconcile_domain(
    r,
    db,
    domain: str,
    *,
    pending_stale_seconds: float = 60.0,
    dispatched_stale_seconds: float = 600.0,
    limit: int = 500,
) -> Dict[str, int]:
    """Make Redis agree with the run documents of one domain.

    * delayed runs that are now due move to the due set;
    * a pending run queued more than ``pending_stale_seconds`` ago that is in neither set is pushed again (Redis
      restarted without its data, or a scheduler died between writing the document and queueing it);
    * a run dispatched more than ``dispatched_stale_seconds`` ago that its worker neither holds in its list nor
      runs goes back to pending (the scheduler died between claiming and handing it over, or the worker's list
      was lost). The wait is long on purpose: a worker that took an envelope while at capacity holds it in memory
      until a slot frees, and returning it early would run it twice.
    """
    counts = {"promoted": promote_due(r, db, domain, limit=limit), "requeued": 0, "returned": 0}
    now = time.time()
    cutoff = datetime.fromtimestamp(now - pending_stale_seconds, tz=timezone.utc)

    for doc in db.job_runs.find(
        {"domain": domain, "status": PENDING, "enqueued_ts": {"$lt": cutoff}},
        {"_id": 1, "priority": 1, "not_before": 1},
    ).limit(limit):
        run_id = doc["_id"]
        if r.zscore(pending_key(domain), run_id) is not None or r.zscore(delayed_key(domain), run_id) is not None:
            continue
        push_run(r, domain, run_id, float(doc.get("priority", DEFAULT_PRIORITY)), doc.get("not_before"))
        counts["requeued"] += 1
        log.warning("Run %s was pending but not queued; queued it again", run_id)

    dispatched_cutoff = datetime.fromtimestamp(now - dispatched_stale_seconds, tz=timezone.utc)
    for doc in db.job_runs.find(
        {"domain": domain, "status": DISPATCHED, "dispatched_ts": {"$lt": dispatched_cutoff}},
        {"_id": 1, "job_id": 1, "worker_id": 1},
    ).limit(limit):
        run_id = doc["_id"]
        if _worker_holds(r, domain, doc.get("worker_id"), run_id, doc.get("job_id", "")):
            continue
        if return_to_pending(r, db, run_id, "dispatch_lost"):
            counts["returned"] += 1
            log.warning("Run %s was dispatched to %s but never started; queued it again", run_id, doc.get("worker_id"))
    return counts


# ---------------------------------------------------------------------------
# Queue views
# ---------------------------------------------------------------------------


def describe_members(r, db, domain: str, members: Iterable[str]) -> Dict[str, dict]:
    """What the API shows for each member of a domain's pending set, keyed by member.

    Each value has ``run_id`` (``None`` for an entry an older scheduler left), ``job_id``, ``enqueued_ts`` (an
    aware datetime or ``None``), ``reason``, ``no_worker_count``, ``tick_ts`` and ``not_before``.
    """
    members = list(members)
    runs = {doc["_id"]: doc for doc in db.job_runs.find({"_id": {"$in": members}})} if members else {}
    out: Dict[str, dict] = {}
    for member in members:
        run = runs.get(member)
        if run is not None:
            out[member] = {
                "run_id": member,
                "job_id": run.get("job_id"),
                "enqueued_ts": to_datetime(run.get("enqueued_ts")),
                "reason": run.get("enqueue_reason"),
                "no_worker_count": int(run.get("no_worker_count") or 0),
                "tick_ts": to_datetime(run.get("tick_ts")),
                "not_before": to_datetime(run.get("not_before")),
            }
            continue
        meta = r.hgetall(legacy_meta_key(domain, member)) or {}
        try:
            no_worker_count = int(meta.get("no_worker_count", 0))
        except (TypeError, ValueError):
            no_worker_count = 0
        out[member] = {
            "run_id": None,
            "job_id": member,
            "enqueued_ts": to_datetime(meta.get("enqueued_ts")),
            "reason": meta.get("reason"),
            "no_worker_count": no_worker_count,
            "tick_ts": None,
            "not_before": None,
        }
    return out
