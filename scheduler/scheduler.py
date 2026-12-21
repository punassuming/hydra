import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from hydra_common.execution_mode import SANDBOXED, TRUSTED

from . import metrics, pipelines
from .event_bus import event_bus
from .models.job_definition import ScheduleConfig
from .mongo_client import get_db
from .redis_client import get_redis
from .utils import run_queue
from .utils.affinity import normalize_affinity, passes_affinity
from .utils.auth import get_domain_token_hash
from .utils.encryption import decrypt_payload
from .utils.failover import failover_once
from .utils.logging import setup_logging
from .utils.run_logs import delete_output_older_than
from .utils.schedule import plan_ticks, select_ticks
from .utils.selectors import select_best_worker
from .utils.worker_event_identity import EXPECTED_WORKER_PROTOCOL_VERSION
from .utils.worker_ops import append_worker_op

log = setup_logging("scheduler")

# SQLAlchemy URL scheme mapping used when building a connection URI from credential fields.
_SQL_DIALECT_MAP = {
    "postgres": "postgresql",
    "mysql": "mysql+pymysql",
    "mssql": "mssql+pyodbc",
    "oracle": "oracle+cx_oracle",
    "mongodb": "mongodb",
}


def _json_ready(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _json_ready(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_ready(v) for v in value]
    return value


def _resolve_credential_refs(job: dict, db) -> dict:
    """If the job's executor or source uses credential_ref, resolve it.

    For SQL executors: resolves credential_ref to connection_uri.
    For HTTP executors: resolves credential_ref to Authorization header.
    For git sources: resolves credential_ref to a token injected into the source.

    This injects decrypted credentials into the job dict so the worker
    (which is Redis-only and has no access to MongoDB) can connect.
    The original job document in Mongo is never mutated.
    Credentials are domain-scoped: only credentials belonging to the
    same domain as the job are resolved.
    """
    job_domain = job.get("domain", "prod")

    # Resolve SQL executor credential_ref
    executor = job.get("executor") or {}
    if executor.get("type") == "sql":
        credential_ref = (executor.get("credential_ref") or "").strip()
        if credential_ref and not (executor.get("connection_uri") or "").strip():
            cred_doc = db.credentials.find_one({"name": credential_ref, "domain": job_domain})
            if not cred_doc:
                log.warning("credential_ref '%s' not found for job %s in domain %s", credential_ref, job.get("_id"), job_domain)
            else:
                try:
                    decrypted = decrypt_payload(cred_doc["encrypted_payload"])
                    # Build connection_uri from decrypted payload
                    resolved_uri = decrypted.get("connection_uri") or ""
                    if not resolved_uri and decrypted.get("host"):
                        dialect = executor.get("dialect", "postgres")
                        user = decrypted.get("username", "")
                        password = decrypted.get("password", "")
                        host = decrypted.get("host", "localhost")
                        port = decrypted.get("port", "")
                        database = decrypted.get("database") or executor.get("database", "")
                        auth = f"{user}:{password}@" if user else ""
                        port_part = f":{port}" if port else ""
                        db_part = f"/{database}" if database else ""
                        dialect_map = {
                            "postgres": "postgresql",
                            "mysql": "mysql+pymysql",
                            "mssql": "mssql+pyodbc",
                            "oracle": "oracle+cx_oracle",
                            "mongodb": "mongodb",
                        }
                        scheme = dialect_map.get(dialect, dialect)
                        resolved_uri = f"{scheme}://{auth}{host}{port_part}{db_part}"
                    if resolved_uri:
                        job = {**job, "executor": {**executor, "connection_uri": resolved_uri}}
                except Exception:
                    log.exception("Failed to decrypt credential '%s' for job %s", credential_ref, job.get("_id"))

    # Resolve HTTP executor credential_ref → inject Authorization header
    if executor.get("type") == "http":
        credential_ref = (executor.get("credential_ref") or "").strip()
        if credential_ref:
            cred_doc = db.credentials.find_one({"name": credential_ref, "domain": job_domain})
            if not cred_doc:
                log.warning(
                    "credential_ref '%s' not found for http job %s in domain %s", credential_ref, job.get("_id"), job_domain
                )
            else:
                try:
                    decrypted = decrypt_payload(cred_doc["encrypted_payload"])
                    # Support token (Bearer), api_key (X-API-Key), or username:password (Basic)
                    headers = dict(executor.get("headers") or {})
                    if decrypted.get("token"):
                        headers["Authorization"] = f"Bearer {decrypted['token']}"
                    elif decrypted.get("api_key"):
                        headers["X-API-Key"] = decrypted["api_key"]
                    elif decrypted.get("username") and decrypted.get("password"):
                        import base64

                        creds = base64.b64encode(f"{decrypted['username']}:{decrypted['password']}".encode()).decode()
                        headers["Authorization"] = f"Basic {creds}"
                    job = {**job, "executor": {**executor, "headers": headers}}
                except Exception:
                    log.exception("Failed to decrypt credential '%s' for http job %s", credential_ref, job.get("_id"))

    # Resolve source credential_ref (git PAT)
    source = job.get("source") or {}
    src_credential_ref = (source.get("credential_ref") or "").strip()
    if src_credential_ref and not source.get("token"):
        cred_doc = db.credentials.find_one({"name": src_credential_ref, "domain": job_domain})
        if not cred_doc:
            log.warning(
                "source credential_ref '%s' not found for job %s in domain %s", src_credential_ref, job.get("_id"), job_domain
            )
        else:
            try:
                decrypted = decrypt_payload(cred_doc["encrypted_payload"])
                token = decrypted.get("token") or decrypted.get("password") or ""
                if token:
                    job = {**job, "source": {**source, "token": token}}
            except Exception:
                log.exception("Failed to decrypt source credential '%s' for job %s", src_credential_ref, job.get("_id"))

    # Resolve sensor executor credential_ref
    # Sensor jobs are dispatched to workers like any other job; credentials
    # must be resolved here before the job envelope is pushed to Redis.
    if executor.get("type") == "sensor":
        credential_ref = (executor.get("credential_ref") or "").strip()
        if credential_ref:
            sensor_type = executor.get("sensor_type", "http")
            cred_doc = db.credentials.find_one({"name": credential_ref, "domain": job_domain})
            if not cred_doc:
                log.warning(
                    "sensor credential_ref '%s' not found for job %s in domain %s", credential_ref, job.get("_id"), job_domain
                )
            else:
                try:
                    decrypted = decrypt_payload(cred_doc["encrypted_payload"])
                    if sensor_type == "sql":
                        connection_uri = decrypted.get("connection_uri") or ""
                        if not connection_uri and decrypted.get("host"):
                            dialect = executor.get("dialect", "postgres")
                            user = decrypted.get("username", "")
                            password = decrypted.get("password", "")
                            host = decrypted.get("host", "localhost")
                            port = decrypted.get("port", "")
                            database = decrypted.get("database", "")
                            auth = f"{user}:{password}@" if user else ""
                            port_part = f":{port}" if port else ""
                            db_part = f"/{database}" if database else ""
                            scheme = _SQL_DIALECT_MAP.get(dialect, dialect)
                            connection_uri = f"{scheme}://{auth}{host}{port_part}{db_part}"
                        if connection_uri:
                            job = {**job, "executor": {**executor, "connection_uri": connection_uri}}
                    else:
                        headers = dict(executor.get("headers") or {})
                        if decrypted.get("token"):
                            headers["Authorization"] = f"Bearer {decrypted['token']}"
                        elif decrypted.get("api_key"):
                            headers["X-API-Key"] = decrypted["api_key"]
                        elif decrypted.get("username") and decrypted.get("password"):
                            import base64

                            creds = base64.b64encode(f"{decrypted['username']}:{decrypted['password']}".encode()).decode()
                            headers["Authorization"] = f"Basic {creds}"
                        job = {**job, "executor": {**executor, "headers": headers}}
                except Exception:
                    log.exception("Failed to decrypt sensor credential '%s' for job %s", credential_ref, job.get("_id"))

    return job


def list_online_workers(ttl_seconds: int, domain: str, respect_capacity: bool = True) -> List[Dict]:
    r = get_redis()
    workers: List[Dict] = []
    heartbeat_key = f"worker_heartbeats:{domain}"
    fresh_ids = r.zrangebyscore(heartbeat_key, time.time() - ttl_seconds, "+inf")
    if not fresh_ids:
        return workers
    expected_hash = get_domain_token_hash(domain)
    # Use the heartbeat index rather than scanning the Redis keyspace. Batch
    # metadata reads so Redis RTT is paid per batch rather than per worker.
    for start in range(0, len(fresh_ids), 200):
        ids = fresh_ids[start : start + 200]
        with r.pipeline(transaction=False) as batch:
            for worker_id in ids:
                batch.hgetall(f"workers:{domain}:{worker_id}")
                batch.llen(f"job_queue:{domain}:{worker_id}")
            records = batch.execute()
        for worker_id, data, queued in zip(ids, records[::2], records[1::2]):
            if not data or data.get("worker_protocol_version") != EXPECTED_WORKER_PROTOCOL_VERSION:
                continue
            worker_hash = data.get("domain_token_hash")
            if expected_hash and worker_hash != expected_hash:
                continue
            try:
                reported_running = max(0, int(data.get("current_running", 0)))
                capacity = max(1, int(data.get("max_concurrency", 1)))
            except (TypeError, ValueError):
                continue
            worker = {
                "worker_id": worker_id,
                "os": data.get("os", ""),
                "tags": (data.get("tags", "") or "").split(",") if data.get("tags") else [],
                "allowed_users": (data.get("allowed_users", "") or "").split(",") if data.get("allowed_users") else [],
                "max_concurrency": capacity,
                # Snapshot, not an atomic reservation: worker claims can race a
                # heartbeat, but inbox depth covers the common unclaimed gap.
                "current_running": reported_running + queued,
                "reported_running": reported_running,
                "queued": queued,
                "hostname": data.get("hostname", ""),
                "ip": data.get("ip", ""),
                "subnet": data.get("subnet", ""),
                "deployment_type": data.get("deployment_type", ""),
                "state": data.get("state", "online"),
                "capabilities": (data.get("capabilities", "") or "").split(",") if data.get("capabilities") else [],
            }
            # Only accept workers with available slots
            if worker["state"] != "online":
                continue
            if (not respect_capacity) or (worker["current_running"] < worker["max_concurrency"]):
                workers.append(worker)
    return workers


def _load_popped_run(r, db, domain: str, member: str):
    """The pending run behind a member popped from the due set, with its job: ``(run, job)`` or ``(None, None)``.

    A member is a run id. A job id left by a scheduler from before run documents is adopted as a new run.
    """
    run = db.job_runs.find_one({"_id": member})
    if run is None:
        job = db.job_definitions.find_one({"_id": member})
        if not job:
            log.error("Popped %s from the %s queue, which is neither a run nor a job; skipping", member, domain)
            return None, None
        return run_queue.adopt_legacy_entry(r, db, job.get("domain", domain), job), job
    if run.get("status") != run_queue.PENDING:
        # Claimed by another scheduler, started by a late worker, or cancelled: nothing to do.
        return None, None
    job = db.job_definitions.find_one({"_id": run.get("job_id")})
    if not job:
        log.error("Run %s belongs to job %s, which no longer exists; dropping it", member, run.get("job_id"))
        db.job_runs.delete_one({"_id": member, "status": run_queue.PENDING})
        return None, None
    return run, job


# A run that can't go out yet (no eligible worker, or overlap_policy=queue with another run active) waits this long,
# times its no-worker count and capped at the max, before it is tried again.
NO_WORKER_RETRY_SECONDS = float(os.getenv("SCHEDULER_NO_WORKER_RETRY_SECONDS", "1"))
NO_WORKER_RETRY_MAX_SECONDS = float(os.getenv("SCHEDULER_NO_WORKER_RETRY_MAX_SECONDS", "10"))


def _park(r, domain: str, run_id: str, delay: float) -> None:
    """Put a pending run that can't go out yet on the delayed set, so the scheduling loop moves on to other runs."""
    r.zadd(run_queue.delayed_key(domain), {run_id: time.time() + max(delay, 0.0)})


def _dispatch_domain_order(domains: set[str], last_domain: str | None) -> list[str]:
    """Rotate Redis BZPOPMAX key precedence after a successful pop."""
    ordered = sorted(domains or {"prod"})
    if last_domain not in ordered:
        return ordered
    next_index = ordered.index(last_domain) + 1
    return ordered[next_index:] + ordered[:next_index]


def scheduling_loop(stop_event: threading.Event):
    r = get_redis()
    db = get_db()
    ttl = int(os.getenv("SCHEDULER_HEARTBEAT_TTL", "10"))
    # After this many consecutive no-worker cycles for a single run, log a
    # starvation warning so operators know the job is blocked.
    starvation_warn_threshold = int(os.getenv("SCHEDULER_STARVATION_WARN_THRESHOLD", "5"))
    # Hard cap on how many bypass_concurrency jobs a single worker may carry
    # above its normal max_concurrency.  0 means no cap (default: no cap).
    bypass_max_extra = int(os.getenv("SCHEDULER_BYPASS_MAX_EXTRA", "0"))
    log.info("Scheduling loop started (heartbeat TTL=%ss)", ttl)
    last_domain = None
    while not stop_event.is_set():
        try:
            domains = _dispatch_domain_order(r.smembers("hydra:domains") or set(), last_domain)
            pending_keys = [run_queue.pending_key(d) for d in domains]
            popped = r.bzpopmax(pending_keys, timeout=2)
            if not popped:
                continue
            key, member, _score = popped
            domain = key.split(":")[1] if ":" in key else "prod"
            last_domain = domain
            run, job = _load_popped_run(r, db, domain, member)
            if run is None:
                continue
            run_id = run["_id"]
            job_id = job["_id"]
            domain = run.get("domain") or job.get("domain", domain)
            if run.get("execution_mode", TRUSTED) != job.get("execution_mode", TRUSTED):
                log.error("Refusing to dispatch run %s: execution mode changed after enqueue", run_id)
                continue
            bypass_concurrency = bool(job.get("bypass_concurrency", False))
            enqueue_reason = run.get("enqueue_reason")
            retry_attempt = int(run.get("retry_attempt") or 0)
            no_worker_count = int(run.get("no_worker_count") or 0)

            # overlap_policy=queue: wait while another run of this job is dispatched or executing (not a starvation
            # condition, so no_worker_count is untouched); the run goes back to the queue and is retried.
            if (job.get("schedule") or {}).get("overlap_policy") == "queue" and (
                run_queue.open_run(db, job_id, run_queue.ACTIVE_STATES, exclude=run_id) is not None
                or r.exists(f"job_running:{domain}:{job_id}")
            ):
                _park(r, domain, run_id, NO_WORKER_RETRY_SECONDS)
                continue

            # Sensor jobs are dispatched through the normal worker path.
            # Workers execute the sensor polling loop directly, keeping the
            # scheduler free from external workload polling.
            job = normalize_affinity(job)
            candidates = [
                w for w in list_online_workers(ttl, domain, respect_capacity=not bypass_concurrency) if passes_affinity(job, w)
            ]

            # bypass_concurrency guardrail: if a per-worker extra-bypass cap is
            # configured, exclude workers that already have too many bypass jobs
            # running above their normal capacity limit.
            if bypass_concurrency and bypass_max_extra > 0:
                filtered = []
                for w in candidates:
                    extra = max(0, int(w.get("current_running", 0)) - int(w.get("max_concurrency", 1)))
                    if extra < bypass_max_extra:
                        filtered.append(w)
                    else:
                        log.warning(
                            "Worker %s has %d bypass job(s) running (cap=%d); skipping for bypass job %s",
                            w["worker_id"],
                            extra,
                            bypass_max_extra,
                            job_id,
                        )
                candidates = filtered

            worker = select_best_worker(candidates)
            if not worker:
                # No worker matches; requeue and backoff.
                no_worker_count += 1
                if no_worker_count == starvation_warn_threshold:
                    log.warning(
                        "Job %s has been waiting for an eligible worker %d time(s) (starvation risk; bypass_concurrency=%s)",
                        job_id,
                        no_worker_count,
                        bypass_concurrency,
                    )
                elif no_worker_count > starvation_warn_threshold and no_worker_count % starvation_warn_threshold == 0:
                    log.warning(
                        "Job %s still waiting for eligible worker after %d attempt(s)",
                        job_id,
                        no_worker_count,
                    )
                else:
                    log.warning("No eligible worker for job %s; requeuing (no_worker_count=%d)", job_id, no_worker_count)
                db.job_runs.update_one(
                    {"_id": run_id, "status": run_queue.PENDING}, {"$set": {"no_worker_count": no_worker_count}}
                )
                # Park the run on the delayed set rather than the due set: among equal priorities the due set always
                # pops the highest id first, so a run put straight back would be popped again on every pass and
                # starve the runs behind it. The reconcile loop moves it back once its short wait is over.
                _park(r, domain, run_id, min(NO_WORKER_RETRY_SECONDS * no_worker_count, NO_WORKER_RETRY_MAX_SECONDS))
                event_bus.publish(
                    "job_pending",
                    {
                        "job_id": job_id,
                        "run_id": run_id,
                        "reason": "no_worker",
                        "domain": domain,
                        "no_worker_count": no_worker_count,
                    },
                )
                continue
            wid = worker["worker_id"]
            claimed = run_queue.claim_run(db, run_id, wid)
            if not claimed:
                log.info("Run %s of job %s was claimed elsewhere before dispatch; skipping", run_id, job_id)
                continue
            sandboxed = job.get("execution_mode") == SANDBOXED
            dispatched_job = job if sandboxed else _resolve_credential_refs(job, db)
            params = {} if sandboxed else run_queue.run_params(job, claimed)

            # Warn when dispatching a bypass_concurrency job to a worker that is
            # already at or above its normal concurrency limit.
            if bypass_concurrency:
                current = int(worker.get("current_running", 0))
                cap = int(worker.get("max_concurrency", 1))
                if current >= cap:
                    log.warning(
                        "Dispatching bypass_concurrency job %s to worker %s which is already at capacity "
                        "(%d/%d); this may overload the worker",
                        job_id,
                        wid,
                        current,
                        cap,
                    )

            envelope = {
                "run_id": run_id,
                "job_id": job_id,
                "domain": domain,
                "job": _json_ready(dispatched_job),
                "enqueued_ts": run_queue.to_epoch(claimed.get("enqueued_ts")) or time.time(),
                "dispatch_ts": time.time(),
                "dispatch_generation": claimed["dispatch_generation"],
                "enqueue_reason": enqueue_reason,
                "retry_attempt": retry_attempt,
                "params": params,
            }
            scheduled_epoch = run_queue.to_epoch(claimed.get("tick_ts"))
            if scheduled_epoch is not None:
                envelope["scheduled_ts"] = scheduled_epoch
            r.rpush(f"job_queue:{domain}:{wid}", json.dumps(envelope))
            append_worker_op(
                domain=domain,
                worker_id=wid,
                op_type="dispatch",
                message=f"Job {job_id} dispatched",
                details={
                    "job_id": job_id,
                    "run_id": run_id,
                    "bypass_concurrency": bypass_concurrency,
                    "enqueue_reason": enqueue_reason,
                    "no_worker_count": no_worker_count,
                },
            )
            event_bus.publish(
                "job_dispatched",
                {
                    "job_id": job_id,
                    "run_id": run_id,
                    "worker_id": wid,
                    "domain": domain,
                    "bypass_concurrency": bypass_concurrency,
                },
            )
            log.info("Dispatched run %s of job %s to worker %s (bypass_concurrency=%s)", run_id, job_id, wid, bypass_concurrency)
        except Exception as e:
            log.exception("Error in scheduling loop: %s", e)
            time.sleep(1)


def failover_loop(stop_event: threading.Event):
    ttl = int(os.getenv("SCHEDULER_HEARTBEAT_TTL", "10"))
    log.info("Failover loop started (TTL=%ss)", ttl)
    while not stop_event.is_set():
        try:
            failover_once(ttl)
        except Exception as e:
            log.exception("Error in failover loop: %s", e)
        time.sleep(2)


def _trigger_job(r, db, domain: str, job: dict, now: datetime) -> int:
    """Fire one due cron/interval job according to its misfire and overlap policies. Returns runs queued.

    The planner is shared with the lite edition (``plan_ticks``/``select_ticks``). Each selected tick becomes its
    own pending run carrying the tick as ``tick_ts``, so a ``catch_up`` backlog is queued in one pass and every
    run knows which period it is for (``HYDRA_SCHEDULED_TS`` / ``HYDRA_EXECUTION_DATE``).

    The tick's runs are made first, under a fixed id per tick (``run_queue.scheduled_run_id``), and only then is
    ``next_run_at`` moved on. A stop in between leaves ``next_run_at`` where it was, so the next pass plans the same
    ticks and finds their runs already made: no tick is lost and none runs twice.
    """
    schedule_doc = job.get("schedule") or {}
    next_run_at = schedule_doc.get("next_run_at")
    if not next_run_at:
        return 0
    schedule = ScheduleConfig.model_validate(schedule_doc)
    ticks, next_schedule = plan_ticks(schedule, now)
    run_ticks, dropped = select_ticks(schedule, ticks, now)
    if db.job_definitions.find_one({"_id": job["_id"], "schedule.next_run_at": next_run_at}, {"_id": 1}) is None:
        return 0  # another instance (or an edit) moved the schedule since this copy was read
    queued = 0
    for tick in run_ticks:
        run_id = run_queue.scheduled_run_id(job["_id"], tick)
        if db.job_runs.find_one({"_id": run_id}, {"_id": 1}) is not None:
            continue  # made by an earlier pass that stopped before moving next_run_at on
        if schedule.overlap_policy == "skip" and (
            run_queue.open_run(db, job["_id"]) is not None or r.exists(f"job_running:{domain}:{job['_id']}")
        ):
            log.info("Job %s: tick skipped by overlap_policy=skip (previous run still pending or running)", job["_id"])
            event_bus.publish("job_tick_skipped", {"job_id": job["_id"], "domain": domain, "reason": "overlap"})
            continue
        try:
            run_queue.enqueue_run(r, db, job, reason="schedule", domain=domain, tick_ts=tick, run_id=run_id)
        except DuplicateKeyError:  # another scheduler instance made it a moment ago
            continue
        queued += 1
        event_bus.publish(
            "job_scheduled",
            {
                "job_id": job["_id"],
                "run_id": run_id,
                "mode": schedule.mode,
                "scheduled_ts": run_queue.to_datetime(tick).isoformat() if run_queue.to_datetime(tick) else None,
                "next_run_at": next_schedule.next_run_at.isoformat() if next_schedule.next_run_at else None,
                "domain": domain,
            },
        )
    updated = db.job_definitions.find_one_and_update(
        {"_id": job["_id"], "schedule.next_run_at": next_run_at},
        {"$set": {"schedule": next_schedule.model_dump(by_alias=True)}},
        return_document=ReturnDocument.AFTER,
    )
    if updated and dropped:
        log.info(
            "Job %s: %d missed tick(s) dropped by misfire_policy=%s (%s .. %s)",
            job["_id"],
            len(dropped),
            schedule.misfire_policy,
            dropped[0].isoformat(),
            dropped[-1].isoformat(),
        )
    return queued


def _trigger_pipeline(r, db, pipeline: dict, now: datetime) -> int:
    """Create a pipeline run for each due tick of a scheduled pipeline (misfire policy as for jobs). Returns runs made.

    Overlap is the pipeline's ``max_active_runs``: a run beyond it waits as ``queued``. As for jobs, each tick's run
    is made first under a fixed id and ``next_run_at`` moves on afterwards, so a stop in between loses no tick.
    """
    schedule_doc = pipeline.get("schedule") or {}
    next_run_at = schedule_doc.get("next_run_at")
    if not next_run_at:
        return 0
    schedule = ScheduleConfig.model_validate(schedule_doc)
    ticks, next_schedule = plan_ticks(schedule, now)
    run_ticks, dropped = select_ticks(schedule, ticks, now)
    if db.pipelines.find_one({"_id": pipeline["_id"], "schedule.next_run_at": next_run_at}, {"_id": 1}) is None:
        return 0  # another instance (or an edit) moved the schedule since this copy was read
    made = 0
    for tick in run_ticks:
        run_id = run_queue.scheduled_run_id(pipeline["_id"], tick)
        if db.pipeline_runs.find_one({"_id": run_id}, {"_id": 1}) is not None:
            continue
        try:
            pipelines.create_pipeline_run(r, db, pipeline, trigger="schedule", tick_ts=tick, run_id=run_id)
        except DuplicateKeyError:
            continue
        made += 1
    updated = db.pipelines.find_one_and_update(
        {"_id": pipeline["_id"], "schedule.next_run_at": next_run_at},
        {"$set": {"schedule": next_schedule.model_dump(by_alias=True)}},
        return_document=ReturnDocument.AFTER,
    )
    if updated and dropped:
        log.info(
            "Pipeline %s: %d missed tick(s) dropped by misfire_policy=%s", pipeline["_id"], len(dropped), schedule.misfire_policy
        )
    return made


def schedule_trigger_loop(stop_event: threading.Event):
    r = get_redis()
    db = get_db()
    log.info("Schedule trigger loop started")
    while not stop_event.is_set():
        try:
            now = datetime.now(timezone.utc)
            domains = list(r.smembers("hydra:domains") or []) or ["prod"]
            for domain in domains:
                due_jobs = db.job_definitions.find(
                    {
                        "domain": domain,
                        "schedule.mode": {"$in": ["cron", "interval"]},
                        "schedule.enabled": True,
                        "schedule.next_run_at": {"$ne": None, "$lte": now},
                    }
                ).limit(100)
                for job in due_jobs:
                    _trigger_job(r, db, domain, job, now)
                due_pipelines = db.pipelines.find(
                    {
                        "domain": domain,
                        "schedule.enabled": True,
                        "schedule.next_run_at": {"$ne": None, "$lte": now},
                    }
                ).limit(100)
                for pipeline in due_pipelines:
                    _trigger_pipeline(r, db, pipeline, now)
        except Exception as exc:
            log.exception("Error in schedule trigger loop: %s", exc)
            time.sleep(1)
        time.sleep(1)


def sla_monitoring_loop(stop_event: threading.Event):
    from .run_events import _fire_email_alert_async, _fire_webhooks_async

    db = get_db()
    log.info("SLA monitoring loop started")
    while not stop_event.is_set():
        try:
            now = datetime.now(timezone.utc)
            cursor = db.job_runs.find(
                {"status": "running", "sla_miss_alerted": {"$ne": True}},
                {"_id": 1, "job_id": 1, "domain": 1, "start_ts": 1},
            )
            for run_doc in cursor:
                run_id = run_doc.get("_id")
                job_id = run_doc.get("job_id")
                domain = run_doc.get("domain", "prod")
                start_ts = run_doc.get("start_ts")
                if not start_ts or not job_id:
                    continue
                if not isinstance(start_ts, datetime):
                    try:
                        start_ts = datetime.fromisoformat(str(start_ts))
                    except Exception:
                        continue
                elapsed = (now - start_ts).total_seconds()
                job_doc = db.job_definitions.find_one(
                    {"_id": job_id},
                    {
                        "sla_max_duration_seconds": 1,
                        "on_failure_webhooks": 1,
                        "on_failure_email_to": 1,
                        "on_failure_email_credential_ref": 1,
                    },
                )
                if not job_doc:
                    continue
                sla_seconds = job_doc.get("sla_max_duration_seconds")
                try:
                    sla_seconds = int(sla_seconds) if sla_seconds is not None else 0
                except (TypeError, ValueError):
                    continue
                if sla_seconds <= 0:
                    continue
                if elapsed > sla_seconds:
                    result = db.job_runs.update_one(
                        {"_id": run_id, "sla_miss_alerted": {"$ne": True}},
                        {"$set": {"sla_miss_alerted": True}},
                    )
                    if result.modified_count == 0:
                        continue
                    metrics.record_sla_miss(domain, r=get_redis())
                    log.warning(
                        "SLA missed for job %s run %s (%.1fs > %ss); firing alerts",
                        job_id,
                        run_id,
                        elapsed,
                        sla_seconds,
                    )
                    alert_message = (
                        f"SLA Warning: Job exceeded expected duration of {sla_seconds} seconds (running for {elapsed:.1f}s)"
                    )
                    webhooks = job_doc.get("on_failure_webhooks") or []
                    _fire_webhooks_async(webhooks, job_id, run_id, alert_message)
                    email_to = job_doc.get("on_failure_email_to") or []
                    email_cred_ref = str(job_doc.get("on_failure_email_credential_ref") or "").strip()
                    _fire_email_alert_async(db, domain, email_cred_ref, email_to, job_id, run_id, alert_message)
        except Exception as exc:
            log.exception("Error in SLA monitoring loop: %s", exc)
        time.sleep(30)


REDIS_ACL_RECONCILE_INTERVAL_SECONDS = int(os.getenv("SCHEDULER_ACL_RECONCILE_INTERVAL", "30"))


def _reconcile_domain_acls(db) -> int:
    """Re-apply every domain's persisted worker Redis ACL user. Returns the count reconciled."""
    from .utils.redis_acl import ensure_worker_acl_user

    reconciled = 0
    for doc in db.domains.find({}, {"domain": 1, "worker_redis_acl_password": 1}):
        domain = doc.get("domain")
        password = doc.get("worker_redis_acl_password")
        if not domain or not password:
            continue
        try:
            ensure_worker_acl_user(domain, password=password)
            reconciled += 1
        except Exception as exc:
            log.warning("Failed to reconcile Redis ACL user for domain %s: %s", domain, exc)
    return reconciled


def redis_acl_reconciliation_loop(stop_event: threading.Event):
    """Keeps Redis worker ACL users in sync with what's persisted in Mongo.

    ``ACL SETUSER`` is in-memory only (this deployment does not configure an
    aclfile), so a Redis restart wipes every worker ACL user. Previously
    those were only restored by ``ensure_domains_seeded()`` at scheduler
    *process* startup — fine when Redis and the scheduler restart together,
    but a Redis-only restart (crash, host reboot before the scheduler comes
    back, a k8s node evicting just the Redis pod) left worker auth broken
    with no self-healing until an operator noticed and either rotated ACLs
    manually or bounced the scheduler too. This loop closes that gap by
    periodically re-applying the same persisted ACL users; ``ensure_worker_acl_user``
    with an explicit password is idempotent, so this is a no-op when nothing
    has actually changed.
    """
    db = get_db()
    log.info("Redis ACL reconciliation loop started (interval=%ss)", REDIS_ACL_RECONCILE_INTERVAL_SECONDS)
    while not stop_event.is_set():
        try:
            _reconcile_domain_acls(db)
        except Exception as exc:
            log.exception("Error in Redis ACL reconciliation loop: %s", exc)
        stop_event.wait(REDIS_ACL_RECONCILE_INTERVAL_SECONDS)


MONGO_HEALTH_CHECK_INTERVAL_SECONDS = int(os.getenv("SCHEDULER_MONGO_HEALTH_CHECK_INTERVAL", "30"))


def _check_mongo_health(db) -> None:
    """Ping Mongo. Raises on failure; callers decide what to do about it."""
    db.command("ping")


def _reset_mongo_client() -> None:
    """Drop the cached Mongo client singleton so the next get_mongo_client()
    call rebuilds a fresh connection. pymongo already reconnects transparently
    on transient errors, so this matters mainly after a topology change
    (e.g. a replica-set failover) the driver's own pooling didn't pick up.
    """
    from . import mongo_client as mongo_client_module

    mongo_client_module._mongo_client = None


def mongo_health_check_loop(stop_event: threading.Event):
    """Periodically pings MongoDB and, on persistent failure, resets the
    client singleton so the next call gets a fresh connection instead of
    being stuck against a connection pool built for a topology that's gone.
    """
    log.info("MongoDB self-healing loop started (interval=%ss)", MONGO_HEALTH_CHECK_INTERVAL_SECONDS)
    while not stop_event.is_set():
        try:
            _check_mongo_health(get_db())
        except Exception as exc:
            log.exception("MongoDB health check failed, resetting client: %s", exc)
            _reset_mongo_client()
        stop_event.wait(MONGO_HEALTH_CHECK_INTERVAL_SECONDS)


# 0 (the default) disables purging entirely, so upgrading an existing
# deployment never starts silently deleting run history until an operator
# opts in by setting this explicitly.
RUN_RETENTION_DAYS = int(os.getenv("HYDRA_RUN_RETENTION_DAYS", "0"))
RUN_RETENTION_CHECK_INTERVAL_SECONDS = int(os.getenv("SCHEDULER_RUN_RETENTION_CHECK_INTERVAL", "3600"))


def _purge_old_runs(db, retention_days: int) -> int:
    """Delete job_runs older than retention_days. Returns the deleted count.
    A non-positive retention_days is treated as "disabled" (no-op, 0)."""
    if retention_days <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    result = db.job_runs.delete_many({"start_ts": {"$lt": cutoff}})
    # Full output kept outside run documents (utils/run_logs.py) ages out with them.
    delete_output_older_than(db, cutoff)
    # Finished pipeline runs age out the same way (a run still in progress is kept whatever its age).
    db.pipeline_runs.delete_many({"finished_ts": {"$ne": None, "$lt": cutoff}})
    return result.deleted_count


def run_retention_loop(stop_event: threading.Event):
    """Periodically purges job_runs older than HYDRA_RUN_RETENTION_DAYS.

    Disabled by default (RUN_RETENTION_DAYS == 0) so upgrading an existing
    deployment doesn't start losing history without an explicit opt-in.
    """
    db = get_db()
    if RUN_RETENTION_DAYS > 0:
        log.info(
            "Run retention loop started (retention=%sd, interval=%ss)",
            RUN_RETENTION_DAYS,
            RUN_RETENTION_CHECK_INTERVAL_SECONDS,
        )
    while not stop_event.is_set():
        try:
            deleted = _purge_old_runs(db, RUN_RETENTION_DAYS)
            if deleted:
                log.info("Run retention: purged %s job_runs older than %sd", deleted, RUN_RETENTION_DAYS)
        except Exception as exc:
            log.exception("Error in run retention loop: %s", exc)
        stop_event.wait(RUN_RETENTION_CHECK_INTERVAL_SECONDS)


def timeout_enforcement_loop(stop_event: threading.Event):
    r = get_redis()
    db = get_db()
    log.info("Timeout enforcement loop started")
    while not stop_event.is_set():
        try:
            now = time.time()
            domains = list(r.smembers("hydra:domains") or []) or ["prod"]
            for domain in domains:
                for key in r.scan_iter(f"job_running:{domain}:*"):
                    data = r.hgetall(key) or {}
                    # Keyed by run id with the job id as a field since 0.6; older workers key it by job id.
                    job_id = data.get("job_id") or key.split(":")[-1]
                    run_id = data.get("run_id")
                    if not run_id:
                        continue
                    # `heartbeat` is overwritten by the worker every ~2s, so it only
                    # reflects the run's start for workers that predate started_ts
                    # (and then this check is effectively a no-op, as before).
                    started_ts = float(data.get("started_ts") or data.get("heartbeat", now))
                    elapsed = now - started_ts
                    job_doc = db.job_definitions.find_one({"_id": job_id}, {"timeout": 1})
                    if not job_doc:
                        continue
                    job_timeout = int(job_doc.get("timeout", 0))
                    if job_timeout > 0 and elapsed > job_timeout:
                        log.warning(
                            "Timeout exceeded for job %s run %s (%.1fs > %ss); sending kill signal",
                            job_id,
                            run_id,
                            elapsed,
                            job_timeout,
                        )
                        r.publish(f"job_kill:{domain}", run_id)
        except Exception as exc:
            log.exception("Error in timeout enforcement loop: %s", exc)
        time.sleep(5)


def _adopt_legacy_backfill(r, db, domain: str, limit: int = 1000) -> int:
    """Turn items an older scheduler left on ``backfill_queue:<domain>`` into pending backfill runs."""
    adopted = 0
    key = f"backfill_queue:{domain}"
    for _ in range(limit):
        raw = r.lpop(key)
        if raw is None:
            break
        try:
            item = json.loads(raw)
        except (TypeError, ValueError):
            log.warning("Dropping a backfill item that is not JSON: %r", raw)
            continue
        job = db.job_definitions.find_one({"_id": item.get("job_id")}) if item.get("job_id") else None
        if not job or not item.get("execution_date"):
            continue
        run_queue.enqueue_run(
            r,
            db,
            job,
            reason="backfill",
            domain=job.get("domain", domain),
            params={"HYDRA_IS_BACKFILL": "true"},
            execution_date=str(item["execution_date"]),
        )
        adopted += 1
    return adopted


def run_reconcile_loop(stop_event: threading.Event):
    """Keep Redis in step with the run documents (see ``run_queue.reconcile_domain``).

    Each pass moves retries whose delay is over onto the due queue, re-queues pending runs Redis lost, returns
    dispatched runs no worker holds to pending, and adopts backfill items an older scheduler left behind. Every
    ``HYDRA_RECONCILE_PIPELINE_SECONDS`` it also brings the running pipeline runs up to date.
    """
    r = get_redis()
    db = get_db()
    interval = float(os.getenv("HYDRA_RECONCILE_INTERVAL_SECONDS", "2"))
    pending_stale = float(os.getenv("HYDRA_RECONCILE_PENDING_SECONDS", "60"))
    dispatched_stale = float(os.getenv("HYDRA_RECONCILE_DISPATCHED_SECONDS", "600"))
    # Pipeline runs move forward on run events; this pass only catches what slipped through.
    pipeline_interval = float(os.getenv("HYDRA_RECONCILE_PIPELINE_SECONDS", "15"))
    last_pipeline_pass = 0.0
    log.info(
        "Run reconcile loop started (every %.0fs; pending after %.0fs, dispatched after %.0fs)",
        interval,
        pending_stale,
        dispatched_stale,
    )
    while not stop_event.is_set():
        try:
            domains = list(r.smembers("hydra:domains") or []) or ["prod"]
            for domain in domains:
                _adopt_legacy_backfill(r, db, domain)
                run_queue.reconcile_domain(
                    r,
                    db,
                    domain,
                    pending_stale_seconds=pending_stale,
                    dispatched_stale_seconds=dispatched_stale,
                )
            now = time.monotonic()
            if now - last_pipeline_pass >= pipeline_interval:
                last_pipeline_pass = now
                pipelines.reconcile(r, db)
        except Exception as exc:
            log.exception("Error in run reconcile loop: %s", exc)
        stop_event.wait(interval)
