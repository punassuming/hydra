import json
import os
import threading
import time
import uuid
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Dict

from pymongo.errors import DuplicateKeyError

from worker.utils.execution_mode import SANDBOXED

from . import metrics, pipelines
from .models.job_run import TERMINAL_STATES
from .mongo_client import get_db
from .redis_client import get_redis
from .utils import run_queue
from .utils.encryption import decrypt_payload
from .utils.logging import setup_logging
from .utils.notifications import fire_webhooks, fire_webhooks_async, send_smtp_alert, submit_notification
from .utils.post_run import FINAL_FAILURE, RETRY, TRIGGER_DEPENDENTS, decide_post_run
from .utils.retry import (  # noqa: F401 - RETRY_* re-exported for tests
    RETRY_BACKOFF_CAP_SECONDS,
    RETRY_JITTER_FRACTION,
    apply_retry_jitter,
    compute_retry_backoff_delay,
)
from .utils.run_logs import prepare_output, store_full_output
from .utils.worker_event_identity import InvalidWorkerEvent, validate_worker_event
from .utils.worker_ops import append_worker_op

log = setup_logging("scheduler.run_events")
# Retry backoff, webhooks and the post-run decision are shared with the lite edition; the private
# names below are kept so existing callers and tests keep working.
_compute_retry_backoff_delay = compute_retry_backoff_delay
_apply_retry_jitter = apply_retry_jitter


def _to_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        normalized = value.strip()
        if not normalized:
            return None
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(normalized)
        except Exception:
            return None
    return None


def _enqueue_job_for_retry(
    job_id: str,
    domain: str,
    retry_attempt: int,
    delay_seconds: int = 0,
    failed_run: dict | None = None,
    db=None,
    r=None,
    not_before: datetime | None = None,
):
    """Queue a scheduler-level retry of a failed run as a new pending run.

    The retry is a run document from the start (``not_before`` set to when the delay ends), so it survives a
    scheduler restart, and it keeps the failed run's params and run dates.
    """
    db = db if db is not None else get_db()
    r = r if r is not None else get_redis()
    job = db.job_definitions.find_one({"_id": job_id, "domain": domain})
    if not job:
        log.warning("Not retrying job %s: its definition is gone", job_id)
        return None
    failed_run = failed_run or {}
    run_id = _enqueue_followup(
        r,
        db,
        job,
        reason=f"scheduler_retry_{retry_attempt}",
        domain=domain,
        params=failed_run.get("params") or {},
        retry_attempt=retry_attempt,
        not_before=not_before or time.time() + max(0, int(delay_seconds or 0)),
        run_id=_followup_id(failed_run["_id"], "retry") if failed_run.get("_id") else None,
        tick_ts=failed_run.get("tick_ts"),
        execution_date=failed_run.get("execution_date"),
        extra=_retry_extra(failed_run),
    )
    log.info("Queued run %s to retry job %s (attempt %s, delay=%ss)", run_id, job_id, retry_attempt, delay_seconds)
    return run_id


def _retry_extra(failed_run: dict) -> dict | None:
    """Fields a retry run inherits: the run it retries, and its place in a pipeline run."""
    extra = {key: failed_run[key] for key in _PIPELINE_RUN_FIELDS if failed_run.get(key)}
    if failed_run.get("_id"):
        extra["retry_of"] = failed_run["_id"]
    return extra or None


_PIPELINE_RUN_FIELDS = ("pipeline_id", "pipeline_run_id", "pipeline_task")


_FOLLOWUP_NAMESPACE = uuid.UUID("eb270146-da33-4286-8208-70907bf38b12")
_FOLLOWUP_RECONCILE_SECONDS = 15
_FOLLOWUP_MAX_ATTEMPTS = 10


def _followup_id(run_id: str, *parts: str) -> str:
    return uuid.uuid5(_FOLLOWUP_NAMESPACE, json.dumps([run_id, *parts])).hex


def _enqueue_followup(r, db, job: dict, *, run_id: str | None, **kwargs):
    """Stable effect ID: retry a partially completed fan-out without repeating its committed inserts."""
    try:
        return run_queue.enqueue_run(r, db, job, run_id=run_id, **kwargs)
    except DuplicateKeyError:
        # Only this exact effect, not another unique-key failure. A pending row whose push was
        # missed will be recovered by the existing Mongo-to-Redis queue reconciler.
        if run_id and db.job_runs.find_one({"_id": run_id, "job_id": job["_id"], "domain": kwargs["domain"]}, {"_id": 1}):
            return run_id
        raise



def _trigger_dependents(job_id: str, domain: str, db, upstream_run_id: str | None = None):
    """Enqueue any jobs whose depends_on includes the just-completed job_id."""
    dependents = list(db.job_definitions.find({"domain": domain, "depends_on": job_id, "schedule.enabled": True}))
    if not dependents:
        return
    r = get_redis()
    for dep_job in dependents:
        _enqueue_followup(
            r,
            db,
            dep_job,
            run_id=_followup_id(upstream_run_id, "dependent", dep_job["_id"]) if upstream_run_id else None,
            reason=f"dependency_of_{job_id}",
            domain=domain,
            extra={"upstream_job_id": job_id, "upstream_run_id": upstream_run_id},
        )
        log.info("Triggered dependent job %s because %s succeeded", dep_job["_id"], job_id)


_fire_webhooks = fire_webhooks
_fire_webhooks_async = fire_webhooks_async


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _fire_email_alert(db, domain: str, credential_ref: str, recipients: list[str], job_id: str, run_id: str, error_message: str):
    if not recipients or not credential_ref:
        return

    cred_doc = db.credentials.find_one({"name": credential_ref, "domain": domain})
    if not cred_doc:
        log.warning("Email alert credential '%s' not found in domain '%s'", credential_ref, domain)
        return

    try:
        smtp = decrypt_payload(cred_doc.get("encrypted_payload", ""))
    except Exception as exc:
        log.warning("Failed to decrypt SMTP credential '%s': %s", credential_ref, exc)
        return

    host = str(smtp.get("host") or "").strip()
    username = str(smtp.get("username") or "").strip()
    password = str(smtp.get("password") or "")
    sender = str(smtp.get("from_email") or username or "hydra@localhost").strip()
    use_ssl = _as_bool(smtp.get("use_ssl"), False)
    use_tls = _as_bool(smtp.get("use_tls"), not use_ssl)
    port = int(smtp.get("port") or (465 if use_ssl else 587 if use_tls else 25))
    timeout = int(smtp.get("timeout_seconds") or 10)

    if not host:
        log.warning("SMTP credential '%s' is missing host", credential_ref)
        return

    clean_recipients = [str(r).strip() for r in recipients if str(r).strip()]
    if not clean_recipients:
        return

    msg = EmailMessage()
    msg["Subject"] = f"[Hydra] Job failed: {job_id}"
    msg["From"] = sender
    msg["To"] = ", ".join(clean_recipients)
    msg.set_content(
        "\n".join(
            [
                "Hydra job failure alert",
                f"domain: {domain}",
                f"job_id: {job_id}",
                f"run_id: {run_id}",
                "",
                "error:",
                error_message or "(no error text)",
            ]
        )
    )

    send_smtp_alert(host, port, use_ssl, use_tls, timeout, username, password, msg)


def _fire_email_alert_async(
    db, domain: str, credential_ref: str, recipients: list[str], job_id: str, run_id: str, error_message: str
):
    if not recipients or not credential_ref:
        return
    submit_notification(_fire_email_alert, db, domain, credential_ref, recipients[:16], job_id, run_id, error_message)


def _handle_run_start(payload: Dict[str, Any], identity: dict | None = None):
    db = get_db()
    run_id = str(payload.get("run_id") or "").strip()
    job_id = str(payload.get("job_id") or "").strip()
    if not run_id or not job_id:
        return

    start_ts = _to_datetime(payload.get("start_ts")) or datetime.now(timezone.utc)
    scheduled_ts = _to_datetime(payload.get("scheduled_ts")) or start_ts
    doc = {
        "_id": run_id,
        "job_id": job_id,
        "user": payload.get("user", ""),
        "domain": payload.get("domain", "prod"),
        "worker_id": payload.get("worker_id"),
        "start_ts": start_ts,
        "scheduled_ts": scheduled_ts,
        "end_ts": None,
        "status": "running",
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "slot": payload.get("slot"),
        "attempt": payload.get("attempt", 1),
        "retries_remaining": payload.get("retries_remaining"),
        "schedule_tick": payload.get("schedule_tick"),
        "schedule_mode": payload.get("schedule_mode"),
        "executor_type": payload.get("executor_type"),
        "queue_latency_ms": payload.get("queue_latency_ms"),
        "completion_reason": None,
        "bypass_concurrency": bool(payload.get("bypass_concurrency", False)),
    }

    run_filter = identity if identity is not None else {"_id": run_id}
    existing = db.job_runs.find_one(
        run_filter, {"status": 1, "scheduled_ts": 1, "enqueued_ts": 1, "pipeline_run_id": 1, "pipeline_task": 1}
    )
    if identity is not None and existing is None:
        return  # the assigned dispatch changed after validation
    pipeline_run = None
    if existing is not None and existing.get("status") in (run_queue.PENDING, run_queue.DISPATCHED):
        # The normal path: the run was recorded when it was queued; the worker has now started it.
        # A run that reconcile had put back to pending is taken too, so it is not dispatched a second time.
        preserved = {"_id", "stdout", "stderr", "scheduled_ts"}
        if identity is not None:
            preserved |= {"domain", "job_id", "worker_id", "user"}
        started = {k: v for k, v in doc.items() if k not in preserved}
        started["scheduled_ts"] = _to_datetime(existing.get("scheduled_ts")) or scheduled_ts
        if started.get("queue_latency_ms") is None and existing.get("enqueued_ts") is not None:
            enqueued = _to_datetime(existing.get("enqueued_ts"))
            if enqueued is not None:
                started["queue_latency_ms"] = max(0.0, (start_ts - enqueued).total_seconds() * 1000.0)
        allowed = [run_queue.DISPATCHED] if identity is not None else [run_queue.PENDING, run_queue.DISPATCHED]
        result = db.job_runs.update_one(
            {**run_filter, "status": {"$in": allowed}},
            {"$set": started},
        )
        if result.matched_count == 0:
            log.warning("run_start for run %s (job=%s) lost a race with another transition; ignoring", run_id, job_id)
            return
        try:
            get_redis().zrem(run_queue.pending_key(payload.get("domain", "prod")), run_id)
        except Exception:
            pass  # a stale entry is skipped when popped: the run is no longer pending
        pipeline_run = existing
        doc["queue_latency_ms"] = started.get("queue_latency_ms")
    elif existing is not None:
        # Already running or terminal: a duplicate or replayed event.
        existing_status = existing.get("status", "unknown")
        log.warning(
            "Duplicate run_start for run %s (current status=%s, job=%s); ignoring",
            run_id,
            existing_status,
            job_id,
        )
        return
    else:
        # A worker from before run ids were dispatched made up its own run id. Record the run under that id,
        # carrying over what the scheduler's dispatched record knew, and drop that record so it doesn't look stuck.
        placeholder = db.job_runs.find_one(
            {"job_id": job_id, "worker_id": payload.get("worker_id"), "status": run_queue.DISPATCHED},
            sort=[("dispatched_ts", 1)],
        )
        if placeholder:
            for key in (
                "params",
                "tick_ts",
                "execution_date",
                "enqueue_reason",
                "enqueued_ts",
                "retry_attempt",
                "priority",
                "retry_of",
                *_PIPELINE_RUN_FIELDS,
            ):
                if placeholder.get(key) is not None:
                    doc[key] = placeholder[key]
            if placeholder.get("tick_ts") is not None:
                doc["scheduled_ts"] = placeholder["tick_ts"]
        result = db.job_runs.update_one({"_id": run_id}, {"$setOnInsert": doc}, upsert=True)
        if result.matched_count > 0:
            log.warning("Duplicate run_start for run %s (job=%s); ignoring", run_id, job_id)
            return
        if placeholder:
            db.job_runs.delete_one({"_id": placeholder["_id"], "status": run_queue.DISPATCHED})
            if placeholder.get("pipeline_run_id"):
                pipelines.replace_task_run(db, placeholder, run_id)
                pipeline_run = placeholder

    worker_id = payload.get("worker_id")
    domain = payload.get("domain", "prod")
    latency_ms = doc.get("queue_latency_ms")
    wait_s = float(latency_ms) / 1000.0 if isinstance(latency_ms, (int, float)) else None
    metrics.record_run_started(domain, wait_s, r=get_redis())
    if worker_id:
        append_worker_op(
            domain=domain,
            worker_id=worker_id,
            op_type="run_start",
            message=f"Started job {job_id}",
            details={
                "run_id": run_id,
                "job_id": job_id,
                "slot": payload.get("slot"),
                "attempt": payload.get("attempt", 1),
            },
            ts=start_ts.timestamp(),
        )
    if pipeline_run is not None:
        pipelines.on_task_run_changed(get_redis(), db, pipeline_run)


def _handle_run_end(payload: Dict[str, Any], identity: dict | None = None):
    db = get_db()
    run_id = str(payload.get("run_id") or "").strip()
    if not run_id:
        return

    end_ts = _to_datetime(payload.get("end_ts")) or datetime.now(timezone.utc)
    run_filter = identity if identity is not None else {"_id": run_id}
    existing = db.job_runs.find_one(
        run_filter,
        {
            "start_ts": 1,
            "status": 1,
            "params": 1,
            "tick_ts": 1,
            "execution_date": 1,
            "enqueue_reason": 1,
            "retry_attempt": 1,
            "pipeline_id": 1,
            "pipeline_run_id": 1,
            "pipeline_task": 1,
            "job_id": 1,
            "domain": 1,
            "completion_followup": 1,
            "execution_mode": 1,
        },
    )
    if identity is not None and existing is None:
        return  # the assigned dispatch changed after validation
    if (existing or {}).get("status") in TERMINAL_STATES:
        _finish_run_followup(db, existing)
        return
    start_ts = _to_datetime((existing or {}).get("start_ts")) or _to_datetime(payload.get("start_ts"))
    duration = (end_ts - start_ts).total_seconds() if start_ts else None
    status = payload.get("status", "failed")
    retry_source = (existing or {}) if identity is not None else payload
    retry_attempt = int(retry_source.get("retry_attempt") or 0)
    # The run document keeps a capped copy of the output; a longer stream is
    # kept whole in run_logs (written below, once this run_end is accepted).
    output_fields, full_output = prepare_output(run_id, payload)
    update_doc = {
        "end_ts": end_ts,
        "status": status,
        "returncode": payload.get("returncode"),
        **output_fields,
        "attempt": payload.get("attempt", 1),
        "completion_reason": payload.get("completion_reason"),
        "duration": duration,
        # An authenticated worker reports the outcome, not the scheduler's retry counter.
        "retry_attempt": retry_attempt,
    }

    worker_id = payload.get("worker_id")
    domain = payload.get("domain", "prod")
    job_id = payload.get("job_id", "")

    # The plan and the terminal transition share the same Mongo write. A subsequent event
    # replay or the periodic Mongo scan can finish it even if the original event is lost.
    followup = _plan_run_followup(db, existing, status, job_id, domain, retry_attempt)
    if followup:
        update_doc["completion_followup"] = followup

    if existing is not None:
        # Normal path: update a running/dispatched/pending run to terminal.
        transition_state = (
            {"$in": [run_queue.DISPATCHED, run_queue.RUNNING]} if identity is not None else {"$nin": list(TERMINAL_STATES)}
        )
        res = db.job_runs.update_one(
            {**run_filter, "status": transition_state},
            {"$set": update_doc},
        )
        if res.matched_count == 0:
            # Race: another thread beat us to a terminal transition.
            log.warning(
                "run_end for run %s lost race to terminal transition (job=%s, status=%s); ignoring",
                run_id,
                job_id,
                status,
            )
            return
    else:
        # run_end arrived before (or without) a persisted run_start.
        # Create a minimal fallback document so the run is visible in history.
        log.warning(
            "run_end received before run_start for run %s (job=%s, status=%s); creating fallback doc",
            run_id,
            job_id,
            status,
        )
        fallback_doc = {
            "_id": run_id,
            "job_id": job_id,
            "user": payload.get("user", ""),
            "domain": domain,
            "worker_id": worker_id,
            "start_ts": _to_datetime(payload.get("start_ts")) or end_ts,
            "scheduled_ts": _to_datetime(payload.get("scheduled_ts")) or end_ts,
            **update_doc,
            "slot": payload.get("slot"),
            "retries_remaining": payload.get("retries_remaining"),
            "schedule_tick": payload.get("schedule_tick"),
            "schedule_mode": payload.get("schedule_mode"),
            "executor_type": payload.get("executor_type"),
            "queue_latency_ms": payload.get("queue_latency_ms"),
            "bypass_concurrency": bool(payload.get("bypass_concurrency", False)),
            "duration": duration,
        }
        try:
            db.job_runs.insert_one(fallback_doc)
        except DuplicateKeyError:
            # Concurrent insert (e.g. run_start arrived on another thread).
            # Re-check terminal status before proceeding to post-run actions.
            concurrent = db.job_runs.find_one({"_id": run_id})
            if (concurrent or {}).get("status") in TERMINAL_STATES:
                log.warning(
                    "run_end fallback insert lost race for run %s (job=%s); skipping post-run actions",
                    run_id,
                    job_id,
                )
                return
            result = db.job_runs.update_one(
                {"_id": run_id, "status": {"$nin": list(TERMINAL_STATES)}},
                {"$set": update_doc},
            )
            if not result.matched_count:
                return
            existing = concurrent

    metrics.record_run_finished(domain, status, duration, r=get_redis())

    if full_output:
        try:
            store_full_output(db, run_id, domain, full_output)
        except Exception as exc:
            log.warning("Could not store the full output of run %s (job=%s): %s", run_id, job_id, exc)

    if worker_id:
        append_worker_op(
            domain=domain,
            worker_id=worker_id,
            op_type="run_end",
            message=f"Finished job {job_id} ({status})",
            details={
                "run_id": run_id,
                "job_id": job_id,
                "status": status,
                "returncode": payload.get("returncode"),
                "duration": duration,
                "completion_reason": payload.get("completion_reason"),
            },
            ts=end_ts.timestamp(),
        )

    _finish_run_followup(
        db, {**(existing or {}), **update_doc, "_id": run_id, "job_id": job_id, "domain": domain},
    )


def _plan_run_followup(db, existing: dict | None, status: str, job_id: str, domain: str, retry_attempt: int) -> dict | None:
    job = None
    if status in {"failed", "timed_out"}:
        job = db.job_definitions.find_one({"_id": job_id, "domain": domain}, {"max_retries": 1, "retry_delay_seconds": 1})
    decision = decide_post_run(status, job, retry_attempt)
    pipeline = isinstance((existing or {}).get("pipeline_run_id"), str)
    action = decision.action
    sandboxed = (existing or {}).get("execution_mode") == SANDBOXED
    if (action == TRIGGER_DEPENDENTS and pipeline) or (sandboxed and action in {TRIGGER_DEPENDENTS, FINAL_FAILURE}):
        action = None  # a standalone sandbox cannot create cross-mode work or send notifications
    if action not in {TRIGGER_DEPENDENTS, RETRY, FINAL_FAILURE} and not pipeline:
        return None
    now = datetime.now(timezone.utc)
    plan = {"action": action, "phase": "post", "next_at": now, "attempts": 0}
    if action == RETRY:
        plan["retry_attempt"] = decision.retry_attempt
        plan["delay_seconds"] = decision.delay_seconds
        plan["not_before"] = now + timedelta(seconds=decision.delay_seconds)
    return plan


def _run_post_action(db, run: dict, plan: dict) -> None:
    run_id, job_id, domain = run["_id"], run["job_id"], run["domain"]
    action = plan.get("action")
    if action == TRIGGER_DEPENDENTS:
        _trigger_dependents(job_id, domain, db, upstream_run_id=run_id)
    elif action == RETRY:
        _enqueue_job_for_retry(
            job_id=job_id,
            domain=domain,
            retry_attempt=plan["retry_attempt"],
            delay_seconds=plan["delay_seconds"],
            not_before=plan["not_before"],
            failed_run=run,
            db=db,
        )
        metrics.record_retry(domain, r=get_redis())
    elif action == FINAL_FAILURE:
        job = db.job_definitions.find_one(
            {"_id": job_id, "domain": domain},
            {"on_failure_webhooks": 1, "on_failure_email_to": 1, "on_failure_email_credential_ref": 1},
        ) or {}
        # This only records launching the existing best-effort notifications. It is not an
        # exactly-once delivery protocol; a crash between launch and phase update can repeat them.
        _fire_webhooks_async(job.get("on_failure_webhooks") or [], job_id, run_id, "")
        _fire_email_alert_async(
            db,
            domain,
            str(job.get("on_failure_email_credential_ref") or "").strip(),
            job.get("on_failure_email_to") or [],
            job_id,
            run_id,
            "See the authenticated Hydra run page for details.",
        )


def _finish_run_followup(db, run: dict) -> None:
    plan = run.get("completion_followup")
    if not isinstance(plan, dict) or not plan.get("next_at"):
        return  # older terminal runs, completed followups, or exhausted attempts
    expected_due = _to_datetime(plan["next_at"])
    now = datetime.now(timezone.utc)
    if expected_due and expected_due.tzinfo is None:
        expected_due = expected_due.replace(tzinfo=timezone.utc)
    if expected_due and expected_due > now:
        return
    attempt = int(plan.get("attempts", 0))
    phase = plan["phase"]
    key = {"_id": run["_id"], "completion_followup.attempts": attempt, "completion_followup.phase": phase}
    try:
        if phase == "post":
            _run_post_action(db, run, plan)
            if not isinstance(run.get("pipeline_run_id"), str):
                db.job_runs.update_one(key, {"$unset": {"completion_followup": ""}})
                return
            # Reconciliation may observe the completed task as soon as this update is visible.
            # A planned retry must be durable in Mongo before the pipeline sees the failed task.
            result = db.job_runs.update_one(key, {"$set": {"completion_followup.phase": "pipeline"}})
            if not result.matched_count:
                return
            key["completion_followup.phase"] = "pipeline"
        pipelines.on_task_run_changed(get_redis(), db, run, raise_on_error=True)
        db.job_runs.update_one(key, {"$unset": {"completion_followup": ""}})
    except Exception:
        if attempt + 1 >= _FOLLOWUP_MAX_ATTEMPTS:
            db.job_runs.update_one(
                key, {"$unset": {"completion_followup.next_at": ""}, "$inc": {"completion_followup.attempts": 1}}
            )
            log.exception("Exhausted completion follow-up attempts for run %s", run["_id"])
        else:
            delay = min(300, 2**attempt)
            db.job_runs.update_one(
                key,
                {"$inc": {"completion_followup.attempts": 1},
                 "$set": {"completion_followup.next_at": now + timedelta(seconds=delay)}},
            )
            log.exception("Completion follow-up failed for run %s; retry scheduled", run["_id"])


def _reconcile_run_followups(db, limit: int = 100) -> None:
    # Stay on the run-event thread: no in-process race with the immediate handler.
    due = db.job_runs.find(
        {"completion_followup.next_at": {"$lte": datetime.now(timezone.utc)}},
        {"completion_followup": 1, "job_id": 1, "domain": 1, "params": 1, "tick_ts": 1, "execution_date": 1,
         "pipeline_id": 1, "pipeline_run_id": 1, "pipeline_task": 1},
    ).sort("completion_followup.next_at", 1).limit(limit)
    for run in due:
        _finish_run_followup(db, run)


def _handle_artifact_emitted(payload: Dict[str, Any]):
    """Upsert artifact record and trigger downstream jobs that subscribe to it."""
    db = get_db()
    r = get_redis()
    domain = str(payload.get("domain") or "prod").strip()
    artifact_name = str(payload.get("artifact_name") or "").strip()
    run_id = str(payload.get("run_id") or "").strip()
    job_id = str(payload.get("job_id") or "").strip()
    metadata = payload.get("metadata") or {}

    if not artifact_name:
        log.warning("artifact_emitted event missing artifact_name; skipping")
        return

    now = datetime.now(timezone.utc)
    db.artifacts.update_one(
        {"domain": domain, "name": artifact_name},
        {
            "$set": {
                "domain": domain,
                "name": artifact_name,
                "last_updated": now,
                "last_run_id": run_id,
                "last_job_id": job_id,
                "metadata": metadata,
            }
        },
        upsert=True,
    )
    log.info("Upserted artifact '%s' in domain '%s' from run %s", artifact_name, domain, run_id)
    if run_id:
        # Inside a pipeline the artifact is also one of the task's outputs, passed to its downstream tasks.
        pipelines.record_output(db, run_id, artifact_name, metadata)

    # Find jobs that should be triggered when this artifact is updated.
    triggered_jobs = list(
        db.job_definitions.find({"domain": domain, "triggers_on_artifacts": artifact_name, "schedule.enabled": True})
    )
    if not triggered_jobs:
        return

    params = {"HYDRA_UPSTREAM_ARTIFACT_METADATA": json.dumps(metadata)}
    for dep_job in triggered_jobs:
        dep_id = dep_job["_id"]
        run_queue.enqueue_run(
            r,
            db,
            dep_job,
            reason=f"artifact_trigger:{artifact_name}",
            domain=domain,
            params=params,
            extra={
                "upstream_artifact_name": artifact_name,
                "upstream_run_id": run_id,
                "upstream_job_id": job_id,
            },
        )
        log.info(
            "Triggered job %s due to artifact '%s' update (upstream run %s)",
            dep_id,
            artifact_name,
            run_id,
        )


def _handle_event(payload: Dict[str, Any], identity: dict | None = None):
    etype = str(payload.get("type") or "").strip()
    if etype == "run_start":
        _handle_run_start(payload, identity)
    elif etype == "run_end":
        _handle_run_end(payload, identity)
    elif etype == "artifact_emitted":
        _handle_artifact_emitted(payload)
    else:
        log.warning("Unknown run event type: %s", etype)


# A run event whose handler fails is retried with backoff, then parked. Keys per domain:
#   run_events:{d}             the queue workers RPUSH to (oldest at the left)
#   run_events:{d}:processing  the one event being handled (recovered to the queue's front on restart)
#   run_events:{d}:retry       sorted set of failed events, score = when to try again
#   run_events:{d}:dead        events that failed RUN_EVENT_MAX_ATTEMPTS times (newest RUN_EVENT_DEAD_KEEP kept)
# A retried event goes back on the queue wrapped as {"__retry__": {"attempts", "last_error", "event"}} so its
# attempt count travels with it. Handlers are idempotent, so handling an event twice is safe.
RUN_EVENT_MAX_ATTEMPTS = max(1, int(os.getenv("RUN_EVENT_MAX_ATTEMPTS", "10")))
RUN_EVENT_RETRY_BASE_SECONDS = 1.0
RUN_EVENT_RETRY_CAP_SECONDS = 300.0
RUN_EVENT_DEAD_KEEP = 1000
_RETRY_WRAPPER = "__retry__"


def processing_key(domain: str) -> str:
    return f"run_events:{domain}:processing"


def retry_key(domain: str) -> str:
    return f"run_events:{domain}:retry"


def dead_key(domain: str) -> str:
    return f"run_events:{domain}:dead"


def _unwrap(payload: Any) -> tuple[Any, int]:
    """``(event, attempts so far)`` from a queued payload, which may be a retry wrapper."""
    if isinstance(payload, dict) and isinstance(payload.get(_RETRY_WRAPPER), dict):
        wrapper = payload[_RETRY_WRAPPER]
        attempts = wrapper.get("attempts", 0)
        if type(attempts) is not int:
            raise ValueError("invalid attempt counter")
        return wrapper.get("event"), max(0, min(attempts, RUN_EVENT_MAX_ATTEMPTS))
    return payload, 0


def _retry_delay(attempts: int) -> float:
    return min(RUN_EVENT_RETRY_CAP_SECONDS, RUN_EVENT_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)))


def _park_failed_event(r, domain: str, raw: Any, event: Any, attempts: int, error: Exception) -> None:
    """Take a failed event off the processing list and schedule a retry, or park it after the last attempt.

    Both happen in one MULTI, so the event is never in neither place.
    """
    wrapper = json.dumps(
        {_RETRY_WRAPPER: {"attempts": attempts, "last_error": str(error)[:500], "event": event, "failed_ts": time.time()}}
    )
    pipe = r.pipeline(transaction=True)
    if attempts >= RUN_EVENT_MAX_ATTEMPTS:
        pipe.rpush(dead_key(domain), wrapper)
        pipe.ltrim(dead_key(domain), -RUN_EVENT_DEAD_KEEP, -1)
    else:
        pipe.zadd(retry_key(domain), {wrapper: time.time() + _retry_delay(attempts)})
    pipe.lrem(processing_key(domain), 1, raw)
    pipe.execute()
    if attempts >= RUN_EVENT_MAX_ATTEMPTS:
        log.error(
            "Run event for run %s (%s) failed %d times and was parked in %s: %s",
            (event or {}).get("run_id") if isinstance(event, dict) else None,
            (event or {}).get("type") if isinstance(event, dict) else None,
            attempts,
            dead_key(domain),
            error,
        )
        metrics.inc("hydra_run_events_dead_total", {"domain": domain}, r=r)


def _move_due_retries(r, domain: str, now: float | None = None, limit: int = 100) -> int:
    """Put failed events whose retry time has come back at the front of their queue. Returns events moved."""
    now = time.time() if now is None else now
    moved = 0
    for member in r.zrangebyscore(retry_key(domain), "-inf", now, start=0, num=limit) or []:
        pipe = r.pipeline(transaction=True)
        pipe.zrem(retry_key(domain), member)
        pipe.lpush(f"run_events:{domain}", member)
        removed, _ = pipe.execute()
        if not removed:  # another instance took it; undo our push
            r.lrem(f"run_events:{domain}", 1, member)
            continue
        moved += 1
    return moved


def _recover_staging_events(r) -> int:
    """Move any events left in processing queues back to the front of their source queues.

    Called once on scheduler startup to recover events that were popped but
    not fully processed before a previous crash. They go back at the front
    (the side events are read from), in the order they were in, so they are
    handled next. Returns the number of events recovered.
    """
    recovered = 0
    for staging_key in list(r.scan_iter("run_events:*:processing")):
        domain = staging_key.split(":")[1]
        src_key = f"run_events:{domain}"
        while True:
            raw = r.lmove(staging_key, src_key, "RIGHT", "LEFT")
            if raw is None:
                break
            log.info(
                "Recovered staged run event for domain '%s' back to %s",
                domain,
                src_key,
            )
            recovered += 1
    if recovered:
        log.info("Recovered %d staged run event(s) after restart", recovered)
    return recovered


def _process_one(r, domain: str) -> bool:
    """Handle the oldest event of ``domain``'s queue. Returns False when the queue was empty."""
    src_key = f"run_events:{domain}"
    staging_key = processing_key(domain)
    # Atomically move the oldest event (workers RPUSH, so the left end) to the per-domain staging list. If the
    # scheduler stops before the event is handled, it stays there and _recover_staging_events() puts it back.
    raw = r.lmove(src_key, staging_key, "LEFT", "RIGHT")
    if raw is None:
        return False
    try:
        event, attempts = _unwrap(json.loads(raw))
        if not isinstance(event, dict):
            raise ValueError("run event must be an object")
    except (ValueError, TypeError, RecursionError):
        log.warning("Skipping malformed run event payload from %s", src_key)
        r.lrem(staging_key, 1, raw)
        return True
    try:
        identity = validate_worker_event(get_db(), domain, event)
        _handle_event(event, identity=identity)
    except InvalidWorkerEvent:
        log.warning("Rejected event without a valid worker assignment in %s", src_key)
        r.lrem(staging_key, 1, raw)
        return True
    except Exception as exc:
        log.exception("Error processing run event from %s (attempt %d): %s", src_key, attempts + 1, exc)
        _park_failed_event(r, domain, raw, event, attempts + 1, exc)
        return True
    # Handled: remove it from the staging list.
    r.lrem(staging_key, 1, raw)
    return True


def run_event_loop(stop_event: threading.Event):
    r = get_redis()
    # Recover any events that were in processing queues when the scheduler
    # last stopped or crashed.  This prevents silent event loss on restart.
    _recover_staging_events(r)
    log.info("Run event loop started")
    last_retry_check = 0.0
    last_followup_check = 0.0
    last_served_domain = ""
    while not stop_event.is_set():
        try:
            if time.monotonic() - last_followup_check >= _FOLLOWUP_RECONCILE_SECONDS:
                last_followup_check = time.monotonic()
                try:
                    _reconcile_run_followups(get_db())
                except Exception:
                    log.exception("Could not reconcile durable run completion follow-ups")
            domains = sorted(r.smembers("hydra:domains") or ["prod"])
            if time.time() - last_retry_check >= 1.0:
                last_retry_check = time.time()
                for domain in domains:
                    _move_due_retries(r, domain)
            dispatched = False
            start = bisect_right(domains, last_served_domain)
            for domain in domains[start:] + domains[:start]:
                if _process_one(r, domain):
                    dispatched = True
                    last_served_domain = domain
                    break  # Start after this domain next tick, even if its queue is always busy.
            if not dispatched:
                # No events across any domain — sleep briefly to avoid spin.
                time.sleep(0.1)
        except Exception as exc:
            log.exception("Error in run event loop: %s", exc)
            time.sleep(1)
