"""Job validation and (de)serialisation, reusing the main edition's pydantic models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from scheduler.models.job_definition import JobCreate, JobDefinition
from scheduler.utils.job_secrets import (  # noqa: F401 - MASKED_SECRET re-exported
    MASKED_SECRET,
    MaskedSecretTargetChanged,
    apply_retry_count_update,
    mask_job_secrets,
    restore_masked_secrets,
)
from scheduler.utils.job_validation import unsupported_field_errors, validate_job_definition
from scheduler.utils.schedule import initialize_schedule


class JobValidationError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def apply_retry_count(payload: dict) -> dict:
    retry_count = payload.pop("retry_count", None)
    if retry_count is not None and not payload.get("max_retries"):
        payload["max_retries"] = retry_count
    return payload


CREDENTIAL_MESSAGE = (
    "credential_ref is not supported by the lite edition (it has no credential store); put the value in the job "
    "itself (e.g. connection_uri, headers)"
)


def validate_definition(job: JobDefinition) -> list[str]:
    errors = list(validate_job_definition(job).errors)
    executor = job.executor
    ref = (getattr(executor, "credential_ref", None) or "").strip()
    uri = (getattr(executor, "connection_uri", None) or "").strip()
    if ref and not uri:
        # sql/sensor can still run when the URI is inline; everything else (http, git) has nothing to resolve the ref with
        errors = [e for e in errors if "connection_uri or credential_ref" not in e]
        errors.append(CREDENTIAL_MESSAGE)
    source = job.source
    if source is not None and (getattr(source, "credential_ref", None) or "").strip():
        errors.append("source.credential_ref is not supported by the lite edition; use a public repository or a path/copy source")
    return errors


def build_job(
    payload: dict,
    now: Optional[datetime] = None,
    preserve_schedule: Optional[dict] = None,
    existing: Optional[dict] = None,
) -> dict:
    """Validate a JobCreate-shaped payload and return the document to store.

    ``preserve_schedule`` keeps an existing schedule (including its ``next_run_at``) instead of
    re-initialising it, so editing an unrelated field never re-fires an interval job. ``existing`` is the stored job
    when this builds an update, so values it already held aren't rejected as new.
    """
    create = JobCreate.model_validate(payload)  # raises pydantic.ValidationError
    data = apply_retry_count(create.model_dump())
    data["domain"] = "prod"
    job = JobDefinition(**data)
    errors = validate_definition(job) + unsupported_field_errors(data, existing)
    if errors:
        raise JobValidationError(errors)
    try:
        if preserve_schedule is not None:
            schedule = type(job.schedule).model_validate(preserve_schedule)
        else:
            schedule = initialize_schedule(job.schedule, now or datetime.now(timezone.utc))
    except ValueError as exc:
        raise JobValidationError([str(exc)]) from exc
    job = job.model_copy(update={"schedule": schedule})
    return job.model_dump(by_alias=True, mode="json")


def validate_payload(payload: dict) -> dict:
    """Return a JobValidationResult-shaped dict (never raises for invalid jobs)."""
    try:
        doc = build_job(payload)
    except JobValidationError as exc:
        return {"valid": False, "errors": exc.errors, "next_run_at": None}
    return {"valid": True, "errors": [], "next_run_at": doc["schedule"].get("next_run_at")}


def mask_secrets(doc: dict) -> dict:
    return mask_job_secrets(doc)


def merge_update(existing: dict, patch: dict) -> dict:
    """Validate ``existing`` shallow-merged with ``patch``; return the new full doc."""
    patch = apply_retry_count_update(dict(patch), existing)
    merged = {**{k: v for k, v in existing.items() if k not in ("_id", "created_at", "updated_at", "enabled")}, **patch}
    try:
        restore_masked_secrets(merged, existing)  # the edit form sends back the masked values it was shown
    except MaskedSecretTargetChanged as exc:
        raise JobValidationError(exc.errors) from exc
    return build_job(merged, preserve_schedule=None if "schedule" in patch else existing.get("schedule"), existing=existing)


def with_schedule_enabled(doc: dict, enabled: bool, now: Optional[datetime] = None) -> dict:
    schedule = {**(doc.get("schedule") or {}), "enabled": enabled}
    if enabled:
        schedule["next_run_at"] = None
    payload = {k: v for k, v in doc.items() if k not in ("_id", "created_at", "updated_at", "enabled")}
    payload["schedule"] = schedule
    return build_job(payload, now, existing=doc)


def to_api(doc: dict[str, Any]) -> dict[str, Any]:
    return mask_secrets(doc)
