"""Pipeline runs in the full edition (MongoDB ``pipelines`` and ``pipeline_runs``).

The decisions (when a task starts, when it can never start, the run's overall status, reruns) come from
``scheduler.utils.pipeline_engine``, shared with the lite edition. This module stores them and starts the task
runs through the ordinary run queue, so a task run is a normal ``job_runs`` document (with ``pipeline_run_id`` and
``pipeline_task``) that follows its job's priority, affinity, timeout and retries.

A pipeline run document::

    {_id, pipeline_id, pipeline_name, domain, status, trigger, params, tick_ts, execution_date,
     created_ts, started_ts, finished_ts, version, rerun_count,
     spec: {params, tasks: [{name, job, job_id, depends_on, trigger_rule, params}]},   # frozen at trigger time
     tasks: {<task name>: {state, run_id, reason, outputs, previous_run_ids, started_ts, finished_ts}}}

Every change goes through a compare-and-set on ``version``, so the run-event loop and the reconcile loop can both
move the same pipeline run forward without stepping on each other. Starting a task first records its run id on
the pipeline run and then queues the run under that id; if the scheduler stops in between, the next
:func:`advance` finds the task's run missing and queues it again.
"""

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pymongo.errors import DuplicateKeyError

from .event_bus import event_bus
from .utils import pipeline_engine as engine
from .utils import run_queue
from .utils.logging import setup_logging

log = setup_logging("scheduler.pipelines")

_CAS_ATTEMPTS = 8
# How long a just-recorded task run may be missing before advance() queues it again (the window between
# recording the run id and inserting the run document).
_MISSING_RUN_GRACE_SECONDS = 30


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_pipeline_run_id() -> str:
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Creating and starting pipeline runs
# ---------------------------------------------------------------------------


def build_pipeline_run(
    pipeline: dict,
    *,
    trigger: str,
    params: Optional[Dict[str, str]] = None,
    tick_ts: Any = None,
    execution_date: Optional[str] = None,
    run_id: Optional[str] = None,
    requested_by: Optional[str] = None,
) -> dict:
    tasks = engine.task_specs(pipeline.get("tasks") or [])
    now = _now()
    return {
        "_id": run_id or new_pipeline_run_id(),
        "pipeline_id": pipeline["_id"],
        "pipeline_name": pipeline.get("name", ""),
        "domain": pipeline.get("domain", "prod"),
        "status": engine.RUN_QUEUED,
        "trigger": trigger,
        "params": {str(k): str(v) for k, v in (params or {}).items()},
        "tick_ts": run_queue.to_datetime(tick_ts),
        "execution_date": execution_date,
        "requested_by": requested_by,
        "created_ts": now,
        "started_ts": None,
        "finished_ts": None,
        "version": 0,
        "rerun_count": 0,
        "spec": {"params": dict(pipeline.get("params") or {}), "tasks": tasks},
        "tasks": {
            t["name"]: {"state": engine.NONE, "run_id": None, "reason": None, "outputs": {}, "previous_run_ids": []}
            for t in tasks
        },
    }


def create_pipeline_run(r, db, pipeline: dict, *, trigger: str, **kwargs) -> str:
    """Record a pipeline run (``queued``) and start it if the pipeline has a free slot. Returns its id."""
    doc = build_pipeline_run(pipeline, trigger=trigger, **kwargs)
    db.pipeline_runs.insert_one(doc)
    event_bus.publish(
        "pipeline_run_created",
        {"pipeline_id": pipeline["_id"], "pipeline_run_id": doc["_id"], "domain": doc["domain"], "trigger": trigger},
    )
    start_queued_runs(r, db, pipeline["_id"])
    return doc["_id"]


def start_queued_runs(r, db, pipeline_id: str) -> int:
    """Start the oldest queued runs of a pipeline while it is under its ``max_active_runs``. Returns runs started."""
    pipeline = db.pipelines.find_one({"_id": pipeline_id}, {"max_active_runs": 1})
    limit = int((pipeline or {}).get("max_active_runs") or 1)
    started = 0
    while True:
        active = db.pipeline_runs.count_documents({"pipeline_id": pipeline_id, "status": engine.RUN_RUNNING})
        if active >= limit:
            break
        nxt = next(
            iter(
                db.pipeline_runs.find({"pipeline_id": pipeline_id, "status": engine.RUN_QUEUED})
                .sort("created_ts", 1)
                .limit(1)
            ),
            None,
        )
        if nxt is None:
            break
        res = db.pipeline_runs.update_one(
            {"_id": nxt["_id"], "status": engine.RUN_QUEUED, "version": nxt.get("version", 0)},
            {"$set": {"status": engine.RUN_RUNNING, "started_ts": nxt.get("started_ts") or _now()}, "$inc": {"version": 1}},
        )
        if res.modified_count:
            started += 1
            advance(r, db, nxt["_id"])
    return started


# ---------------------------------------------------------------------------
# Moving a pipeline run forward
# ---------------------------------------------------------------------------


def _latest_run(db, run_id: str) -> Optional[dict]:
    """The task run behind ``run_id``, following retries (a retry run's ``retry_of`` names the run it retries)."""
    projection = {"status": 1, "retry_of": 1, "completion_reason": 1, "completion_followup": 1}
    run = db.job_runs.find_one({"_id": run_id}, projection)
    seen = {run_id}
    while run is not None and run.get("status") in ("failed", "timed_out"):
        nxt = db.job_runs.find_one({"retry_of": run["_id"]}, projection)
        if nxt is None or nxt["_id"] in seen:
            followup = run.get("completion_followup") or {}
            # The terminal update and the promise to create a retry are atomic. Do not
            # settle this task as failed while that retry is still owed, including in
            # reconciliation (which runs concurrently with event ingestion).
            if followup.get("action") == "retry" and followup.get("phase") == "post" and followup.get("next_at"):
                return {**run, "status": run_queue.RUNNING}
            break
        seen.add(nxt["_id"])
        run = nxt
    return run


def _observe_tasks(db, doc: dict) -> tuple[Dict[str, dict], List[str]]:
    """Task entries refreshed from their runs, and the tasks whose recorded run is missing (to queue again)."""
    tasks = {name: dict(entry) for name, entry in (doc.get("tasks") or {}).items()}
    requeue: List[str] = []
    now = _now()
    for name, entry in tasks.items():
        if entry.get("state") not in engine.TASK_ACTIVE or not entry.get("run_id"):
            continue
        run = _latest_run(db, entry["run_id"])
        if run is None:
            queued_at = run_queue.to_datetime(entry.get("queued_ts"))
            if queued_at is None or (now - queued_at).total_seconds() >= _MISSING_RUN_GRACE_SECONDS:
                requeue.append(name)
            continue
        if run["_id"] != entry["run_id"]:
            entry["previous_run_ids"] = list(entry.get("previous_run_ids") or []) + [entry["run_id"]]
            entry["run_id"] = run["_id"]
        state = engine.task_state_for_run(run.get("status"))
        if state != entry.get("state"):
            entry["state"] = state
            if state == engine.RUNNING and not entry.get("started_ts"):
                entry["started_ts"] = now
            if state in engine.TASK_TERMINAL:
                entry["finished_ts"] = now
                if state == engine.FAILED:
                    entry["reason"] = run.get("completion_reason") or "the task's run failed"
    return tasks, requeue


def advance(r, db, pipeline_run_id: str) -> Optional[str]:
    """Bring a running pipeline run up to date with its task runs and start whatever may start now.

    Returns the pipeline run's status afterwards (``None`` if it does not exist).
    """
    for _ in range(_CAS_ATTEMPTS):
        doc = db.pipeline_runs.find_one({"_id": pipeline_run_id})
        if doc is None:
            return None
        if doc.get("status") != engine.RUN_RUNNING:
            return doc.get("status")
        spec_tasks = (doc.get("spec") or {}).get("tasks") or []
        by_name = {t["name"]: t for t in spec_tasks}
        tasks, requeue = _observe_tasks(db, doc)

        now = _now()
        to_queue: List[tuple[str, str, dict]] = []  # (task name, run id, job)
        jobs: Dict[str, Optional[dict]] = {}
        while True:
            step = engine.next_step(spec_tasks, {n: e.get("state", engine.NONE) for n, e in tasks.items()})
            vanished = False
            for name in step.start + requeue:
                job_id = by_name[name].get("job_id")
                if job_id not in jobs:
                    jobs[job_id] = db.job_definitions.find_one({"_id": job_id}) if job_id else None
                if jobs[job_id] is None and tasks[name].get("state") != engine.FAILED:
                    tasks[name].update(
                        state=engine.FAILED, reason=f"job {by_name[name].get('job')!r} no longer exists", finished_ts=now
                    )
                    vanished = True
            requeue = [n for n in requeue if tasks[n]["state"] != engine.FAILED]
            if not vanished:
                break  # a failed task can settle more of the graph: look again with it
        for name in step.start + requeue:
            run_id = tasks[name].get("run_id") if name in requeue else run_queue.new_run_id()
            tasks[name].update(state=engine.QUEUED, run_id=run_id, queued_ts=now, reason=None)
            to_queue.append((name, run_id, jobs[by_name[name].get("job_id")]))
        for name, state in step.settle.items():
            tasks[name].update(state=state, finished_ts=now, reason=_settle_reason(state, by_name[name], tasks))

        status = engine.rollup({n: e["state"] for n, e in tasks.items()})
        update = {"tasks": tasks, "status": status}
        if status in engine.PIPELINE_RUN_TERMINAL:
            update["finished_ts"] = now
        res = db.pipeline_runs.update_one(
            {"_id": pipeline_run_id, "version": doc.get("version", 0), "status": engine.RUN_RUNNING},
            {"$set": update, "$inc": {"version": 1}},
        )
        if not res.modified_count:
            continue  # someone else moved it; look again

        for name, run_id, job in to_queue:
            _queue_task_run(r, db, doc, by_name[name], run_id, job, tasks)
        if status in engine.PIPELINE_RUN_TERMINAL:
            event_bus.publish(
                "pipeline_run_finished",
                {
                    "pipeline_id": doc["pipeline_id"],
                    "pipeline_run_id": pipeline_run_id,
                    "domain": doc.get("domain", "prod"),
                    "status": status,
                },
            )
            log.info("Pipeline run %s of %s finished: %s", pipeline_run_id, doc.get("pipeline_name"), status)
            start_queued_runs(r, db, doc["pipeline_id"])
        return status
    log.warning(
        "Pipeline run %s: gave up after %d concurrent updates; the reconcile loop will retry", pipeline_run_id, _CAS_ATTEMPTS
    )
    return None


def _settle_reason(state: str, spec: dict, tasks: Dict[str, dict]) -> str:
    ups = ", ".join(f"{d} {tasks[d]['state']}" for d in spec.get("depends_on") or [] if d in tasks)
    rule = spec.get("trigger_rule") or "all_success"
    if state == engine.UPSTREAM_FAILED:
        return f"not started: trigger rule {rule} cannot be met ({ups})"
    return f"skipped: trigger rule {rule} cannot be met ({ups})"


def _queue_task_run(r, db, doc: dict, spec: dict, run_id: str, job: dict, tasks: Dict[str, dict]) -> None:
    outputs = {name: entry.get("outputs") or {} for name, entry in tasks.items()}
    params = engine.task_params(
        pipeline_name=doc.get("pipeline_name", ""),
        pipeline_run_id=doc["_id"],
        task=spec,
        pipeline_params=(doc.get("spec") or {}).get("params"),
        run_params=doc.get("params"),
        upstream_outputs=engine.upstream_outputs(spec, outputs),
    )
    try:
        run_queue.enqueue_run(
            r,
            db,
            job,
            reason=f"pipeline:{doc.get('pipeline_name', '')}",
            domain=doc.get("domain") or job.get("domain", "prod"),
            params=params,
            tick_ts=doc.get("tick_ts"),
            execution_date=doc.get("execution_date"),
            run_id=run_id,
            extra={
                "pipeline_id": doc["pipeline_id"],
                "pipeline_run_id": doc["_id"],
                "pipeline_task": spec["name"],
            },
        )
    except DuplicateKeyError:
        pass  # queued by a concurrent advance()
    event_bus.publish(
        "pipeline_task_queued",
        {"pipeline_run_id": doc["_id"], "task": spec["name"], "run_id": run_id, "domain": doc.get("domain", "prod")},
    )


# ---------------------------------------------------------------------------
# Hooks called by the run-event loop
# ---------------------------------------------------------------------------


def on_task_run_changed(r, db, run: Optional[dict], *, raise_on_error: bool = False) -> None:
    """A task run started or finished: move its pipeline run forward."""
    if isinstance(run, dict) and isinstance(run.get("pipeline_run_id"), str):
        try:
            advance(r, db, run["pipeline_run_id"])
        except Exception:
            if raise_on_error:
                raise
            log.exception("Could not advance pipeline run %s", run.get("pipeline_run_id"))


def replace_task_run(db, run: dict, new_run_id: str) -> None:
    """A worker from before protocol 1.1 ran a task under its own run id: point the task at that run."""
    prun_id, task = run.get("pipeline_run_id"), run.get("pipeline_task")
    if not prun_id or not task:
        return
    db.pipeline_runs.update_one(
        {"_id": prun_id, f"tasks.{task}.run_id": run["_id"]},
        {"$set": {f"tasks.{task}.run_id": new_run_id}, "$inc": {"version": 1}},
    )


def record_output(db, run_id: str, name: str, metadata: Any) -> Optional[str]:
    """Keep an artifact a task run emitted as one of its outputs. Returns why it was refused, if it was."""
    run = db.job_runs.find_one({"_id": run_id}, {"pipeline_run_id": 1, "pipeline_task": 1})
    if not isinstance(run, dict) or not isinstance(run.get("pipeline_run_id"), str) or not run.get("pipeline_task"):
        return None
    prun_id, task = run["pipeline_run_id"], run["pipeline_task"]
    for _ in range(_CAS_ATTEMPTS):
        doc = db.pipeline_runs.find_one({"_id": prun_id}, {"version": 1, f"tasks.{task}": 1})
        if not doc or task not in (doc.get("tasks") or {}):
            return None
        entry = doc["tasks"][task]
        outputs, refused = engine.add_output(entry.get("outputs") or {}, name, metadata)
        if refused:
            log.warning("Pipeline run %s task %s: %s", prun_id, task, refused)
            db.pipeline_runs.update_one(
                {"_id": prun_id}, {"$push": {f"tasks.{task}.output_warnings": {"$each": [refused], "$slice": -10}}}
            )
            return refused
        res = db.pipeline_runs.update_one(
            {"_id": prun_id, "version": doc.get("version", 0)},
            {"$set": {f"tasks.{task}.outputs": outputs}, "$inc": {"version": 1}},
        )
        if res.modified_count:
            return None
    return "could not record the output (too many concurrent updates)"


# ---------------------------------------------------------------------------
# Rerun and cancel
# ---------------------------------------------------------------------------


class PipelineRunConflict(Exception):
    pass


def rerun(r, db, pipeline_run_id: str, from_task: Optional[str] = None) -> List[str]:
    """Reset the failed tasks (or ``from_task``) and everything downstream, and run them again. Returns the tasks reset.

    Only a finished pipeline run can be rerun. It goes back to ``queued`` and starts when the pipeline has a free
    slot. The earlier runs of a reset task stay in its ``previous_run_ids``.
    """
    for _ in range(_CAS_ATTEMPTS):
        doc = db.pipeline_runs.find_one({"_id": pipeline_run_id})
        if doc is None:
            raise KeyError(pipeline_run_id)
        if doc.get("status") not in engine.PIPELINE_RUN_TERMINAL:
            raise PipelineRunConflict("the pipeline run is still in progress; wait for it to finish or cancel it")
        spec_tasks = (doc.get("spec") or {}).get("tasks") or []
        tasks = {n: dict(e) for n, e in (doc.get("tasks") or {}).items()}
        try:
            reset = engine.rerun_tasks(spec_tasks, {n: e.get("state") for n, e in tasks.items()}, from_task)
        except ValueError as exc:
            raise PipelineRunConflict(str(exc)) from exc
        if not reset:
            raise PipelineRunConflict("no task failed, so there is nothing to rerun; name a task to rerun from")
        for name in reset:
            entry = tasks[name]
            previous = list(entry.get("previous_run_ids") or [])
            if entry.get("run_id"):
                previous.append(entry["run_id"])
            tasks[name] = {"state": engine.NONE, "run_id": None, "reason": None, "outputs": {}, "previous_run_ids": previous}
        res = db.pipeline_runs.update_one(
            {"_id": pipeline_run_id, "version": doc.get("version", 0)},
            {
                "$set": {"tasks": tasks, "status": engine.RUN_QUEUED, "finished_ts": None},
                "$inc": {"version": 1, "rerun_count": 1},
            },
        )
        if res.modified_count:
            event_bus.publish(
                "pipeline_run_rerun",
                {"pipeline_run_id": pipeline_run_id, "tasks": sorted(reset), "domain": doc.get("domain", "prod")},
            )
            start_queued_runs(r, db, doc["pipeline_id"])
            return [n for n in engine.topo_order(spec_tasks) if n in reset]
    raise PipelineRunConflict("the pipeline run changed while it was being reset; try again")


def cancel(r, db, pipeline_run_id: str) -> dict:
    """Stop a pipeline run: tasks not started are skipped and task runs still waiting for a worker are dropped.

    Task runs already executing are left to finish (stop one with ``POST /runs/{id}/kill``). Returns counts.
    """
    for _ in range(_CAS_ATTEMPTS):
        doc = db.pipeline_runs.find_one({"_id": pipeline_run_id})
        if doc is None:
            raise KeyError(pipeline_run_id)
        if doc.get("status") in engine.PIPELINE_RUN_TERMINAL:
            raise PipelineRunConflict(f"the pipeline run already finished ({doc.get('status')})")
        tasks = {n: dict(e) for n, e in (doc.get("tasks") or {}).items()}
        now = _now()
        dropped: List[str] = []
        for name, entry in tasks.items():
            if entry.get("state") == engine.NONE:
                entry.update(state=engine.SKIPPED, reason="pipeline run cancelled", finished_ts=now)
            elif entry.get("state") == engine.QUEUED and entry.get("run_id"):
                dropped.append(name)
        res = db.pipeline_runs.update_one(
            {"_id": pipeline_run_id, "version": doc.get("version", 0)},
            {"$set": {"tasks": tasks, "status": engine.RUN_CANCELLED, "finished_ts": now}, "$inc": {"version": 1}},
        )
        if not res.modified_count:
            continue
        removed = 0
        domain = doc.get("domain", "prod")
        for name in dropped:
            run_id = tasks[name]["run_id"]
            run = _latest_run(db, run_id) or {"_id": run_id}
            try:
                r.zrem(run_queue.pending_key(domain), run["_id"])
                r.zrem(run_queue.delayed_key(domain), run["_id"])
            except Exception:
                pass
            if db.job_runs.update_one(
                {"_id": run["_id"], "status": run_queue.PENDING},
                {"$set": {"status": "failed", "completion_reason": "pipeline run cancelled", "end_ts": now}},
            ).modified_count:
                removed += 1
                db.pipeline_runs.update_one(
                    {"_id": pipeline_run_id},
                    {"$set": {f"tasks.{name}.state": engine.SKIPPED, f"tasks.{name}.reason": "pipeline run cancelled"}},
                )
        event_bus.publish(
            "pipeline_run_finished",
            {
                "pipeline_id": doc["pipeline_id"],
                "pipeline_run_id": pipeline_run_id,
                "domain": domain,
                "status": engine.RUN_CANCELLED,
            },
        )
        start_queued_runs(r, db, doc["pipeline_id"])
        return {"cancelled": True, "queued_task_runs_dropped": removed}
    raise PipelineRunConflict("the pipeline run changed while it was being cancelled; try again")


# ---------------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------------


def reconcile(r, db, limit: int = 200) -> int:
    """Advance every running pipeline run and start queued ones that have a free slot. Returns runs looked at.

    The run-event loop advances a pipeline run whenever one of its task runs changes; this catches anything that
    slipped through (a scheduler restart mid-update, a task run Redis lost, a deleted job).
    """
    seen = 0
    for doc in db.pipeline_runs.find({"status": engine.RUN_RUNNING}, {"_id": 1}).limit(limit):
        advance(r, db, doc["_id"])
        seen += 1
    pipeline_ids = db.pipeline_runs.distinct("pipeline_id", {"status": engine.RUN_QUEUED})
    for pipeline_id in pipeline_ids[:limit]:
        start_queued_runs(r, db, pipeline_id)
    return seen


def task_run_summaries(db, doc: dict) -> Dict[str, dict]:
    """Status, times and return code of each task's current run, for the API."""
    run_ids = [e.get("run_id") for e in (doc.get("tasks") or {}).values() if e.get("run_id")]
    if not run_ids:
        return {}
    runs = db.job_runs.find(
        {"_id": {"$in": run_ids}},
        {"status": 1, "start_ts": 1, "end_ts": 1, "returncode": 1, "worker_id": 1, "retry_attempt": 1, "completion_reason": 1},
    )
    return {run["_id"]: run for run in runs}
