"""Pipelines API for the lite daemon: the same paths and shapes as the full edition's ``scheduler/api/pipelines.py``."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import Body, FastAPI, HTTPException
from pydantic import BaseModel, ValidationError

from hydra_common.execution_mode import SANDBOX_PIPELINE_ERROR, SANDBOXED
from scheduler.models.job_definition import ScheduleConfig
from scheduler.models.pipeline import PipelineRerunRequest, PipelineRunRequest, PipelineSpec
from scheduler.utils import pipeline_engine as engine
from scheduler.utils.schedule import initialize_schedule, ticks_between

from ..pipelines import PipelineRunConflict
from ..store import DuplicateJobName, NotFound

_MAX_BACKFILL_DAYS = 366
_MAX_BACKFILL_RUNS = 1000
_DEFAULT_RUNS_LIMIT = 50


class PipelineBackfillRequest(BaseModel):
    start_date: str  # YYYY-MM-DD
    end_date: str  # YYYY-MM-DD
    params: Dict[str, str] = {}


def _error_text(error: dict) -> str:
    loc = ".".join(str(p) for p in error.get("loc") or () if p != "__root__")
    msg = str(error.get("msg", "invalid")).removeprefix("Value error, ")
    return f"{loc}: {msg}" if loc else msg


def _response(doc: dict) -> dict:
    out = dict(doc)
    out["id"] = out.pop("_id")
    return out


def register_pipelines(app: FastAPI, daemon) -> None:
    store = daemon.store
    pipelines = daemon.lifecycle.pipelines

    def pipeline_or_404(ref: str) -> dict:
        try:
            return store.get_pipeline(ref)
        except NotFound:
            raise HTTPException(404, "pipeline not found") from None

    def prun_or_404(prun_id: str) -> dict:
        try:
            return pipelines.view(prun_id)
        except NotFound:
            raise HTTPException(404, "pipeline run not found") from None

    def parse(body: Any) -> PipelineSpec:
        try:
            return PipelineSpec.model_validate(body)
        except ValidationError as exc:
            raise HTTPException(422, [_error_text(e) for e in exc.errors()]) from None

    def resolve(spec: PipelineSpec) -> List[str]:
        errors: List[str] = []
        for task in spec.tasks:
            job = None
            for lookup in (store.get_job, store.get_job_by_name):
                try:
                    job = lookup(task.job)
                    break
                except NotFound:
                    continue
            if job is None:
                errors.append(f"task {task.name!r}: no job named {task.job!r}")
                continue
            if job.get("execution_mode") == SANDBOXED:
                errors.append(f"task {task.name!r}: {SANDBOX_PIPELINE_ERROR}")
                continue
            task.job_id = job["_id"]
        return errors

    def schedule_for(spec: PipelineSpec, previous: Optional[dict]) -> Optional[dict]:
        if spec.schedule is None:
            return None
        schedule = spec.schedule
        prev = (previous or {}).get("schedule") or {}
        unchanged = prev and all(
            prev.get(k) == getattr(schedule, k) for k in ("mode", "cron", "interval_seconds", "timezone", "enabled")
        )
        if unchanged and prev.get("next_run_at"):
            return schedule.model_copy(update={"next_run_at": prev["next_run_at"]}).model_dump(mode="json")
        return initialize_schedule(schedule.model_copy(update={"next_run_at": None}), datetime.now(timezone.utc)).model_dump(
            mode="json"
        )

    def save(spec: PipelineSpec, existing: Optional[dict]) -> tuple[dict, bool]:
        errors = resolve(spec)
        if errors:
            raise HTTPException(422, errors)
        body = spec.model_dump(by_alias=True, mode="json")
        body["schedule"] = schedule_for(spec, existing)
        try:
            return store.save_pipeline(body, existing["_id"] if existing else None)
        except DuplicateJobName:
            raise HTTPException(409, f"a pipeline named {spec.name!r} already exists") from None

    def run_response(doc: dict, with_task_runs: bool = False) -> dict:
        out = _response(doc)
        out["task_order"] = engine.topo_order((doc.get("spec") or {}).get("tasks") or [])
        counts: Dict[str, int] = {}
        for entry in (doc.get("tasks") or {}).values():
            state = entry.get("state", engine.NONE)
            counts[state] = counts.get(state, 0) + 1
        out["task_counts"] = counts
        if with_task_runs:
            for entry in (out.get("tasks") or {}).values():
                run = store.find_run(entry["run_id"]) if entry.get("run_id") else None
                if run:
                    entry["run"] = {
                        "status": run["status"],
                        "start_ts": run.get("start_ts"),
                        "end_ts": run.get("end_ts"),
                        "returncode": run.get("returncode"),
                        "worker_id": run.get("worker_id"),
                        "retry_attempt": run.get("retry_attempt", 0),
                    }
        return out

    # ---------------------------------------------------------- definitions
    @app.get("/pipelines/")
    def list_pipelines():
        out = []
        for doc in store.list_pipelines():
            latest = store.list_pipeline_runs(doc["_id"], limit=1)
            out.append(
                {
                    **_response(doc),
                    "latest_run": (
                        {"id": latest[0]["id"], "status": latest[0]["status"], "created_ts": latest[0]["created_ts"]}
                        if latest
                        else None
                    ),
                }
            )
        return out

    @app.post("/pipelines/validate")
    def validate_pipeline(body: Dict[str, Any] = Body(...)):
        try:
            spec = PipelineSpec.model_validate(body)
        except ValidationError as exc:
            return {"valid": False, "errors": [_error_text(e) for e in exc.errors()]}
        errors = resolve(spec)
        return {"valid": not errors, "errors": errors, "order": engine.topo_order(engine.task_specs(spec.tasks))}

    @app.post("/pipelines/")
    def create_pipeline(body: Dict[str, Any] = Body(...)):
        doc, _ = save(parse(body), None)
        return _response(doc)

    @app.post("/pipelines/apply")
    def apply_pipeline(body: Dict[str, Any] = Body(...)):
        """Create the pipeline, or replace the one with the same name (re-applying a file keeps its next tick)."""
        spec = parse(body)
        try:
            existing = store.get_pipeline(spec.name)
        except NotFound:
            existing = None
        doc, created = save(spec, existing)
        return {**_response(doc), "created": created}

    @app.get("/pipelines/{ref}")
    def get_pipeline(ref: str):
        return _response(pipeline_or_404(ref))

    @app.put("/pipelines/{ref}")
    def update_pipeline(ref: str, body: Dict[str, Any] = Body(...)):
        existing = pipeline_or_404(ref)
        doc, _ = save(parse(body), existing)
        return _response(doc)

    @app.delete("/pipelines/{ref}")
    def delete_pipeline(ref: str):
        doc = pipeline_or_404(ref)
        active = store.count_pipeline_runs(doc["_id"], engine.RUN_QUEUED) + store.count_pipeline_runs(
            doc["_id"], engine.RUN_RUNNING
        )
        if active:
            raise HTTPException(409, f"{active} run(s) of this pipeline are in progress; cancel them first")
        store.delete_pipeline(doc["_id"])
        return {"id": doc["_id"], "deleted": True}

    @app.get("/pipelines/{ref}/graph")
    def pipeline_graph(ref: str):
        doc = pipeline_or_404(ref)
        tasks = engine.task_specs(doc.get("tasks") or [])
        by_name = {t["name"]: t for t in tasks}
        return {
            "nodes": [
                {"id": n, "job": by_name[n]["job"], "job_id": by_name[n]["job_id"], "trigger_rule": by_name[n]["trigger_rule"]}
                for n in engine.topo_order(tasks)
            ],
            "edges": [{"from": d, "to": t["name"]} for t in tasks for d in t["depends_on"]],
        }

    # -------------------------------------------------------------- triggers
    @app.post("/pipelines/{ref}/run")
    def run_pipeline(ref: str, body: PipelineRunRequest = Body(default=PipelineRunRequest())):
        doc = pipeline_or_404(ref)
        prun_id = pipelines.create_run(doc, trigger="manual", params=body.params)
        return {"pipeline_id": doc["_id"], "pipeline_run_id": prun_id, "status": store.get_pipeline_run(prun_id)["status"]}

    @app.post("/pipelines/{ref}/backfill")
    def backfill_pipeline(ref: str, body: PipelineBackfillRequest):
        doc = pipeline_or_404(ref)
        try:
            start = date.fromisoformat(body.start_date.strip()[:10])
            end = date.fromisoformat(body.end_date.strip()[:10])
        except ValueError:
            raise HTTPException(422, "start_date and end_date must be in YYYY-MM-DD format") from None
        if end < start:
            raise HTTPException(422, "end_date must be >= start_date")
        if (end - start).days + 1 > _MAX_BACKFILL_DAYS:
            raise HTTPException(422, f"backfill range exceeds maximum of {_MAX_BACKFILL_DAYS} days")
        try:
            params = PipelineRunRequest(params=body.params).params
        except ValidationError as exc:
            raise HTTPException(422, [_error_text(e) for e in exc.errors()]) from None
        params["HYDRA_IS_BACKFILL"] = "true"
        run_ids: List[str] = []
        if doc.get("schedule"):
            schedule = ScheduleConfig.model_validate(doc["schedule"])
            range_start = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc)
            range_end = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
            ticks = ticks_between(schedule, range_start, range_end, limit=_MAX_BACKFILL_RUNS + 1)
            if len(ticks) > _MAX_BACKFILL_RUNS:
                raise HTTPException(
                    422, f"backfill range covers more than {_MAX_BACKFILL_RUNS} of this pipeline's ticks; use a shorter range"
                )
            for tick in ticks:
                run_ids.append(pipelines.create_run(doc, trigger="backfill", params=params, tick_ts=tick))
        else:
            day = start
            while day <= end:
                run_ids.append(pipelines.create_run(doc, trigger="backfill", params=params, execution_date=day.isoformat()))
                day += timedelta(days=1)
        return {"pipeline_id": doc["_id"], "queued_count": len(run_ids), "pipeline_run_ids": run_ids}

    # --------------------------------------------------------- pipeline runs
    def clamp(limit: int) -> int:
        return max(1, min(int(limit or _DEFAULT_RUNS_LIMIT), 500))

    @app.get("/pipelines/{ref}/runs")
    def list_runs_of_pipeline(ref: str, limit: int = _DEFAULT_RUNS_LIMIT, status: Optional[str] = None):
        doc = pipeline_or_404(ref)
        return [run_response(r) for r in store.list_pipeline_runs(doc["_id"], status, limit=clamp(limit))]

    @app.get("/pipeline-runs/")
    def list_all_pipeline_runs(limit: int = _DEFAULT_RUNS_LIMIT, status: Optional[str] = None):
        return [run_response(r) for r in store.list_pipeline_runs(None, status, limit=clamp(limit))]

    @app.get("/pipeline-runs/{pipeline_run_id}")
    def get_pipeline_run(pipeline_run_id: str):
        return run_response(prun_or_404(pipeline_run_id), with_task_runs=True)

    @app.post("/pipeline-runs/{pipeline_run_id}/rerun")
    def rerun_pipeline_run(pipeline_run_id: str, body: PipelineRerunRequest = Body(default=PipelineRerunRequest())):
        prun_or_404(pipeline_run_id)
        try:
            reset = pipelines.rerun(pipeline_run_id, from_task=body.from_task)
        except PipelineRunConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"pipeline_run_id": pipeline_run_id, "tasks": reset, "status": store.get_pipeline_run(pipeline_run_id)["status"]}

    @app.post("/pipeline-runs/{pipeline_run_id}/cancel")
    def cancel_pipeline_run(pipeline_run_id: str):
        prun_or_404(pipeline_run_id)
        try:
            result = pipelines.cancel(pipeline_run_id)
        except PipelineRunConflict as exc:
            raise HTTPException(409, str(exc)) from None
        return {"pipeline_run_id": pipeline_run_id, **result}
