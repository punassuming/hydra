"""Pipeline runs for the lite edition, on the SQLite store.

The rules (when a task may start, what a pipeline run's status is, which tasks a rerun resets, what params a task
run gets) are the full edition's, in ``scheduler.utils.pipeline_engine``; this module only applies them to the
store. The daemon is one process, so a read-modify-write of a pipeline run is made safe by holding the store's lock
rather than by the full edition's version compare-and-set.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from scheduler.models.job_definition import ScheduleConfig
from scheduler.utils import pipeline_engine as engine
from scheduler.utils.schedule import plan_ticks, select_ticks

from .store import NotFound, Store
from .store.store import iso, norm_ts, now_utc, run_date_params

_SCHEDULED_NAMESPACE = uuid.UUID("9c3e6a10-5b7d-4e2a-8f41-2d6b7a0c9e13")


def scheduled_pipeline_run_id(pipeline_id: str, tick: datetime) -> str:
    """The fixed id of ``pipeline_id``'s run for schedule tick ``tick``."""
    when = tick if tick.tzinfo else tick.replace(tzinfo=timezone.utc)
    return uuid.uuid5(_SCHEDULED_NAMESPACE, f"{pipeline_id}|{when.astimezone(timezone.utc).isoformat()}").hex

log = logging.getLogger("hydra_lite.pipelines")


class PipelineRunConflict(Exception):
    pass


def _to_dt(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, datetime):
        return value
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Pipelines:
    def __init__(self, store: Store, wake: Optional[threading.Event] = None):
        self.store = store
        self.wake = wake or threading.Event()

    # ------------------------------------------------------------- create / start
    def create_run(
        self,
        pipeline: dict,
        trigger: str = "manual",
        params: Optional[dict] = None,
        tick_ts: Optional[datetime] = None,
        execution_date: Optional[str] = None,
        extra_params: Optional[dict] = None,
        run_id: Optional[str] = None,
    ) -> str:
        """Record a pipeline run (``queued``) and start it if the pipeline is under its ``max_active_runs``."""
        tasks = engine.task_specs(pipeline.get("tasks") or [])
        run_params = {str(k): str(v) for k, v in (params or {}).items()}
        run_params.update({str(k): str(v) for k, v in (extra_params or {}).items()})
        tick = _to_dt(tick_ts)
        doc = {
            "id": run_id or uuid.uuid4().hex,
            "pipeline_id": pipeline["_id"],
            "pipeline_name": pipeline.get("name", ""),
            "status": engine.RUN_QUEUED,
            "trigger": trigger,
            "params": run_params,
            "tick_ts": iso(tick) if tick else None,
            "execution_date": execution_date or (tick.date().isoformat() if tick else None),
            "created_ts": iso(now_utc()),
            "started_ts": None,
            "finished_ts": None,
            "rerun_count": 0,
            "spec": {"params": dict(pipeline.get("params") or {}), "tasks": tasks},
            "tasks": {
                t["name"]: {"state": engine.NONE, "run_id": None, "reason": None, "outputs": {}, "previous_run_ids": []}
                for t in tasks
            },
        }
        self.store.insert_pipeline_run(doc)
        self.start_queued(pipeline["_id"])
        return doc["id"]

    def _exists(self, pipeline_run_id: str) -> bool:
        try:
            self.store.get_pipeline_run(pipeline_run_id)
            return True
        except NotFound:
            return False

    def start_queued(self, pipeline_id: str) -> int:
        """Start the oldest queued runs of a pipeline while it is under its ``max_active_runs``."""
        started = 0
        with self.store.lock:
            try:
                limit = int(self.store.get_pipeline(pipeline_id).get("max_active_runs") or 1)
            except NotFound:
                limit = 1
            while self.store.count_pipeline_runs(pipeline_id, engine.RUN_RUNNING) < limit:
                queued = self.store.list_pipeline_runs(pipeline_id, engine.RUN_QUEUED, limit=1, oldest_first=True)
                if not queued:
                    break
                prun = queued[0]
                self.store.update_pipeline_run(
                    prun["id"], {"status": engine.RUN_RUNNING, "started_ts": prun.get("started_ts") or iso(now_utc())}
                )
                started += 1
                self.advance(prun["id"])
        return started

    # -------------------------------------------------------------------- advance
    def _latest_run(self, run_id: str) -> Optional[dict]:
        run = self.store.find_run(run_id)
        seen = {run_id}
        while run is not None and run["status"] in ("failed", "timed_out"):
            nxt = self.store.retry_of(run["id"])
            if nxt is None or nxt["id"] in seen:
                break
            seen.add(nxt["id"])
            run = nxt
        return run

    def _observe(self, doc: dict) -> dict:
        """Task entries refreshed from their runs (following retries)."""
        tasks = {name: dict(entry) for name, entry in (doc.get("tasks") or {}).items()}
        now = iso(now_utc())
        for entry in tasks.values():
            if entry.get("state") not in engine.TASK_ACTIVE or not entry.get("run_id"):
                continue
            run = self._latest_run(entry["run_id"])
            if run is None:
                entry.update(state=engine.FAILED, reason="the task's run record is gone", finished_ts=now)
                continue
            if run["id"] != entry["run_id"]:
                entry["previous_run_ids"] = list(entry.get("previous_run_ids") or []) + [entry["run_id"]]
                entry["run_id"] = run["id"]
            state = engine.task_state_for_run(run["status"])
            if state != entry.get("state"):
                entry["state"] = state
                if state == engine.RUNNING and not entry.get("started_ts"):
                    entry["started_ts"] = now
                if state in engine.TASK_TERMINAL:
                    entry["finished_ts"] = now
                    if state == engine.FAILED:
                        entry["reason"] = run.get("completion_reason") or "the task's run failed"
        return tasks

    def _job(self, spec: dict) -> Optional[dict]:
        for ref in (spec.get("job_id"), spec.get("job")):
            if not ref:
                continue
            try:
                return self.store.get_job(ref)
            except NotFound:
                pass
        return None

    def advance(self, pipeline_run_id: str) -> Optional[str]:
        """Bring a running pipeline run up to date with its task runs and queue whatever may start now."""
        with self.store.lock:
            try:
                doc = self.store.get_pipeline_run(pipeline_run_id)
            except NotFound:
                return None
            if doc["status"] != engine.RUN_RUNNING:
                return doc["status"]
            spec_tasks = (doc.get("spec") or {}).get("tasks") or []
            by_name = {t["name"]: t for t in spec_tasks}
            tasks = self._observe(doc)
            now = iso(now_utc())
            queued = 0
            while True:
                step = engine.next_step(spec_tasks, {n: e.get("state", engine.NONE) for n, e in tasks.items()})
                for name, state in step.settle.items():
                    tasks[name].update(state=state, finished_ts=now, reason=self._settle_reason(state, by_name[name], tasks))
                missing = False
                for name in step.start:
                    job = self._job(by_name[name])
                    if job is None:
                        tasks[name].update(
                            state=engine.FAILED, reason=f"job {by_name[name].get('job')!r} no longer exists", finished_ts=now
                        )
                        missing = True
                        continue
                    run = self._queue_task_run(doc, by_name[name], job, tasks)
                    tasks[name].update(state=engine.QUEUED, run_id=run["id"], queued_ts=now, reason=None)
                    queued += 1
                if not missing:
                    break  # a task failed for want of its job: that can settle more of the graph, so look again
            status = engine.rollup({n: e["state"] for n, e in tasks.items()})
            fields: dict = {"tasks": tasks, "status": status}
            if status in engine.PIPELINE_RUN_TERMINAL:
                fields["finished_ts"] = now
            self.store.update_pipeline_run(pipeline_run_id, fields)
        if queued:
            self.wake.set()
        if status in engine.PIPELINE_RUN_TERMINAL:
            log.info("pipeline run %s of %s finished: %s", pipeline_run_id, doc.get("pipeline_name"), status)
            self.start_queued(doc["pipeline_id"])
        return status

    @staticmethod
    def _settle_reason(state: str, spec: dict, tasks: dict) -> str:
        ups = ", ".join(f"{d} {tasks[d]['state']}" for d in spec.get("depends_on") or [] if d in tasks)
        rule = spec.get("trigger_rule") or "all_success"
        if state == engine.UPSTREAM_FAILED:
            return f"not started: {rule} can no longer be met ({ups})"
        return f"skipped: {rule} ({ups})"

    def _queue_task_run(self, doc: dict, spec: dict, job: dict, tasks: dict) -> dict:
        outputs = {name: entry.get("outputs") or {} for name, entry in tasks.items()}
        params = engine.task_params(
            pipeline_name=doc.get("pipeline_name", ""),
            pipeline_run_id=doc["id"],
            task=spec,
            pipeline_params=(doc.get("spec") or {}).get("params"),
            run_params=doc.get("params"),
            upstream_outputs=engine.upstream_outputs(spec, outputs),
        )
        tick = _to_dt(doc.get("tick_ts"))
        if tick is not None:
            params.update(run_date_params(tick))
        if doc.get("execution_date"):
            params["HYDRA_EXECUTION_DATE"] = doc["execution_date"]
        run = self.store.enqueue_run(
            job["_id"],
            trigger="pipeline",
            params=params,
            priority=int(job.get("priority", 5)),
            scheduled_ts=tick,
            pipeline_id=doc["pipeline_id"],
            pipeline_run_id=doc["id"],
            pipeline_task=spec["name"],
        )
        self.store.add_event(run["id"], "triggered_by", {"pipeline": doc.get("pipeline_name"), "pipeline_run": doc["id"]})
        return run

    # ---------------------------------------------------------------- run hooks
    def on_run_changed(self, run: dict) -> None:
        """A task run finished (after any retry was queued): move its pipeline run forward."""
        if run.get("pipeline_run_id"):
            try:
                self.advance(run["pipeline_run_id"])
            except Exception:
                log.exception("could not advance pipeline run %s", run.get("pipeline_run_id"))

    def record_output(self, run: dict, name: str, metadata: Any) -> Optional[str]:
        """Keep an artifact a task run emitted as one of its outputs. Returns why it was refused, if it was."""
        prun_id, task = run.get("pipeline_run_id"), run.get("pipeline_task")
        if not prun_id or not task:
            return None
        with self.store.lock:
            try:
                doc = self.store.get_pipeline_run(prun_id)
            except NotFound:
                return None
            entry = (doc.get("tasks") or {}).get(task)
            if entry is None:
                return None
            outputs, refused = engine.add_output(entry.get("outputs") or {}, name, metadata)
            if refused:
                log.warning("pipeline run %s task %s: %s", prun_id, task, refused)
                entry["output_warnings"] = (list(entry.get("output_warnings") or []) + [refused])[-10:]
            else:
                entry["outputs"] = outputs
            self.store.update_pipeline_run(prun_id, {"tasks": doc["tasks"]})
        return refused

    # ----------------------------------------------------------- rerun / cancel
    def rerun(self, pipeline_run_id: str, from_task: Optional[str] = None) -> list[str]:
        with self.store.lock:
            doc = self.store.get_pipeline_run(pipeline_run_id)
            if doc["status"] not in engine.PIPELINE_RUN_TERMINAL:
                raise PipelineRunConflict(f"the pipeline run is still {doc['status']}; cancel it or wait for it to finish")
            spec_tasks = (doc.get("spec") or {}).get("tasks") or []
            tasks = {n: dict(e) for n, e in (doc.get("tasks") or {}).items()}
            reset = engine.rerun_tasks(spec_tasks, {n: e.get("state", engine.NONE) for n, e in tasks.items()}, from_task)
            if not reset:
                raise PipelineRunConflict("nothing to rerun: no task failed (name a task to rerun from it)")
            for name in reset:
                entry = tasks[name]
                previous = list(entry.get("previous_run_ids") or [])
                if entry.get("run_id"):
                    previous.append(entry["run_id"])
                tasks[name] = {
                    "state": engine.NONE,
                    "run_id": None,
                    "reason": None,
                    "outputs": {},
                    "previous_run_ids": previous,
                }
            self.store.update_pipeline_run(
                pipeline_run_id,
                {"tasks": tasks, "status": engine.RUN_QUEUED, "finished_ts": None, "rerun_count": doc.get("rerun_count", 0) + 1},
            )
        self.start_queued(doc["pipeline_id"])
        return [n for n in engine.topo_order(spec_tasks) if n in reset]

    def cancel(self, pipeline_run_id: str) -> dict:
        """Skip tasks not started and drop task runs still waiting for a worker. Running task runs finish."""
        dropped = 0
        with self.store.lock:
            doc = self.store.get_pipeline_run(pipeline_run_id)
            if doc["status"] in engine.PIPELINE_RUN_TERMINAL:
                raise PipelineRunConflict(f"the pipeline run already finished ({doc['status']})")
            tasks = {n: dict(e) for n, e in (doc.get("tasks") or {}).items()}
            now = iso(now_utc())
            for entry in tasks.values():
                if entry.get("state") == engine.NONE:
                    entry.update(state=engine.SKIPPED, reason="pipeline run cancelled", finished_ts=now)
                elif entry.get("state") == engine.QUEUED and entry.get("run_id"):
                    run = self._latest_run(entry["run_id"])
                    if run is not None and run["status"] == "pending":
                        _, changed = self.store.finish_run(
                            run["id"], "failed", completion_reason="pipeline run cancelled", event_type="killed"
                        )
                        if changed:
                            dropped += 1
                            entry.update(state=engine.SKIPPED, reason="pipeline run cancelled", finished_ts=now)
            self.store.update_pipeline_run(
                pipeline_run_id, {"tasks": tasks, "status": engine.RUN_CANCELLED, "finished_ts": now}
            )
        self.start_queued(doc["pipeline_id"])
        return {"cancelled": True, "queued_task_runs_dropped": dropped}

    # ---------------------------------------------------------- views / loops
    def view(self, pipeline_run_id: str) -> dict:
        """A pipeline run with its task states as its runs stand now (read only)."""
        doc = self.store.get_pipeline_run(pipeline_run_id)
        if doc["status"] == engine.RUN_RUNNING:
            doc["tasks"] = self._observe(doc)
        return doc

    def reconcile(self) -> int:
        """Advance every running pipeline run and start queued ones with a free slot (the event hooks' safety net)."""
        seen = 0
        for doc in self.store.list_pipeline_runs(status=engine.RUN_RUNNING, limit=500):
            self.advance(doc["id"])
            seen += 1
        for pipeline_id in {d["pipeline_id"] for d in self.store.list_pipeline_runs(status=engine.RUN_QUEUED, limit=500)}:
            self.start_queued(pipeline_id)
        return seen

    def trigger_due(self, now: Optional[datetime] = None) -> int:
        """Make a pipeline run for each due tick of every scheduled pipeline. Returns pipeline runs made."""
        now = now or now_utc()
        made = 0
        for pipeline in self.store.due_pipelines(now):
            try:
                schedule = ScheduleConfig.model_validate(pipeline.get("schedule") or {})
                ticks, next_schedule = plan_ticks(schedule, now)
                run_ticks, _dropped = select_ticks(schedule, ticks, now)
                # Each tick's run is made first, under a fixed id, and the schedule moves on afterwards: a stop in
                # between leaves the schedule where it was, and the next pass finds those runs already made.
                for tick in run_ticks:
                    run_id = scheduled_pipeline_run_id(pipeline["_id"], tick)
                    if self._exists(run_id):
                        continue
                    try:
                        self.create_run(pipeline, trigger="schedule", tick_ts=tick, run_id=run_id)
                    except sqlite3.IntegrityError:
                        continue
                    made += 1
                self.store.advance_pipeline_schedule(
                    pipeline["_id"], norm_ts(schedule.next_run_at), next_schedule.model_dump(mode="json")
                )
            except Exception:
                log.exception("failed to trigger pipeline %s", pipeline.get("_id"))
        return made
