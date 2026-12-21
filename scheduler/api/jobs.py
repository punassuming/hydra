import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError

from hydra_common.execution_mode import SANDBOXED

from ..event_bus import event_bus
from ..models.job_definition import (
    JobCreate,
    JobDefinition,
    JobUpdate,
    JobValidationResult,
    ScheduleConfig,
)
from ..models.job_run import JobRun
from ..models.run_params import PARAM_KEY_MAX_LENGTH, PARAM_KEY_PATTERN, RunJobRequest  # noqa: F401 - re-exported
from ..mongo_client import get_db
from ..redis_client import get_redis
from ..utils import run_queue
from ..utils.auth import request_user
from ..utils.job_secrets import (  # noqa: F401 - MASKED_SECRET re-exported
    MASKED_SECRET,
    MaskedSecretTargetChanged,
    apply_retry_count_update,
    mask_job_secrets,
    restore_masked_secrets,
)
from ..utils.job_validation import unsupported_field_errors, validate_job_definition
from ..utils.schedule import initialize_schedule, ticks_between
from .collection_pages import response as page_response
from .collection_pages import window as page_window

router = APIRouter()

_validate_job_definition = validate_job_definition


def _apply_retry_count(payload: dict) -> dict:
    """Map the simplified retry_count field to max_retries and strip it."""
    retry_count = payload.pop("retry_count", None)
    if retry_count is not None and not payload.get("max_retries"):
        payload["max_retries"] = retry_count
    return payload


def _sanitize_job_dict(data: dict) -> dict:
    """Mask inline secrets in a raw job dict (a copy: the input is not changed).

    Used for live job responses (via _sanitize_job_response) and for job_versions before/after snapshots, which
    must not leak secrets any more than the live endpoints do. See scheduler.utils.job_secrets for the fields.
    """
    return mask_job_secrets(data)


def _sanitize_job_response(job: JobDefinition) -> dict:
    """Strip sensitive fields (e.g. connection_uri) from job responses."""
    return _sanitize_job_dict(job.model_dump(by_alias=True))


_VERSION_INSERT_ATTEMPTS = 5


def _record_job_version(
    db, job_id: str, before: dict, after: JobDefinition, *, domain: str, is_admin: bool, user: str | None = None
) -> None:
    """Insert an audit snapshot of a job update into job_versions.

    Diffing (if a version-history UI wants one) should compare at the
    top-level key only: update_job's merge is shallow (`{**existing,
    **update_doc}`), so a partial `schedule.cron` update actually replaces
    the entire `schedule` sub-object, not just the one field. A deep-diff
    would mislabel unrelated nested fields as "changed".
    """
    snapshot = {
        "job_id": job_id,
        "domain": domain,
        "changed_by_domain": domain,
        "changed_by_is_admin": is_admin,
        # The signed-in user a login proxy named (HYDRA_TRUSTED_USER_HEADER), when there is one.
        "changed_by_user": user,
        "before": _sanitize_job_dict(before),
        "after": _sanitize_job_dict(after.to_mongo()),
    }
    # `_id` is "<job_id>:<version>", so two concurrent updates that compute the
    # same next version collide on the primary key. Derive the number from the
    # latest recorded version (not a document count, which reuses numbers after
    # a delete) and retry on that collision with a recomputed version.
    for attempt in range(_VERSION_INSERT_ATTEMPTS):
        latest = next(iter(db.job_versions.find({"job_id": job_id}, {"version": 1}).sort("version", -1)), None)
        version = (latest["version"] if latest else 0) + 1
        try:
            db.job_versions.insert_one(
                {
                    **snapshot,
                    "_id": f"{job_id}:{version}",
                    "version": version,
                    "changed_at": datetime.now(timezone.utc),
                }
            )
            return
        except DuplicateKeyError:
            if attempt == _VERSION_INSERT_ATTEMPTS - 1:
                raise


def _insert_job_definition(db, job_def: JobDefinition) -> None:
    """Insert a new job definition, translating a duplicate (domain, name)
    conflict into a clean 409 instead of an unhandled DuplicateKeyError.

    The unique index on job_definitions (scheduler/startup.py) enforces the
    domain-scoped job-name-uniqueness convention at the DB layer, but only
    the template-import endpoint (admin.py) used to check for the conflict
    itself — submit_job/run_adhoc_job/update_job all relied on nothing
    catching it, which would surface as a raw 500 instead of a 409.
    """
    try:
        db.job_definitions.insert_one(job_def.to_mongo())
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail=f"job with name {job_def.name!r} already exists in this domain")


def _replace_job_definition(db, job_id: str, job_def: JobDefinition) -> None:
    """Replace an existing job definition, translating a rename into a
    conflicting (domain, name) into a clean 409 — see _insert_job_definition."""
    try:
        db.job_definitions.replace_one({"_id": job_id}, job_def.to_mongo())
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail=f"job with name {job_def.name!r} already exists in this domain")


def _fetch_job_runs(job_id: str, domain_filter: str | None = None) -> List[Dict[str, Any]]:
    db = get_db()
    query: Dict[str, Any] = {"job_id": job_id}
    if domain_filter:
        query["domain"] = domain_filter
    runs = list(db.job_runs.find(query).sort("start_ts", 1))
    normalized: List[Dict[str, Any]] = []
    for run in runs:
        doc = _normalize_run_doc(run)
        normalized.append(doc)
    return normalized


def _normalize_run_doc(doc: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(doc)
    if "_id" in normalized:
        normalized["_id"] = str(normalized["_id"])
    stdout = (normalized.get("stdout") or "")[:]
    stderr = (normalized.get("stderr") or "")[:]
    normalized.setdefault("stdout_tail", stdout[-4096:])
    normalized.setdefault("stderr_tail", stderr[-4096:])
    duration = None
    if normalized.get("start_ts") and normalized.get("end_ts"):
        try:
            duration = (normalized["end_ts"] - normalized["start_ts"]).total_seconds()
        except Exception:
            duration = None
    normalized["duration"] = duration
    return normalized


def _enqueue_job(
    job_id: str,
    reason: str,
    extra_payload: dict | None = None,
    priority: int | None = None,
    domain: str = "prod",
    params: dict | None = None,
    retry_attempt: int = 0,
    job: dict | None = None,
    execution_date: str | None = None,
    tick_ts=None,
    requested_by: str | None = None,
) -> str | None:
    """Queue a run of ``job_id`` (a pending run document first, then its id on the pending queue). Returns the run id."""
    db = get_db()
    r = get_redis()
    job = job if job is not None else db.job_definitions.find_one({"_id": job_id})
    if not job:
        return None
    if priority is not None:
        job = {**job, "priority": priority}
    run_id = run_queue.enqueue_run(
        r,
        db,
        job,
        reason=reason,
        domain=domain,
        params=params,
        retry_attempt=retry_attempt,
        execution_date=execution_date,
        tick_ts=tick_ts,
        extra={"requested_by": requested_by} if requested_by else None,
    )
    payload = {"job_id": job_id, "run_id": run_id, "reason": reason, "priority": run_queue.job_priority(job), "domain": domain}
    if extra_payload:
        payload.update(extra_payload)
    event_bus.publish("job_enqueued", payload)
    return run_id


def _attach_schedule(job_def: JobDefinition, force: bool = False) -> JobDefinition:
    schedule = job_def.schedule
    needs_init = force or (schedule.mode != "immediate" and schedule.enabled and schedule.next_run_at is None)
    if not needs_init:
        return job_def
    try:
        new_schedule = initialize_schedule(schedule, datetime.now(timezone.utc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=[str(exc)])
    return job_def.model_copy(update={"schedule": new_schedule})


@router.get("/jobs/templates")
def list_job_templates():
    from ..examples.templates import TEMPLATES

    return TEMPLATES


@router.get("/jobs/")
def list_jobs(request: Request):
    db = get_db()
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    force_domain = request.query_params.get("domain")
    search = request.query_params.get("search")
    tags_param = request.query_params.get("tags")

    if is_admin and force_domain:
        query = {"domain": force_domain}
    elif is_admin:
        query = {}
    else:
        query = {"domain": domain}

    name = request.query_params.get("name")
    if name:
        query["name"] = name
    elif search:
        if len(search) > 256:
            raise HTTPException(400, "search must be at most 256 characters")
        pattern = {"$regex": re.escape(search), "$options": "i"}
        query["$or"] = [{field: pattern} for field in ("name", "_id", "user", "tags")]

    # Add tag filter
    if tags_param:
        tags = [t.strip() for t in tags_param.split(",") if t.strip()]
        if tags:
            query["tags"] = {"$all" if request.query_params.get("all_tags") == "true" else "$in": tags}

    docs, paged, cursor = page_window(db.job_definitions, request, query, "created_at")
    return page_response([_sanitize_job_response(JobDefinition.model_validate(doc)) for doc in docs], paged, cursor)


def _sandbox_dependency_errors(db, job: JobDefinition) -> list[str]:
    if job.depends_on and db.job_definitions.find_one(
        {"_id": {"$in": job.depends_on}, "domain": job.domain, "execution_mode": SANDBOXED}, {"_id": 1}
    ):
        return ["sandboxed jobs cannot be dependency sources"]
    return []


@router.post("/jobs/", response_model=JobDefinition)
def submit_job(job: JobCreate, request: Request):
    db = get_db()
    domain = getattr(request.state, "domain", "prod")
    payload = _apply_retry_count(job.model_dump())
    payload["domain"] = domain
    unsupported = unsupported_field_errors(payload)
    if unsupported:
        raise HTTPException(status_code=422, detail=unsupported)
    job_def = JobDefinition(**payload)
    validation = _validate_job_definition(job_def)
    errors = [*validation.errors, *_sandbox_dependency_errors(db, job_def)]
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    job_def = _attach_schedule(job_def, force=True)
    _insert_job_definition(db, job_def)
    # A job with depends_on waits for its upstream(s) to succeed (see
    # run_events._trigger_dependents); the UI's "dependency" mode submits as
    # mode=immediate, so don't also run it once at creation. It can still be
    # started manually with POST /jobs/{id}/run.
    if job_def.schedule.mode == "immediate" and not job_def.depends_on and job_def.execution_mode != SANDBOXED:
        _enqueue_job(
            job_def.id,
            reason="immediate_submit",
            priority=job_def.priority,
            domain=job_def.domain,
            job=job_def.model_dump(by_alias=True),
        )
    event_bus.publish(
        "job_submitted",
        {
            "job_id": job_def.id,
            "name": job_def.name,
            "user": job_def.user,
            "domain": job_def.domain,
            "schedule_mode": job_def.schedule.mode,
            "next_run_at": (job_def.schedule.next_run_at.isoformat() if job_def.schedule.next_run_at else None),
        },
    )
    return _sanitize_job_response(job_def)


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request):
    db = get_db()
    doc = db.job_definitions.find_one({"_id": job_id})
    if not doc:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    if not is_admin and doc.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    return _sanitize_job_response(JobDefinition.model_validate(doc))


class JobRunPage(BaseModel):
    items: list[JobRun]
    next_cursor: str | None
    has_more: bool


@router.get("/jobs/{job_id}/runs", response_model=list[JobRun] | JobRunPage)
def get_job_runs(job_id: str, request: Request):
    db = get_db()
    job = db.job_definitions.find_one({"_id": job_id})
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    force_domain = request.query_params.get("domain")
    is_admin = getattr(request.state, "is_admin", False)
    if not is_admin and job.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    query = {"job_id": job_id}
    if not is_admin or force_domain:
        query["domain"] = force_domain if is_admin else domain
    summary = request.query_params.get("summary", "").lower() == "true"
    include_logs = not summary and request.query_params.get("include_logs", "").lower() == "true"
    projection = None if include_logs else _RUN_SUMMARY_PROJECTION if summary else _RUN_TAILS_PROJECTION
    runs, paged, cursor = page_window(
        db.job_runs, request, query, "start_ts", projection,
        legacy_limit=20 if include_logs else 100,
        page_limit=20 if include_logs else 200,
    )
    return page_response([JobRun.model_validate(_normalize_run_doc(run)) for run in runs], paged, cursor)


@router.put("/jobs/{job_id}", response_model=JobDefinition)
def update_job(job_id: str, updates: JobUpdate, request: Request):
    db = get_db()
    existing = db.job_definitions.find_one({"_id": job_id})
    if not existing:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    if not is_admin and existing.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    update_doc = updates.model_dump(exclude_unset=True)
    if not update_doc:
        raise HTTPException(status_code=400, detail="no fields to update")
    # A job's domain decides which workers run it and whose credentials it gets, and the token that may edit it.
    # It is fixed at creation: an update may repeat it but never change it, admin or not.
    if "domain" in update_doc and update_doc["domain"] != existing.get("domain", "prod"):
        raise HTTPException(status_code=422, detail=["domain can't be changed; create the job in the other domain instead"])
    update_doc.pop("domain", None)
    unsupported = unsupported_field_errors(update_doc, existing)
    if unsupported:
        raise HTTPException(status_code=422, detail=unsupported)
    apply_retry_count_update(update_doc, existing)
    try:
        merged = restore_masked_secrets({**existing, **update_doc}, existing)
    except MaskedSecretTargetChanged as exc:
        raise HTTPException(status_code=422, detail=exc.errors)
    merged["updated_at"] = datetime.now(timezone.utc)
    job_def = JobDefinition.model_validate(merged)
    validation = _validate_job_definition(job_def)
    errors = [*validation.errors, *_sandbox_dependency_errors(db, job_def)]
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    job_def = _attach_schedule(job_def, force="schedule" in update_doc)
    _replace_job_definition(db, job_id, job_def)
    _record_job_version(db, job_id, existing, job_def, domain=job_def.domain, is_admin=is_admin, user=request_user(request))
    event_bus.publish("job_updated", {"job_id": job_id, "domain": job_def.domain})
    return _sanitize_job_response(job_def)


@router.get("/jobs/{job_id}/versions")
def list_job_versions(job_id: str, request: Request):
    """List audit-trail metadata for every recorded update to this job,
    newest first. Does not require the job definition to still exist, so
    history remains visible after a job is deleted."""
    db = get_db()
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    query: Dict[str, Any] = {"job_id": job_id}
    if not is_admin:
        query["domain"] = domain
    versions = list(
        db.job_versions.find(
            query,
            {"version": 1, "changed_at": 1, "changed_by_domain": 1, "changed_by_is_admin": 1},
        ).sort("version", -1)
    )
    return [
        {
            "version": v["version"],
            "changed_at": v.get("changed_at"),
            "changed_by_domain": v.get("changed_by_domain"),
            "changed_by_is_admin": v.get("changed_by_is_admin", False),
        }
        for v in versions
    ]


@router.get("/jobs/{job_id}/versions/{version}")
def get_job_version(job_id: str, version: int, request: Request):
    """Fetch one recorded update's before/after snapshot (secrets masked,
    same as the live job endpoints)."""
    db = get_db()
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    query: Dict[str, Any] = {"job_id": job_id, "version": version}
    if not is_admin:
        query["domain"] = domain
    version_doc = db.job_versions.find_one(query)
    if not version_doc:
        raise HTTPException(status_code=404, detail="version not found")
    return {
        "version": version_doc["version"],
        "changed_at": version_doc.get("changed_at"),
        "changed_by_domain": version_doc.get("changed_by_domain"),
        "changed_by_is_admin": version_doc.get("changed_by_is_admin", False),
        # Masked again on read: versions recorded before a field was added to the mask list still hold it in clear.
        "before": _sanitize_job_dict(version_doc.get("before")),
        "after": _sanitize_job_dict(version_doc.get("after")),
    }


@router.delete("/jobs/{job_id}")
def delete_job(job_id: str, request: Request):
    """Delete a job definition and remove any pending queue entries for it.

    Historical runs are preserved here — only the definition and pending work
    are removed by this endpoint — but they are not preserved forever: the
    run_retention_loop background loop (scheduler/scheduler.py) ages out
    job_runs documents older than HYDRA_RUN_RETENTION_DAYS regardless of
    whether their job definition still exists.
    """
    db = get_db()
    existing = db.job_definitions.find_one({"_id": job_id})
    if not existing:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    job_domain = existing.get("domain", "prod")
    if not is_admin and job_domain != domain:
        raise HTTPException(status_code=403, detail="forbidden")

    using = db.pipelines.find({"domain": job_domain, "tasks.job_id": job_id}, {"name": 1})
    users = sorted({p.get("name", p["_id"]) for p in using})
    if users:
        raise HTTPException(
            status_code=409,
            detail=f"job is a task in pipeline(s) {', '.join(users)}; remove it from them first",
        )

    db.job_definitions.delete_one({"_id": job_id})

    run_queue.cancel_pending_runs(get_redis(), db, job_id, job_domain)

    event_bus.publish("job_deleted", {"job_id": job_id, "domain": job_domain, "name": existing.get("name")})
    return {"job_id": job_id, "deleted": True}


@router.post("/jobs/{job_id}/validate", response_model=JobValidationResult)
def validate_job(job_id: str, request: Request):
    db = get_db()
    doc = db.job_definitions.find_one({"_id": job_id})
    if not doc:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    if not is_admin and doc.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    job_def = JobDefinition.model_validate(doc)
    result = _validate_job_definition(job_def)
    if errors := _sandbox_dependency_errors(db, job_def):
        return result.model_copy(update={"valid": False, "errors": [*result.errors, *errors]})
    return result


@router.post("/jobs/validate", response_model=JobValidationResult)
def validate_payload(job: JobCreate, request: Request):
    domain = getattr(request.state, "domain", "prod")
    payload = _apply_retry_count(job.model_dump())
    payload["domain"] = domain
    job_def = JobDefinition(**payload)
    result = _validate_job_definition(job_def)
    additional = unsupported_field_errors(payload)
    if job_def.depends_on:
        additional += _sandbox_dependency_errors(get_db(), job_def)
    if additional:
        result = result.model_copy(update={"valid": False, "errors": [*result.errors, *additional]})
    return result


@router.post("/jobs/{job_id}/run")
def run_job_now(job_id: str, request: Request, body: RunJobRequest = Body(default=RunJobRequest())):
    db = get_db()
    doc = db.job_definitions.find_one({"_id": job_id})
    if not doc:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    if not is_admin and doc.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    if doc.get("execution_mode") == SANDBOXED and body.params:
        raise HTTPException(422, "sandboxed jobs do not accept runtime parameters")
    priority = doc.get("priority", 5)
    run_id = _enqueue_job(
        job_id,
        reason="manual_run",
        priority=priority,
        domain=doc.get("domain", "prod"),
        params=body.params or None,
        job=doc,
        requested_by=request_user(request),
    )
    event_bus.publish("job_manual_run", {"job_id": job_id, "run_id": run_id, "domain": doc.get("domain", "prod")})
    return {"job_id": job_id, "queued": True, "run_id": run_id}


_MAX_BACKFILL_DAYS = 366
# Most runs one backfill request may queue (a minutely cron over a year would otherwise be half a million).
_MAX_BACKFILL_RUNS = 5000


class BackfillRequest(BaseModel):
    start_date: str  # YYYY-MM-DD
    end_date: str  # YYYY-MM-DD


@router.post("/jobs/{job_id}/backfill")
def backfill_job(job_id: str, body: BackfillRequest, request: Request):
    """Queue a batch of historical runs for a job over a date range (inclusive, UTC days).

    A cron or interval job gets one run per tick of its own schedule in the range, with the tick passed as
    HYDRA_SCHEDULED_TS and its date as HYDRA_EXECUTION_DATE. Any other job gets one run per day, with that day as
    HYDRA_EXECUTION_DATE. Every backfill run also carries HYDRA_IS_BACKFILL=true. The runs go through the normal
    pending queue, so they follow the job's priority, affinity and overlap policy like any other run.
    """
    db = get_db()
    doc = db.job_definitions.find_one({"_id": job_id})
    if not doc:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    if not is_admin and doc.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")

    if doc.get("execution_mode") == SANDBOXED:
        raise HTTPException(422, "sandboxed jobs do not support backfill")

    try:
        start_dt = date.fromisoformat(body.start_date.strip()[:10])
        end_dt = date.fromisoformat(body.end_date.strip()[:10])
    except ValueError:
        raise HTTPException(status_code=422, detail="start_date and end_date must be in YYYY-MM-DD format")

    if end_dt < start_dt:
        raise HTTPException(status_code=422, detail="end_date must be >= start_date")

    num_days = (end_dt - start_dt).days + 1
    if num_days > _MAX_BACKFILL_DAYS:
        raise HTTPException(
            status_code=422,
            detail=f"backfill range exceeds maximum of {_MAX_BACKFILL_DAYS} days",
        )

    job_domain = doc.get("domain", "prod")
    backfill_params = {"HYDRA_IS_BACKFILL": "true"}

    # A cron or interval job is backfilled on its own ticks over the range (each run gets the tick as
    # HYDRA_SCHEDULED_TS and its date as HYDRA_EXECUTION_DATE); any other job gets one run per calendar day.
    range_start = datetime.combine(start_dt, datetime.min.time(), tzinfo=timezone.utc)
    range_end = datetime.combine(end_dt + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    schedule = ScheduleConfig.model_validate(doc.get("schedule") or {})
    ticks = ticks_between(schedule, range_start, range_end, limit=_MAX_BACKFILL_RUNS + 1)
    if schedule.mode in ("cron", "interval"):
        if len(ticks) > _MAX_BACKFILL_RUNS:
            raise HTTPException(
                status_code=422,
                detail=f"backfill range covers more than {_MAX_BACKFILL_RUNS} of this job's ticks; use a shorter range",
            )
        for tick in ticks:
            _enqueue_job(
                job_id,
                reason="backfill",
                domain=job_domain,
                params=backfill_params,
                job=doc,
                tick_ts=tick,
                requested_by=request_user(request),
            )
        queued_count = len(ticks)
    else:
        current = start_dt
        queued_count = 0
        while current <= end_dt:
            _enqueue_job(
                job_id,
                reason="backfill",
                domain=job_domain,
                params=backfill_params,
                job=doc,
                execution_date=current.isoformat(),
                requested_by=request_user(request),
            )
            current += timedelta(days=1)
            queued_count += 1

    event_bus.publish(
        "job_backfill",
        {
            "job_id": job_id,
            "domain": job_domain,
            "start_date": start_dt.isoformat(),
            "end_date": end_dt.isoformat(),
            "queued_count": queued_count,
        },
    )
    return {
        "job_id": job_id,
        "queued_count": queued_count,
        "start_date": start_dt.isoformat(),
        "end_date": end_dt.isoformat(),
    }


@router.post("/runs/{run_id}/kill")
def kill_run(run_id: str, request: Request):
    """Send a kill signal to a currently running job identified by its run_id."""
    r = get_redis()
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    found = False
    scan_domains = [domain] if not is_admin else list(r.smembers("hydra:domains") or [domain])
    for d in scan_domains:
        for key in r.scan_iter(f"job_running:{d}:*"):
            data = r.hgetall(key) or {}
            if data.get("run_id") == run_id:
                # Check domain auth
                if not is_admin and data.get("domain", "prod") != domain:
                    continue
                r.publish(f"job_kill:{d}", run_id)
                found = True
                break
        if found:
            break
    if not found:
        raise HTTPException(status_code=404, detail="run not found or not currently running")
    return {"run_id": run_id, "signal": "kill_sent"}


@router.post("/jobs/adhoc", response_model=JobDefinition)
def run_adhoc_job(job: JobCreate, request: Request):
    db = get_db()
    domain = getattr(request.state, "domain", "prod")
    adhoc_schedule = ScheduleConfig(mode="immediate", enabled=False)
    job_dict = _apply_retry_count(job.model_dump())
    job_dict["schedule"] = adhoc_schedule.model_dump()
    job_dict["domain"] = domain
    unsupported = unsupported_field_errors(job_dict)
    if unsupported:
        raise HTTPException(status_code=422, detail=unsupported)
    job_def = JobDefinition(**job_dict)
    validation = _validate_job_definition(job_def)
    errors = [*validation.errors, *_sandbox_dependency_errors(db, job_def)]
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    job_def = _attach_schedule(job_def, force=True)
    _insert_job_definition(db, job_def)
    _enqueue_job(
        job_def.id,
        reason="adhoc_run",
        priority=job_def.priority,
        domain=domain,
        job=job_def.model_dump(by_alias=True),
        requested_by=request_user(request),
    )
    return _sanitize_job_response(job_def)


# Lists should never carry job stdout/stderr or arbitrary input parameters unless requested
# from the exact run endpoint. Keep the small metadata used by the dashboard.
_RUN_SUMMARY_FIELDS = (
    "domain", "job_id", "user", "worker_id", "start_ts", "scheduled_ts", "end_ts",
    "status", "returncode", "slot", "attempt", "retry_attempt", "duration",
    "queue_latency_ms", "completion_reason", "executor_type", "bypass_concurrency",
)
_RUN_SUMMARY_PROJECTION = {
    key: 1 for key in (
        *_RUN_SUMMARY_FIELDS, "enqueued_ts", "dispatched_ts", "enqueue_reason",
        "execution_date", "retry_of", "retries_remaining", "schedule_tick", "schedule_mode",
        "pipeline_id", "pipeline_run_id", "pipeline_task", "requested_by", "sla_miss_alerted",
        "output_truncated",
    )
}


def _tail_projection(key: str) -> dict:
    text = {"$ifNull": [f"${key}", ""]}
    return {"$substrCP": [text, {"$max": [0, {"$subtract": [{"$strLenCP": text}, 4096]}]}, 4096]}


_RUN_TAILS_PROJECTION = {
    **_RUN_SUMMARY_PROJECTION,
    "stdout_tail": _tail_projection("stdout"),
    "stderr_tail": _tail_projection("stderr"),
}


@router.get("/overview/jobs")
def jobs_overview(request: Request):
    db = get_db()
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    force_domain = request.query_params.get("domain")
    query = ({"domain": force_domain} if force_domain else {}) if is_admin else {"domain": domain}
    search = request.query_params.get("search")
    if search:
        if len(search) > 256:
            raise HTTPException(400, "search must be at most 256 characters")
        pattern = {"$regex": re.escape(search), "$options": "i"}
        query["$or"] = [{field: pattern} for field in ("name", "_id", "schedule.mode", "tags")]
    job_docs, paged, cursor = page_window(
        db.job_definitions,
        request,
        query,
        "created_at",
        {"name": 1, "schedule.mode": 1, "tags": 1, "domain": 1, "created_at": 1},
        legacy_limit=200,
    )
    if not job_docs:
        return page_response([], paged, cursor)

    pairs = [{"job_id": job["_id"], "domain": job.get("domain", "prod")} for job in job_docs]
    # One aggregation per catalog window. Mongo retains at most 12 recent metadata
    # rows, 10 completed durations, and one failure per job. Do not pull log text.
    aggregates = db.job_runs.aggregate([
        {"$match": {"$or": pairs}},
        {"$project": _RUN_SUMMARY_PROJECTION},
        {"$set": {
            "_has_duration": {"$and": [
                {"$in": ["$status", ["success", "failed"]]},
                {"$isNumber": "$duration"},
            ]},
            "_is_failure": {"$eq": ["$status", "failed"]},
        }},
        {"$group": {
            "_id": "$job_id",
            "total_runs": {"$sum": 1},
            **{
                label: {"$sum": {"$cond": [{"$eq": ["$status", status]}, 1, 0]}}
                for label, status in (
                    ("success_runs", "success"), ("failed_runs", "failed"), ("queued_runs", run_queue.PENDING)
                )
            },
            "recent_runs": {"$topN": {
                "n": 12, "sortBy": {"start_ts": -1, "_id": -1},
                "output": {key: f"${key}" for key in ("_id", *_RUN_SUMMARY_FIELDS)},
            }},
            "durations": {"$topN": {
                "n": 10, "sortBy": {"_has_duration": -1, "start_ts": -1, "_id": -1},
                "output": {"$cond": ["$_has_duration", "$duration", None]},
            }},
            "last_failure_reason": {"$top": {
                "sortBy": {"_is_failure": -1, "start_ts": -1, "_id": -1},
                "output": {"$cond": ["$_is_failure", "$completion_reason", None]},
            }},
        }},
    ])
    by_id = {row["_id"]: row for row in aggregates}
    overview = []
    for job in job_docs:
        stats = by_id.get(job["_id"], {})
        durations = [x for x in stats.get("durations", []) if x is not None]
        recent_runs = [_normalize_run_doc(run) for run in stats.get("recent_runs", [])]
        overview.append({
            "job_id": job["_id"],
            "name": job.get("name", ""),
            "schedule_mode": (job.get("schedule") or {}).get("mode", "immediate"),
            "tags": job.get("tags", []),
            **{
                key: stats.get(key, 0) for key in ("total_runs", "success_runs", "failed_runs", "queued_runs")
            },
            "last_run": recent_runs[0] if recent_runs else None,
            "recent_runs": recent_runs,
            "avg_duration_seconds": sum(durations) / len(durations) if durations else None,
            "last_failure_reason": stats.get("last_failure_reason"),
        })
    return page_response(overview, paged, cursor)


def _serialize_ts(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _coerce_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            # Support both "...Z" and offset-less iso timestamps.
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


@router.get("/overview/queue")
def queue_overview(request: Request):
    db = get_db()
    r = get_redis()
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    force_domain = request.query_params.get("domain")

    def _parse_limit(name: str, default: int = 100) -> int:
        raw = request.query_params.get(name)
        if raw is None:
            return default
        try:
            return max(1, min(int(raw), 500))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"{name} must be an integer") from exc

    pending_limit = _parse_limit("pending_limit")
    upcoming_limit = _parse_limit("upcoming_limit")

    if is_admin and force_domain:
        query = {"domain": force_domain}
    elif is_admin:
        query = {}
    else:
        query = {"domain": domain}

    job_docs = list(db.job_definitions.find(query))
    jobs_by_id = {doc["_id"]: doc for doc in job_docs}

    pending: List[Dict[str, Any]] = []
    pending_domains: List[str]
    if is_admin and not force_domain:
        pending_domains = sorted({doc.get("domain", "prod") for doc in job_docs} | set(r.smembers("hydra:domains") or []))
    elif is_admin and force_domain:
        pending_domains = [force_domain]
    else:
        pending_domains = [domain]

    # Track total pending count per domain (before the page limit is applied).
    pending_total: Dict[str, int] = {}
    for pending_domain in pending_domains:
        pending_total[pending_domain] = int(r.zcard(f"job_queue:{pending_domain}:pending") or 0)
        items = r.zrange(run_queue.pending_key(pending_domain), 0, pending_limit - 1, withscores=True) or []
        delayed = r.zrange(run_queue.delayed_key(pending_domain), 0, pending_limit - 1, withscores=True) or []
        pending_total[pending_domain] += int(r.zcard(run_queue.delayed_key(pending_domain)) or 0)
        described = run_queue.describe_members(r, db, pending_domain, [m for m, _ in items] + [m for m, _ in delayed])
        for member, score in list(items) + list(delayed):
            info = described.get(member) or {}
            job_id = info.get("job_id") or member
            job = jobs_by_id.get(job_id)
            if not job and not is_admin:
                continue
            pending.append(
                {
                    "job_id": job_id,
                    "run_id": info.get("run_id"),
                    "name": (job or {}).get("name", job_id),
                    "user": (job or {}).get("user", ""),
                    "domain": (job or {}).get("domain", pending_domain),
                    "priority": (job or {}).get("priority"),
                    "schedule_mode": ((job or {}).get("schedule") or {}).get("mode", "immediate"),
                    "next_run_at": _serialize_ts(((job or {}).get("schedule") or {}).get("next_run_at")),
                    "queue_score": score if info.get("not_before") is None else (job or {}).get("priority", 5),
                    "enqueued_ts": _serialize_ts(info.get("enqueued_ts")),
                    "scheduled_ts": _serialize_ts(info.get("tick_ts")),
                    "not_before": _serialize_ts(info.get("not_before")),
                    "reason": info.get("reason"),
                    "no_worker_count": info.get("no_worker_count", 0),
                }
            )

    # Keep "closest to dispatch" first (lowest score), then oldest enqueue.
    pending.sort(key=lambda item: (item.get("queue_score", 0), item.get("enqueued_ts") or ""))
    pending = pending[:pending_limit]

    upcoming: List[Dict[str, Any]] = []
    for job in job_docs:
        schedule = job.get("schedule") or {}
        if not schedule.get("enabled", True):
            continue
        if schedule.get("mode") not in {"cron", "interval"}:
            continue
        next_run = schedule.get("next_run_at")
        next_run_dt = _coerce_datetime(next_run)
        if not next_run_dt:
            continue
        upcoming.append(
            {
                "job_id": job["_id"],
                "name": job.get("name", job["_id"]),
                "user": job.get("user", ""),
                "domain": job.get("domain", "prod"),
                "priority": job.get("priority"),
                "schedule_mode": schedule.get("mode", "immediate"),
                "next_run_at": _serialize_ts(next_run_dt),
            }
        )
    upcoming.sort(key=lambda item: item.get("next_run_at") or "")
    upcoming = upcoming[:upcoming_limit]

    return {"pending": pending, "upcoming": upcoming, "pending_total": pending_total}


@router.get("/overview/pressure")
def queue_pressure(request: Request):
    """Return per-domain backpressure indicators.

    Provides operational visibility into queue depth, starvation, and
    worker capacity so operators can detect and diagnose dispatch pressure
    without needing Redis access.

    Fields per domain:
    - ``pending_total``: total jobs in the pending queue.
    - ``stalled_jobs``: jobs with ``no_worker_count`` >= starvation threshold.
    - ``max_no_worker_count``: highest ``no_worker_count`` across all pending jobs.
    - ``worker_queue_depths``: per-worker depth of dispatched-but-not-started queues.
    - ``total_worker_queue_depth``: sum of all per-worker queue depths.
    - ``online_workers``: number of workers currently heartbeating.
    - ``total_running``: sum of ``current_running`` across online workers.
    - ``total_capacity``: sum of ``max_concurrency`` across online workers.
    """
    r = get_redis()
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    force_domain = request.query_params.get("domain")
    starvation_threshold = int(os.getenv("SCHEDULER_STARVATION_WARN_THRESHOLD", "5"))
    ttl = max(2, int(os.getenv("SCHEDULER_HEARTBEAT_TTL", "10")))

    if is_admin and not force_domain:
        known_domains = sorted(set(r.smembers("hydra:domains") or []) | {"prod"})
    else:
        known_domains = [force_domain or domain]

    results: List[Dict[str, Any]] = []
    now = time.time()
    for dom in known_domains:
        # Pending backlog: runs on the due set plus runs waiting on the delayed set (retry backoff, a future start,
        # or a short wait after no worker could take them).
        pending_total = int(r.zcard(run_queue.pending_key(dom)) or 0) + int(r.zcard(run_queue.delayed_key(dom)) or 0)

        # Walk pending items to find stalled jobs (no_worker_count >= threshold)
        stalled_jobs: List[str] = []
        max_no_worker_count = 0
        if pending_total > 0:
            all_pending = (r.zrange(run_queue.pending_key(dom), 0, -1) or []) + (
                r.zrange(run_queue.delayed_key(dom), 0, -1) or []
            )
            for member, info in run_queue.describe_members(r, get_db(), dom, all_pending).items():
                nwc = int(info.get("no_worker_count") or 0)
                if nwc > max_no_worker_count:
                    max_no_worker_count = nwc
                if nwc >= starvation_threshold and (info.get("job_id") or member) not in stalled_jobs:
                    stalled_jobs.append(info.get("job_id") or member)

        # Per-worker queue depths (dispatched-but-not-started).
        # Keys match job_queue:<dom>:<worker_id>; skip the domain pending queue.
        worker_queue_depths: Dict[str, int] = {}
        expected_prefix = f"job_queue:{dom}:"
        for key in r.scan_iter(f"job_queue:{dom}:*"):
            if not key.startswith(expected_prefix):
                continue
            suffix = key[len(expected_prefix) :]
            if not suffix or suffix == "pending":
                continue
            depth = int(r.llen(key) or 0)
            if depth > 0:
                worker_queue_depths[suffix] = depth
        total_worker_queue_depth = sum(worker_queue_depths.values())

        # Online worker capacity
        online_workers = 0
        total_running = 0
        total_capacity = 0
        expected_worker_prefix = f"workers:{dom}:"
        for wkey in r.scan_iter(f"workers:{dom}:*"):
            if not wkey.startswith(expected_worker_prefix):
                continue
            wid = wkey[len(expected_worker_prefix) :]
            if not wid:
                continue
            hb = r.zscore(f"worker_heartbeats:{dom}", wid) or 0
            if (now - hb) > ttl:
                continue
            wdata = r.hgetall(wkey) or {}
            if (wdata.get("state") or "online") != "online":
                continue
            online_workers += 1
            total_running += int(wdata.get("current_running", 0))
            total_capacity += int(wdata.get("max_concurrency", 1))

        results.append(
            {
                "domain": dom,
                "pending_total": pending_total,
                "stalled_jobs": stalled_jobs,
                "stalled_count": len(stalled_jobs),
                "max_no_worker_count": max_no_worker_count,
                "starvation_threshold": starvation_threshold,
                "worker_queue_depths": worker_queue_depths,
                "total_worker_queue_depth": total_worker_queue_depth,
                "online_workers": online_workers,
                "total_running": total_running,
                "total_capacity": total_capacity,
            }
        )

    return {"domains": results}


def _build_dependency_graph(
    jobs_by_id: Dict[str, Dict[str, Any]],
    root_job_id: str,
) -> tuple[list[str], list[Dict[str, str]]]:
    if root_job_id not in jobs_by_id:
        return [], []

    children_by_id: Dict[str, set[str]] = {}
    for job_id, job in jobs_by_id.items():
        for dep_id in job.get("depends_on", []) or []:
            children_by_id.setdefault(dep_id, set()).add(job_id)

    included: set[str] = set()
    stack = [root_job_id]
    while stack:
        current = stack.pop()
        if current in included:
            continue
        included.add(current)
        # Only traverse parents that exist in this domain snapshot; missing refs are
        # represented later as placeholder nodes when edges are materialized.
        for parent in jobs_by_id.get(current, {}).get("depends_on", []) or []:
            if parent in jobs_by_id:
                stack.append(parent)
        for child in children_by_id.get(current, set()):
            if child in jobs_by_id:
                stack.append(child)

    edges: list[Dict[str, str]] = []
    missing_nodes: set[str] = set()
    for job_id in included:
        for dep_id in jobs_by_id.get(job_id, {}).get("depends_on", []) or []:
            edges.append({"source": dep_id, "target": job_id})
            if dep_id not in jobs_by_id:
                missing_nodes.add(dep_id)

    ordered_nodes = sorted(included | missing_nodes)
    return ordered_nodes, edges


@router.get("/jobs/{job_id}/grid")
def job_grid(job_id: str, request: Request):
    db = get_db()
    job = db.job_definitions.find_one({"_id": job_id})
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    if not is_admin and job.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    force_domain = request.query_params.get("domain")
    runs = _fetch_job_runs(job_id, domain_filter=None if (is_admin and not force_domain) else (force_domain or domain))
    task_id = "task_main"
    tasks = [
        {
            "task_id": task_id,
            "label": job.get("name", task_id),
            "instances": [
                {
                    "run_id": run["_id"],
                    "status": run.get("status"),
                    "start_ts": _serialize_ts(run.get("start_ts")),
                    "end_ts": _serialize_ts(run.get("end_ts")),
                    "duration": run.get("duration"),
                }
                for run in runs
            ],
        }
    ]
    run_summary = [
        {
            "run_id": run["_id"],
            "status": run.get("status"),
            "start_ts": _serialize_ts(run.get("start_ts")),
            "end_ts": _serialize_ts(run.get("end_ts")),
            "duration": run.get("duration"),
        }
        for run in runs
    ]
    return {"tasks": tasks, "runs": run_summary}


@router.get("/jobs/{job_id}/gantt")
def job_gantt(job_id: str, request: Request):
    db = get_db()
    job = db.job_definitions.find_one({"_id": job_id})
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    if not is_admin and job.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    force_domain = request.query_params.get("domain")
    runs = _fetch_job_runs(job_id, domain_filter=None if (is_admin and not force_domain) else (force_domain or domain))
    entries = [
        {
            "run_id": run["_id"],
            "start_ts": _serialize_ts(run.get("start_ts")),
            "end_ts": _serialize_ts(run.get("end_ts")),
            "duration": run.get("duration"),
            "status": run.get("status"),
        }
        for run in runs
    ]
    return {"entries": entries}


@router.get("/jobs/{job_id}/graph")
def job_graph(job_id: str, request: Request):
    db = get_db()
    job = db.job_definitions.find_one({"_id": job_id})
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    if not is_admin and job.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    force_domain = request.query_params.get("domain")
    graph_domain = force_domain if (is_admin and force_domain) else job.get("domain", "prod")
    jobs_in_domain = list(db.job_definitions.find({"domain": graph_domain}))
    jobs_by_id: Dict[str, Dict[str, Any]] = {str(doc["_id"]): doc for doc in jobs_in_domain}
    node_ids, edges = _build_dependency_graph(jobs_by_id, job_id)

    status_by_job: Dict[str, str] = {}
    if node_ids:
        latest_runs = db.job_runs.find(
            {"job_id": {"$in": node_ids}, "domain": graph_domain},
            {"job_id": 1, "status": 1, "start_ts": 1},
        ).sort("start_ts", -1)
        for run in latest_runs:
            run_job_id = run.get("job_id")
            if run_job_id and run_job_id not in status_by_job:
                status_by_job[run_job_id] = run.get("status", "unknown")

    nodes: list[Dict[str, Any]] = []
    for node_id in node_ids:
        node_job = jobs_by_id.get(node_id)
        nodes.append(
            {
                "id": node_id,
                "label": (node_job or {}).get("name", f"{node_id} (missing)"),
                "status": status_by_job.get(node_id, "unknown"),
            }
        )
    return {"nodes": nodes, "edges": edges}


@router.get("/overview/statistics")
def jobs_statistics(request: Request):
    """Get aggregate statistics across all jobs"""
    db = get_db()
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    force_domain = request.query_params.get("domain")

    if is_admin and force_domain:
        query = {"domain": force_domain}
    elif is_admin:
        query = {}
    else:
        query = {"domain": domain}

    total_jobs = db.job_definitions.count_documents(query)

    if request.query_params.get("summary", "").lower() == "true":
        run_counts = {
            row["_id"]: row["count"] for row in db.job_runs.aggregate([
                {"$match": query},
                {"$group": {"_id": "$status", "count": {"$sum": 1}}},
            ])
        }
        total_runs = sum(run_counts.values())
        success_runs = run_counts.get("success", 0)
        return {
            "total_jobs": total_jobs,
            "total_runs": total_runs,
            "success_runs": success_runs,
            "failed_runs": run_counts.get("failed", 0),
            "running_runs": run_counts.get("running", 0),
            "success_rate": (success_runs / total_runs * 100) if total_runs else 0,
        }

    # Count jobs by schedule mode
    cron_jobs = db.job_definitions.count_documents({**query, "schedule.mode": "cron"})
    interval_jobs = db.job_definitions.count_documents({**query, "schedule.mode": "interval"})
    immediate_jobs = db.job_definitions.count_documents({**query, "schedule.mode": "immediate"})

    # Count enabled vs disabled
    enabled_jobs = db.job_definitions.count_documents({**query, "schedule.enabled": True})
    disabled_jobs = total_jobs - enabled_jobs

    # Run statistics
    run_query = query.copy() if "domain" in query else {}
    if "domain" in run_query:
        run_query = {"domain": run_query["domain"]}

    total_runs = db.job_runs.count_documents(run_query)
    success_runs = db.job_runs.count_documents({**run_query, "status": "success"})
    failed_runs = db.job_runs.count_documents({**run_query, "status": "failed"})
    running_runs = db.job_runs.count_documents({**run_query, "status": "running"})

    # Get unique tags
    all_jobs = list(db.job_definitions.find(query, {"tags": 1}))
    all_tags = set()
    for job in all_jobs:
        all_tags.update(job.get("tags", []))

    return {
        "total_jobs": total_jobs,
        "schedule_breakdown": {
            "cron": cron_jobs,
            "interval": interval_jobs,
            "immediate": immediate_jobs,
        },
        "enabled_jobs": enabled_jobs,
        "disabled_jobs": disabled_jobs,
        "total_runs": total_runs,
        "success_runs": success_runs,
        "failed_runs": failed_runs,
        "running_runs": running_runs,
        "success_rate": (success_runs / total_runs * 100) if total_runs > 0 else 0,
        "available_tags": sorted(list(all_tags)),
    }
