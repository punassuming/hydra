import json
import os
import time
from typing import List, Tuple

from ..event_bus import event_bus
from ..mongo_client import get_db
from ..redis_client import get_redis
from . import run_queue
from .logging import setup_logging
from .worker_ops import append_worker_op

log = setup_logging("scheduler.failover")


def find_offline_workers(ttl_seconds: int) -> List[Tuple[str, float]]:
    r = get_redis()
    now = time.time()
    offline = []
    # Get all workers with heartbeat older than TTL per domain
    for key in r.scan_iter("worker_heartbeats:*"):
        domain = key.split(":")[1]
        heartbeats = r.zrange(key, 0, -1, withscores=True)
        for worker_id, ts in heartbeats:
            age = now - ts
            if age > ttl_seconds:
                offline.append((f"{domain}:{worker_id}", age))
    return offline


DEFAULT_JOB_PRIORITY = 5


WORKER_OFFLINE_REASON = "worker offline (heartbeat expired)"


def _as_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# Workers keep at most this many recent output chunks in a run's history list
# (worker/worker.py and go-worker trim it with LTRIM -400 -1).
LOG_HISTORY_CHUNKS = 400


def recover_streamed_output(r, domain: str, run_id: str) -> dict:
    """Rebuild what a lost worker had streamed for ``run_id`` from its log history.

    Returns ``{"stdout": ..., "stderr": ...}``. The history only holds the most
    recent chunks, so when it is full a note says that earlier output was lost.
    """
    output = {"stdout": "", "stderr": ""}
    if not run_id:
        return output
    try:
        raw = r.lrange(f"log_stream:{domain}:{run_id}:history", 0, -1) or []
    except Exception as exc:
        log.warning("Could not read the log history of run %s: %s", run_id, exc)
        return output
    parts: dict = {"stdout": [], "stderr": []}
    for item in raw:
        try:
            chunk = json.loads(item)
        except (TypeError, ValueError):
            continue
        stream = chunk.get("stream") if isinstance(chunk, dict) else None
        if stream in parts:
            parts[stream].append(str(chunk.get("text") or ""))
    output = {stream: "".join(texts) for stream, texts in parts.items()}
    if len(raw) >= LOG_HISTORY_CHUNKS:
        note = (
            f"[hydra] the worker was lost before this run finished; only its last {len(raw)} "
            "output chunks were kept, so earlier output is missing.\n"
        )
        output["stderr"] = note + output["stderr"]
    return output


def worker_offline_run_end(domain: str, worker_id: str, job_id: str, running_info: dict, output: dict | None = None) -> dict:
    """A failed ``run_end`` event for a run whose worker died before reporting.

    Pushed onto ``run_events:<domain>`` so the normal run-event path records
    the failure and applies the job's retry policy. ``output`` is whatever the
    worker had streamed before it died (see ``recover_streamed_output``).
    """
    try:
        retry_attempt = int(running_info.get("retry_attempt") or 0)
    except (TypeError, ValueError):
        retry_attempt = 0
    output = output or {}
    return {
        "type": "run_end",
        "run_id": running_info.get("run_id"),
        "job_id": job_id,
        "user": running_info.get("user", ""),
        "domain": domain,
        "worker_id": worker_id,
        "dispatch_generation": running_info.get("dispatch_generation"),
        "status": "failed",
        "returncode": None,
        "stdout": output.get("stdout", ""),
        "stderr": output.get("stderr", ""),
        "completion_reason": WORKER_OFFLINE_REASON,
        "end_ts": time.time(),
        "start_ts": _as_float(running_info.get("started_ts")),
        "retry_attempt": retry_attempt,
        "failover": True,
    }


def _requeue_unstarted(r, db, domain: str, worker_id: str, job_id: str) -> None:
    """Return the dispatched runs of ``job_id`` on a lost worker to pending (or queue a new run, for a worker
    that took its envelope from an older scheduler and so has no run record)."""
    returned = 0
    for doc in db.job_runs.find(
        {"job_id": job_id, "worker_id": worker_id, "status": run_queue.DISPATCHED},
        {"_id": 1},
    ):
        if run_queue.return_to_pending(r, db, doc["_id"], "failover_requeue"):
            returned += 1
    if returned:
        return
    job = db.job_definitions.find_one({"_id": job_id})
    if job:
        run_queue.enqueue_run(r, db, job, reason="failover_requeue", domain=domain)


def requeue_jobs_for_worker(domain_and_worker: str):
    """Recover all in-flight work from an offline worker.

    Two categories of jobs need recovery:

    1. **Running jobs** – recorded in ``worker_running_set:<domain>:<worker_id>``.
       A job that had started (its ``job_running`` marker carries a ``run_id``)
       is finished with a synthetic failed ``run_end`` event, so the run-event
       loop records it and applies the job's own retry policy (``max_retries``)
       exactly as for any other failure: it runs again only if retries remain,
       and a final failure fires the job's alerts. A job with no ``run_id`` never
       started and goes straight back to the pending queue.

    2. **Dispatched-but-not-started jobs** – sitting in the per-worker queue
       ``job_queue:<domain>:<worker_id>`` after the scheduler pushed them but before
       the worker's BLPOP consumed them.  Without this drain, those envelopes are
       silently lost when the worker dies.  Their runs go back to pending with their
       params; so does any other run still dispatched to the worker (one it took
       while at capacity and held in memory).
    """
    r = get_redis()
    db = get_db()
    domain, worker_id = domain_and_worker.split(":", 1)
    set_key = f"worker_running_set:{domain}:{worker_id}"
    # Members are run ids since 0.6 (two runs of one job each have their own), job ids for older workers. The
    # job_running hash under the member says which: a run-keyed one carries job_id.
    members = r.smembers(set_key) or []
    if members:
        log.warning("Recovering %d running run(s) from offline worker %s", len(members), worker_id)
        append_worker_op(
            domain=domain,
            worker_id=worker_id,
            op_type="failover",
            message=f"Worker heartbeat expired; recovering {len(members)} running run(s)",
            details={"requeued_jobs": list(members)},
        )
    completing_runs = set()
    for member in members:
        running_info = r.hgetall(f"job_running:{domain}:{member}") or {}
        run_id = running_info.get("run_id")
        job_id = running_info.get("job_id") or member
        marker_key = f"job_running:{domain}:{member}"
        if run_id:
            # The scheduler created this assignment. Bind the synthetic event to
            # its generation rather than bypassing ordinary worker-event checks.
            assignment = db.job_runs.find_one(
                {"_id": run_id, "domain": domain, "job_id": job_id, "worker_id": worker_id,
                 "status": {"$in": [run_queue.DISPATCHED, "running"]}},
                {"dispatch_generation": 1},
            )
            generation = (assignment or {}).get("dispatch_generation")
            marker_generation = running_info.get("dispatch_generation")
            matched = isinstance(generation, str) and bool(generation) and marker_generation in (None, "", generation)
            if matched:
                output = recover_streamed_output(r, domain, run_id)
                event = worker_offline_run_end(
                    domain, worker_id, job_id, {**running_info, "dispatch_generation": generation}, output,
                )
                r.rpush(f"run_events:{domain}", json.dumps(event))
                completing_runs.add(run_id)
            # Retain recovery metadata until the enqueue succeeds.
            r.delete(marker_key)
            r.srem(set_key, member)
            if matched:
                event_bus.publish("job_run_lost", {"job_id": job_id, "run_id": run_id, "worker_id": worker_id, "domain": domain})
            continue
        r.delete(marker_key)
        # Never started: its run goes back to the pending queue. A member that is a run id of this worker is
        # returned directly; anything else is an older worker's job id.
        run_doc = db.job_runs.find_one({"_id": member, "worker_id": worker_id}, {"_id": 1, "job_id": 1})
        if run_doc is not None:
            run_queue.return_to_pending(r, db, member, "failover_requeue")
            job_id = run_doc.get("job_id") or job_id
        else:
            _requeue_unstarted(r, db, domain, worker_id, job_id)
        r.srem(set_key, member)
        event_bus.publish("job_requeued", {"job_id": job_id, "worker_id": worker_id, "domain": domain})

    # Drain the per-worker dispatch queue: recover envelopes that were pushed by
    # the scheduler but never consumed by the worker (dispatched-but-not-started).
    queue_key = f"job_queue:{domain}:{worker_id}"
    queued_items = r.lrange(queue_key, 0, -1) or []
    drained_count = 0
    dead_letter_key = f"{queue_key}:dead_letter"
    for raw in queued_items:
        try:
            envelope = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            log.error("Malformed envelope moved to %s during failover: %r", dead_letter_key, raw)
            r.rpush(dead_letter_key, raw)
            r.expire(dead_letter_key, 7 * 24 * 3600)
            continue
        job_id = envelope.get("job_id")
        if not job_id and not envelope.get("run_id"):
            log.error("Envelope without job_id moved to %s during failover: %r", dead_letter_key, raw)
            r.rpush(dead_letter_key, raw)
            r.expire(dead_letter_key, 7 * 24 * 3600)
            continue
        if envelope.get("run_id") in completing_runs:
            continue
        run_queue.requeue_envelope(r, db, domain, envelope, "failover_requeue")
        drained_count += 1
        event_bus.publish("job_requeued", {"job_id": job_id, "worker_id": worker_id, "domain": domain})
    # A worker can take an envelope while at capacity and hold it in memory until a slot frees; those runs are
    # in neither place above. Anything still dispatched to the lost worker goes back to pending.
    for doc in db.job_runs.find({"worker_id": worker_id, "domain": domain, "status": run_queue.DISPATCHED}, {"_id": 1}):
        if doc["_id"] in completing_runs:
            continue
        if run_queue.return_to_pending(r, db, doc["_id"], "failover_requeue"):
            drained_count += 1
    if drained_count:
        log.warning(
            "Drained %d dispatched-but-not-started envelope(s) from offline worker %s queue",
            drained_count,
            worker_id,
        )
        append_worker_op(
            domain=domain,
            worker_id=worker_id,
            op_type="failover",
            message=f"Drained {drained_count} dispatched-but-not-started envelope(s) from worker queue",
            details={"drained_count": drained_count},
        )
    r.delete(queue_key)

    # Reset current_running counter to 0
    r.hset(f"workers:{domain}:{worker_id}", mapping={"current_running": 0, "status": "offline"})
    append_worker_op(
        domain=domain,
        worker_id=worker_id,
        op_type="connectivity",
        message="Worker marked offline by failover",
        details={"ttl_expired": True},
    )


def prune_stale_worker(domain_and_worker: str, age_seconds: float):
    r = get_redis()
    domain, worker_id = domain_and_worker.split(":", 1)
    # Keep operational timeline key for debugging; remove active registry/state keys.
    r.delete(
        f"workers:{domain}:{worker_id}",
        f"worker_running_set:{domain}:{worker_id}",
        f"worker_metrics:{domain}:{worker_id}:history",
    )
    r.zrem(f"worker_heartbeats:{domain}", worker_id)
    append_worker_op(
        domain=domain,
        worker_id=worker_id,
        op_type="prune",
        message="Pruned stale offline worker record",
        details={"offline_age_seconds": round(age_seconds, 1)},
    )
    log.info("Pruned stale worker record %s (offline %.1fs)", domain_and_worker, age_seconds)


def failover_once(ttl_seconds: int):
    r = get_redis()
    prune_after = max(ttl_seconds * 3, int(os.getenv("SCHEDULER_WORKER_OFFLINE_PRUNE_SECONDS", "1800")))
    handled_ttl = max(10, ttl_seconds * 2)
    offline_workers = find_offline_workers(ttl_seconds)
    for wid, age in offline_workers:
        domain, worker_id = wid.split(":", 1)
        running_key = f"worker_running_set:{domain}:{worker_id}"
        worker_queue_key = f"job_queue:{domain}:{worker_id}"

        if age >= prune_after and not (r.smembers(running_key) or []) and int(r.llen(worker_queue_key) or 0) == 0:
            prune_stale_worker(wid, age)
            continue

        marker_key = f"worker_failover_handled:{domain}:{worker_id}"
        # Avoid repeatedly re-processing the same offline worker every loop.
        first_seen = bool(r.set(marker_key, str(int(time.time())), nx=True, ex=handled_ttl))
        if first_seen:
            requeue_jobs_for_worker(wid)
