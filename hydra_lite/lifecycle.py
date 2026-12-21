"""What happens when a run reaches a terminal state: retry, dependents, failure webhooks.

The decision itself is the full edition's (``scheduler.utils.post_run.decide_post_run``); this module only
performs it against the SQLite store. ``finalize_run`` runs the follow-ups exactly once per run.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Optional

from hydra_common.execution_mode import SANDBOXED
from scheduler.utils.notifications import WEBHOOK_MAX_ERROR_LEN, fire_webhooks_async
from scheduler.utils.post_run import FINAL_FAILURE, RETRY, TRIGGER_DEPENDENTS, decide_post_run

from .logs import LogStore
from .pipelines import Pipelines
from .store import NotFound, Store
from .store.store import now_utc

log = logging.getLogger("hydra_lite.lifecycle")


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(value) if value else None


REDO_EVERY_SECONDS = 30.0
_FOLLOW_UP_NAMESPACE = uuid.UUID("2b0f8f4e-3d5f-4f61-9c0a-6f4c9f1d7e55")


def _follow_up_id(run_id: str, *parts: str) -> str:
    """A fixed run id for one follow-up of ``run_id`` (its retry, or its run of one dependent job)."""
    return uuid.uuid5(_FOLLOW_UP_NAMESPACE, "|".join((run_id, *parts))).hex


class Lifecycle:
    def __init__(self, store: Store, logs: LogStore, wake: Optional[threading.Event] = None):
        self.store = store
        self.logs = logs
        self.wake = wake or threading.Event()
        self.pipelines = Pipelines(store, self.wake)
        self._last_redo = float("-inf")

    def finalize(
        self,
        run_id: str,
        status: str,
        returncode: Optional[int] = None,
        reason: Optional[str] = None,
        attempt: Optional[int] = None,
        event_type: Optional[str] = None,
        timings: Optional[dict] = None,
    ) -> dict:
        # Hold the store lock from the terminal write until any retry is queued. Pipeline advances (the maintenance
        # loop's reconcile, other runs' hooks) take the same lock, so none can see this run failed with no retry yet
        # and settle its task as failed for good.
        with self.store.lock:
            run, changed = self.store.finish_run(run_id, status, returncode, reason, attempt, event_type, timings)
            post_ok = changed and self._try_post_run(run)
        if changed:
            self._finish_follow_ups(run, post_ok)
        return run

    def publish_artifact(self, run: dict, name: str, metadata: dict) -> list[str]:
        """Record an artifact a run published and start every job subscribed to it.

        Same contract as the full edition's ``_handle_artifact_emitted``: subscribers get the metadata as the raw-key
        env var ``HYDRA_UPSTREAM_ARTIFACT_METADATA``. One protection the full edition lacks: the publishing job is not
        re-triggered by its own artifact (that is an unbounded loop).
        """
        job = self._job(run["job_id"])
        if job and job.get("execution_mode") == SANDBOXED:
            return []
        self.store.upsert_artifact(name, run["id"], run["job_id"], metadata)
        self.pipelines.record_output(run, name, metadata)  # a pipeline task's outputs go to its downstream tasks
        started = []
        for job in self.store.find_artifact_subscribers(name):
            if job["_id"] == run["job_id"]:
                continue
            queued = self.store.enqueue_run(
                job["_id"],
                trigger="artifact",
                params={"HYDRA_UPSTREAM_ARTIFACT_METADATA": json.dumps(metadata or {})},
                priority=int(job.get("priority", 5)),
            )
            self.store.add_event(
                queued["id"], "triggered_by", {"artifact": name, "upstream_run": run["id"], "upstream_job": run["job_id"]}
            )
            started.append(queued["id"])
        if started:
            self.wake.set()
        return started

    def recover_orphans(self) -> int:
        """Fail runs orphaned by a crash/restart and route them through the normal follow-ups."""
        recovered = self.store.recover_orphans()
        for run in recovered:
            self._run_follow_ups(run)
        return len(recovered)

    def redo_pending_follow_ups(self, older_than_seconds: float = 30.0) -> int:
        """Run the follow-ups of ended runs that still owe them (the daemon stopped mid-way, or one failed).

        Runs ended in the last ``older_than_seconds`` are left to the path that is finishing them now; pass 0 at
        start-up, when nothing else is. Returns how many runs were picked up.
        """
        if older_than_seconds and time.monotonic() - self._last_redo < REDO_EVERY_SECONDS:
            return 0
        self._last_redo = time.monotonic()
        cutoff = now_utc() - timedelta(seconds=older_than_seconds) if older_than_seconds else None
        runs = self.store.runs_with_followups_pending(ended_before=cutoff)
        for run in runs:
            log.warning("run %s ended without all its follow-ups done; doing them now", run["id"])
            self._run_follow_ups(run)
        return len(runs)

    # ------------------------------------------------------------------ internals
    def _job(self, job_id: str) -> Optional[dict]:
        try:
            return self.store.get_job(job_id)
        except NotFound:
            return None

    def _run_follow_ups(self, run: dict) -> bool:
        """Retry or dependents or the failure alert, then the pipeline advance; mark them done when all succeeded.

        ``finish_run`` set ``followups_pending`` in the terminal write, so if this fails or the daemon stops here,
        :meth:`redo_pending_follow_ups` does it again. Each step is safe to repeat: a retry and a dependent run get
        a fixed id per upstream run, and the pipeline advance re-reads state. A failure webhook may be sent twice.
        """
        with self.store.lock:  # see finalize: no pipeline advance sees the failure before its retry exists
            post_ok = self._try_post_run(run)
        return self._finish_follow_ups(run, post_ok)

    def _try_post_run(self, run: dict) -> bool:
        try:
            self._post_run(run)
            return True
        except Exception:  # a follow-up bug must never wedge the worker; the maintenance loop tries again
            log.exception("post-run actions failed for run %s; will try again", run["id"])
            return False

    def _finish_follow_ups(self, run: dict, post_ok: bool) -> bool:
        try:
            self.pipelines.on_run_changed(run)  # after any retry is queued, so the pipeline sees the task in progress
        except Exception:
            log.exception("pipeline advance failed for run %s; will try again", run["id"])
            self._count_failed_try(run)
            return False
        if not post_ok:
            self._count_failed_try(run)
            return False
        self.store.mark_followups_done(run["id"])
        return True

    def _count_failed_try(self, run: dict) -> None:
        tries = self.store.mark_followups_failed(run["id"])
        if tries > self.store.FOLLOWUP_MAX_TRIES:
            log.error(
                "gave up on the follow-ups of run %s after %d tries (retry, dependents or alert may be missing)",
                run["id"],
                tries - 1,
            )

    def _post_run(self, run: dict) -> None:
        job = self._job(run["job_id"])
        decision = decide_post_run(run["status"], job, int(run.get("retry_attempt") or 0))
        in_pipeline = bool(run.get("pipeline_run_id"))
        if decision.action == TRIGGER_DEPENDENTS and (in_pipeline or (job or {}).get("execution_mode") == SANDBOXED):
            # A task run inside a pipeline doesn't start its job's own depends_on dependents: the pipeline decides
            # what runs next.
            return
        if decision.action == TRIGGER_DEPENDENTS:
            for dep in self.store.find_dependents(run["job_id"]):
                queued = self._enqueue_once(
                    _follow_up_id(run["id"], "dependent", dep["_id"]),
                    dep["_id"],
                    trigger="dependency",
                    priority=int(dep.get("priority", 5)),
                )
                if queued:
                    self.store.add_event(
                        queued["id"], "triggered_by", {"upstream_run": run["id"], "upstream_job": run["job_id"]}
                    )
            self.wake.set()
        elif decision.action == RETRY and job:
            not_before = now_utc() + timedelta(seconds=decision.delay_seconds) if decision.delay_seconds else None
            retry = self._enqueue_once(
                _follow_up_id(run["id"], "retry"),
                run["job_id"],
                trigger="retry",
                params=run.get("params"),
                priority=int(job.get("priority", 5)),
                retry_attempt=decision.retry_attempt,
                not_before=not_before,
                scheduled_ts=_parse_ts(run.get("scheduled_ts")),
                pipeline_id=run.get("pipeline_id"),
                pipeline_run_id=run.get("pipeline_run_id"),
                pipeline_task=run.get("pipeline_task"),
                retry_of=run["id"],
            )
            if retry is None:  # queued by an earlier attempt at these follow-ups
                return
            self.store.add_event(
                run["id"],
                "retry_scheduled",
                {"retry_run": retry["id"], "retry_attempt": decision.retry_attempt, "delay_seconds": decision.delay_seconds},
            )
            self.wake.set()
        elif decision.action == FINAL_FAILURE and job and job.get("execution_mode") != SANDBOXED:
            self.alert(job, run, self._failure_text(run))

    def _enqueue_once(self, run_id: str, job_id: str, **kwargs) -> Optional[dict]:
        """Queue a follow-up run under a fixed id; None when it was already queued (or its job is gone)."""
        if self.store.find_run(run_id) is not None:
            return None
        try:
            return self.store.enqueue_run(job_id, run_id=run_id, **kwargs)
        except (sqlite3.IntegrityError, NotFound):  # already queued, or the job was deleted meanwhile
            return None

    def alert(self, job: dict, run: dict, message: str) -> None:
        hooks = job.get("on_failure_webhooks") or []
        if hooks:
            fire_webhooks_async(hooks, job["_id"], run["id"], message[:WEBHOOK_MAX_ERROR_LEN])

    def _failure_text(self, run: dict) -> str:
        text, _ = self.logs.read(run["id"], "err")
        return text[-WEBHOOK_MAX_ERROR_LEN:] or (run.get("completion_reason") or "")
