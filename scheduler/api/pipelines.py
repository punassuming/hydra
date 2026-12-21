"""Pipelines API (full edition): definitions, triggers, pipeline runs, rerun and cancel.

A pipeline is a separate definition that lists tasks (each runs an existing job of the same domain) and the edges
between them; see ``scheduler/models/pipeline.py`` for the file format and ``scheduler/pipelines.py`` for how a
pipeline run moves forward.
"""

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel, ValidationError
from pymongo.errors import DuplicateKeyError

from hydra_common.execution_mode import SANDBOX_PIPELINE_ERROR, SANDBOXED

from .. import pipelines
from ..event_bus import event_bus
from ..models.job_definition import ScheduleConfig
from ..models.pipeline import PipelineDefinition, PipelineRerunRequest, PipelineRunRequest, PipelineSpec
from ..mongo_client import get_db
from ..redis_client import get_redis
from ..utils import pipeline_engine as engine
from ..utils.auth import request_user
from ..utils.schedule import initialize_schedule, ticks_between

router = APIRouter()

_MAX_BACKFILL_DAYS = 366
_MAX_BACKFILL_RUNS = 1000
_DEFAULT_RUNS_LIMIT = 50


def _scope(request: Request) -> tuple[str, bool]:
    return getattr(request.state, "domain", "prod"), getattr(request.state, "is_admin", False)


def _load_pipeline(db, ref: str, request: Request) -> dict:
    """A pipeline by id, or by name in the caller's domain."""
    domain, is_admin = _scope(request)
    doc = db.pipelines.find_one({"_id": ref})
    if doc is None:
        query: Dict[str, Any] = {"name": ref}
        if not is_admin or request.query_params.get("domain"):
            query["domain"] = request.query_params.get("domain") if is_admin else domain
        matches = list(db.pipelines.find(query).limit(2))
        if len(matches) > 1:
            raise HTTPException(status_code=409, detail=f"more than one pipeline is named {ref!r}; use its id or ?domain=")
        doc = matches[0] if matches else None
    if doc is None:
        raise HTTPException(status_code=404, detail="pipeline not found")
    if not is_admin and doc.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    return doc


def _load_pipeline_run(db, pipeline_run_id: str, request: Request) -> dict:
    domain, is_admin = _scope(request)
    doc = db.pipeline_runs.find_one({"_id": pipeline_run_id})
    if doc is None:
        raise HTTPException(status_code=404, detail="pipeline run not found")
    if not is_admin and doc.get("domain", "prod") != domain:
        raise HTTPException(status_code=403, detail="forbidden")
    return doc


def _resolve_tasks(db, spec: PipelineSpec, domain: str) -> List[str]:
    """Point each task at its job (by name or id, in ``domain``). Returns problems found."""
    errors: List[str] = []
    for task in spec.tasks:
        job = db.job_definitions.find_one({"_id": task.job, "domain": domain}, {"_id": 1, "execution_mode": 1})
        if job is None:
            projection = {"_id": 1, "execution_mode": 1}
            matches = list(db.job_definitions.find({"name": task.job, "domain": domain}, projection).limit(2))
            if len(matches) > 1:
                errors.append(f"task {task.name!r}: more than one job is named {task.job!r}; use its id")
                continue
            job = matches[0] if matches else None
        if job is None:
            errors.append(f"task {task.name!r}: no job named {task.job!r} in domain {domain!r}")
            continue
        if job.get("execution_mode") == SANDBOXED:
            errors.append(f"task {task.name!r}: {SANDBOX_PIPELINE_ERROR}")
            continue
        task.job_id = job["_id"]
    return errors


def _schedule_for(spec: PipelineSpec, previous: Optional[dict] = None) -> Optional[ScheduleConfig]:
    if spec.schedule is None:
        return None
    schedule = spec.schedule
    prev = (previous or {}).get("schedule") or {}
    unchanged = prev and all(
        prev.get(k) == getattr(schedule, k) for k in ("mode", "cron", "interval_seconds", "timezone", "enabled")
    )
    if unchanged and prev.get("next_run_at"):
        # Re-applying the same file must not move the next tick.
        return schedule.model_copy(update={"next_run_at": prev["next_run_at"]})
    return initialize_schedule(schedule.model_copy(update={"next_run_at": None}), datetime.now(timezone.utc))


def _response(doc: dict) -> dict:
    out = dict(doc)
    out["id"] = out.pop("_id")
    return out


def _parse_spec(body: Any) -> PipelineSpec:
    try:
        return PipelineSpec.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=[_error_text(e) for e in exc.errors()])


def _error_text(error: dict) -> str:
    loc = ".".join(str(p) for p in error.get("loc") or () if p != "__root__")
    msg = str(error.get("msg", "invalid")).removeprefix("Value error, ")
    return f"{loc}: {msg}" if loc else msg


def _save(db, spec: PipelineSpec, domain: str, existing: Optional[dict]) -> dict:
    errors = _resolve_tasks(db, spec, domain)
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    fields = spec.model_dump(by_alias=True)
    fields["schedule"] = (s := _schedule_for(spec, existing)) and s.model_dump(by_alias=True)
    if existing is None:
        definition = PipelineDefinition.model_validate({**fields, "pipeline": spec.name, "domain": domain})
        doc = definition.to_mongo()
        doc["schedule"] = fields["schedule"]
        try:
            db.pipelines.insert_one(doc)
        except DuplicateKeyError:
            raise HTTPException(status_code=409, detail=f"a pipeline named {spec.name!r} already exists in this domain")
        event_bus.publish("pipeline_created", {"pipeline_id": doc["_id"], "name": spec.name, "domain": domain})
        return doc
    fields["updated_at"] = datetime.now(timezone.utc)
    try:
        db.pipelines.update_one({"_id": existing["_id"]}, {"$set": fields})
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail=f"a pipeline named {spec.name!r} already exists in this domain")
    event_bus.publish("pipeline_updated", {"pipeline_id": existing["_id"], "name": spec.name, "domain": domain})
    return db.pipelines.find_one({"_id": existing["_id"]})


# ---------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------


@router.get("/pipelines/")
def list_pipelines(request: Request):
    db = get_db()
    domain, is_admin = _scope(request)
    forced = request.query_params.get("domain")
    query = {"domain": forced} if (is_admin and forced) else ({} if is_admin else {"domain": domain})
    docs = list(db.pipelines.find(query).sort("name", 1))
    latest: Dict[str, dict] = {}
    for doc in docs:
        run = next(iter(db.pipeline_runs.find({"pipeline_id": doc["_id"]}).sort("created_ts", -1).limit(1)), None)
        if run:
            latest[doc["_id"]] = {"id": run["_id"], "status": run.get("status"), "created_ts": run.get("created_ts")}
    return [{**_response(doc), "latest_run": latest.get(doc["_id"])} for doc in docs]


@router.post("/pipelines/validate")
def validate_pipeline(request: Request, body: Dict[str, Any] = Body(...)):
    """Check a pipeline definition (graph, trigger rules, params, that its jobs exist) without saving it."""
    domain, _ = _scope(request)
    try:
        spec = PipelineSpec.model_validate(body)
    except ValidationError as exc:
        return {"valid": False, "errors": [_error_text(e) for e in exc.errors()]}
    errors = _resolve_tasks(get_db(), spec, domain)
    return {"valid": not errors, "errors": errors, "order": engine.topo_order(engine.task_specs(spec.tasks))}


@router.post("/pipelines/")
def create_pipeline(request: Request, body: Dict[str, Any] = Body(...)):
    domain, _ = _scope(request)
    return _response(_save(get_db(), _parse_spec(body), domain, None))


@router.post("/pipelines/apply")
def apply_pipeline(request: Request, body: Dict[str, Any] = Body(...)):
    """Create the pipeline, or replace the one with the same name in the caller's domain (``hydra-ctl apply``)."""
    domain, _ = _scope(request)
    db = get_db()
    spec = _parse_spec(body)
    existing = db.pipelines.find_one({"name": spec.name, "domain": domain})
    doc = _save(db, spec, domain, existing)
    return {**_response(doc), "created": existing is None}


@router.get("/pipelines/{ref}")
def get_pipeline(ref: str, request: Request):
    return _response(_load_pipeline(get_db(), ref, request))


@router.put("/pipelines/{ref}")
def update_pipeline(ref: str, request: Request, body: Dict[str, Any] = Body(...)):
    db = get_db()
    existing = _load_pipeline(db, ref, request)
    return _response(_save(db, _parse_spec(body), existing.get("domain", "prod"), existing))


@router.delete("/pipelines/{ref}")
def delete_pipeline(ref: str, request: Request):
    """Delete a pipeline. Refused while one of its runs is in progress; its finished runs are kept."""
    db = get_db()
    doc = _load_pipeline(db, ref, request)
    active = db.pipeline_runs.count_documents(
        {"pipeline_id": doc["_id"], "status": {"$in": [engine.RUN_QUEUED, engine.RUN_RUNNING]}}
    )
    if active:
        raise HTTPException(status_code=409, detail=f"{active} run(s) of this pipeline are in progress; cancel them first")
    db.pipelines.delete_one({"_id": doc["_id"]})
    event_bus.publish("pipeline_deleted", {"pipeline_id": doc["_id"], "name": doc.get("name"), "domain": doc.get("domain")})
    return {"id": doc["_id"], "deleted": True}


@router.get("/pipelines/{ref}/graph")
def pipeline_graph(ref: str, request: Request):
    """Nodes and edges of the pipeline, upstream first, for drawing it."""
    doc = _load_pipeline(get_db(), ref, request)
    tasks = engine.task_specs(doc.get("tasks") or [])
    order = engine.topo_order(tasks)
    by_name = {t["name"]: t for t in tasks}
    return {
        "nodes": [
            {"id": n, "job": by_name[n]["job"], "job_id": by_name[n]["job_id"], "trigger_rule": by_name[n]["trigger_rule"]}
            for n in order
        ],
        "edges": [{"from": d, "to": t["name"]} for t in tasks for d in t["depends_on"]],
    }


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------


@router.post("/pipelines/{ref}/run")
def run_pipeline(ref: str, request: Request, body: PipelineRunRequest = Body(default=PipelineRunRequest())):
    """Start a pipeline run now (it waits as ``queued`` while the pipeline is at its ``max_active_runs``)."""
    db = get_db()
    doc = _load_pipeline(db, ref, request)
    run_id = pipelines.create_pipeline_run(
        get_redis(), db, doc, trigger="manual", params=body.params, requested_by=request_user(request)
    )
    status = (db.pipeline_runs.find_one({"_id": run_id}, {"status": 1}) or {}).get("status")
    return {"pipeline_id": doc["_id"], "pipeline_run_id": run_id, "status": status}


class PipelineBackfillRequest(BaseModel):
    start_date: str  # YYYY-MM-DD
    end_date: str  # YYYY-MM-DD
    params: Dict[str, str] = {}


@router.post("/pipelines/{ref}/backfill")
def backfill_pipeline(ref: str, body: PipelineBackfillRequest, request: Request):
    """One pipeline run per tick of the pipeline's schedule in the range (inclusive UTC days), or per day if it has none.

    The runs queue behind ``max_active_runs`` like any other and carry HYDRA_IS_BACKFILL=true.
    """
    db = get_db()
    doc = _load_pipeline(db, ref, request)
    try:
        start = date.fromisoformat(body.start_date.strip()[:10])
        end = date.fromisoformat(body.end_date.strip()[:10])
    except ValueError:
        raise HTTPException(status_code=422, detail="start_date and end_date must be in YYYY-MM-DD format")
    if end < start:
        raise HTTPException(status_code=422, detail="end_date must be >= start_date")
    if (end - start).days + 1 > _MAX_BACKFILL_DAYS:
        raise HTTPException(status_code=422, detail=f"backfill range exceeds maximum of {_MAX_BACKFILL_DAYS} days")
    try:
        params = PipelineRunRequest(params=body.params).params
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=[_error_text(e) for e in exc.errors()])
    params["HYDRA_IS_BACKFILL"] = "true"

    r = get_redis()
    user = request_user(request)
    run_ids: List[str] = []
    if doc.get("schedule"):
        schedule = ScheduleConfig.model_validate(doc["schedule"])
        range_start = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc)
        range_end = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        ticks = ticks_between(schedule, range_start, range_end, limit=_MAX_BACKFILL_RUNS + 1)
        if len(ticks) > _MAX_BACKFILL_RUNS:
            raise HTTPException(
                status_code=422,
                detail=f"backfill range covers more than {_MAX_BACKFILL_RUNS} of this pipeline's ticks; use a shorter range",
            )
        for tick in ticks:
            run_ids.append(
                pipelines.create_pipeline_run(r, db, doc, trigger="backfill", params=params, tick_ts=tick, requested_by=user)
            )
    else:
        day = start
        while day <= end:
            run_ids.append(
                pipelines.create_pipeline_run(
                    r, db, doc, trigger="backfill", params=params, execution_date=day.isoformat(), requested_by=user
                )
            )
            day += timedelta(days=1)
    return {"pipeline_id": doc["_id"], "queued_count": len(run_ids), "pipeline_run_ids": run_ids}


# ---------------------------------------------------------------------------
# Pipeline runs
# ---------------------------------------------------------------------------


def _run_response(db, doc: dict, with_task_runs: bool = False) -> dict:
    out = _response(doc)
    spec_tasks = (doc.get("spec") or {}).get("tasks") or []
    out["task_order"] = engine.topo_order(spec_tasks)
    counts: Dict[str, int] = {}
    for entry in (doc.get("tasks") or {}).values():
        counts[entry.get("state", engine.NONE)] = counts.get(entry.get("state", engine.NONE), 0) + 1
    out["task_counts"] = counts
    if with_task_runs:
        runs = pipelines.task_run_summaries(db, doc)
        for entry in (out.get("tasks") or {}).values():
            run = runs.get(entry.get("run_id"))
            if run:
                entry["run"] = {
                    "status": run.get("status"),
                    "start_ts": run.get("start_ts"),
                    "end_ts": run.get("end_ts"),
                    "returncode": run.get("returncode"),
                    "worker_id": run.get("worker_id"),
                    "retry_attempt": run.get("retry_attempt", 0),
                }
    return out


@router.get("/pipelines/{ref}/runs")
def list_pipeline_runs(ref: str, request: Request, limit: int = _DEFAULT_RUNS_LIMIT, status: Optional[str] = None):
    db = get_db()
    doc = _load_pipeline(db, ref, request)
    query: Dict[str, Any] = {"pipeline_id": doc["_id"]}
    if status:
        query["status"] = status
    limit = max(1, min(int(limit or _DEFAULT_RUNS_LIMIT), 500))
    runs = db.pipeline_runs.find(query, {"spec.params": 0}).sort("created_ts", -1).limit(limit)
    return [_run_response(db, run) for run in runs]


@router.get("/pipeline-runs/")
def list_all_pipeline_runs(request: Request, limit: int = _DEFAULT_RUNS_LIMIT, status: Optional[str] = None):
    db = get_db()
    domain, is_admin = _scope(request)
    forced = request.query_params.get("domain")
    query: Dict[str, Any] = {"domain": forced} if (is_admin and forced) else ({} if is_admin else {"domain": domain})
    if status:
        query["status"] = status
    limit = max(1, min(int(limit or _DEFAULT_RUNS_LIMIT), 500))
    return [_run_response(db, run) for run in db.pipeline_runs.find(query).sort("created_ts", -1).limit(limit)]


@router.get("/pipeline-runs/{pipeline_run_id}")
def get_pipeline_run(pipeline_run_id: str, request: Request):
    db = get_db()
    return _run_response(db, _load_pipeline_run(db, pipeline_run_id, request), with_task_runs=True)


@router.post("/pipeline-runs/{pipeline_run_id}/rerun")
def rerun_pipeline_run(pipeline_run_id: str, request: Request, body: PipelineRerunRequest = Body(default=PipelineRerunRequest())):
    """Run the failed tasks and everything downstream again, or ``from_task`` and everything downstream."""
    db = get_db()
    _load_pipeline_run(db, pipeline_run_id, request)
    try:
        reset = pipelines.rerun(get_redis(), db, pipeline_run_id, from_task=body.from_task)
    except pipelines.PipelineRunConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:  # from_task is not a task of this run
        raise HTTPException(status_code=422, detail=str(exc))
    status = (db.pipeline_runs.find_one({"_id": pipeline_run_id}, {"status": 1}) or {}).get("status")
    return {"pipeline_run_id": pipeline_run_id, "tasks": reset, "status": status}


@router.post("/pipeline-runs/{pipeline_run_id}/cancel")
def cancel_pipeline_run(pipeline_run_id: str, request: Request):
    """Stop a pipeline run: tasks not started are skipped; task runs already executing finish (or kill them)."""
    db = get_db()
    _load_pipeline_run(db, pipeline_run_id, request)
    try:
        result = pipelines.cancel(get_redis(), db, pipeline_run_id)
    except pipelines.PipelineRunConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"pipeline_run_id": pipeline_run_id, **result}
