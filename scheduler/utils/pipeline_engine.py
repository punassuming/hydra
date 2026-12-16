"""How a pipeline run moves forward, shared by the full and lite editions.

Pure functions over a pipeline run's task states. Each edition stores the states (MongoDB ``pipeline_runs``, SQLite
``pipeline_runs``) and starts the task runs; when to start a task, when to give up on one, and what a pipeline run's
overall status is must not differ between them.

Task states:
    none             not started yet
    queued           its run is waiting for a worker
    running          its run is executing
    success          its run succeeded
    failed           its run failed or timed out (after any retries the job allows)
    upstream_failed  never started: its trigger rule can no longer be met because an upstream task failed
    skipped          never started: its trigger rule can no longer be met for another reason
                     (an upstream was skipped, or a ``one_failed`` task's upstreams all succeeded), or the
                     pipeline run was cancelled
"""

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from ..models.pipeline import topo_order

NONE = "none"
QUEUED = "queued"
RUNNING = "running"
SUCCESS = "success"
FAILED = "failed"
UPSTREAM_FAILED = "upstream_failed"
SKIPPED = "skipped"

TASK_STATES = (NONE, QUEUED, RUNNING, SUCCESS, FAILED, UPSTREAM_FAILED, SKIPPED)
TASK_TERMINAL = frozenset({SUCCESS, FAILED, UPSTREAM_FAILED, SKIPPED})
TASK_ACTIVE = frozenset({QUEUED, RUNNING})
_FAILED_LIKE = frozenset({FAILED, UPSTREAM_FAILED})

# Pipeline run statuses.
RUN_QUEUED = "queued"  # waiting for a free slot (the pipeline's max_active_runs)
RUN_RUNNING = "running"
RUN_SUCCESS = "success"  # every task succeeded or was skipped
RUN_FAILED = "failed"  # every task finished and at least one failed or could not start because of a failure
RUN_CANCELLED = "cancelled"
PIPELINE_RUN_STATUSES = (RUN_QUEUED, RUN_RUNNING, RUN_SUCCESS, RUN_FAILED, RUN_CANCELLED)
PIPELINE_RUN_TERMINAL = frozenset({RUN_SUCCESS, RUN_FAILED, RUN_CANCELLED})

# Small values a task hands to its downstream tasks: each artifact it emits (``__HYDRA_ARTIFACT__: {...}``) while
# running in a pipeline is kept on the pipeline run, and the tasks directly downstream get them as JSON in
# HYDRA_UPSTREAM_OUTPUTS. Bigger data belongs in files or object storage; these limits keep the run record small.
OUTPUT_MAX_BYTES = 16 * 1024  # one artifact's metadata, as JSON
MAX_OUTPUTS_PER_TASK = 32

WAIT = "wait"
START = "start"


def task_state_for_run(status: Optional[str]) -> str:
    """The task state that a task's (latest) run status stands for."""
    if status in ("pending", "dispatched"):
        return QUEUED
    if status == "running":
        return RUNNING
    if status == "success":
        return SUCCESS
    if status in ("failed", "timed_out"):
        return FAILED
    return QUEUED


def rule_outcome(rule: str, upstream_states: Iterable[str]) -> str:
    """``START``, ``WAIT``, ``UPSTREAM_FAILED`` or ``SKIPPED`` for a not-started task, given its upstreams' states."""
    states = list(upstream_states)
    if not states:
        return START
    finished = all(s in TASK_TERMINAL for s in states)
    any_success = any(s == SUCCESS for s in states)
    any_failed = any(s in _FAILED_LIKE for s in states)
    any_skipped = any(s == SKIPPED for s in states)
    rule = rule or "all_success"
    if rule == "all_success":
        if any_failed:
            return UPSTREAM_FAILED
        if any_skipped:
            return SKIPPED
        return START if finished else WAIT
    if rule == "all_done":
        return START if finished else WAIT
    if rule == "one_success":
        if any_success:
            return START
        if finished:
            return UPSTREAM_FAILED if any_failed else SKIPPED
        return WAIT
    if rule == "one_failed":
        if any_failed:
            return START
        return SKIPPED if finished else WAIT
    if rule == "none_failed":
        if any_failed:
            return UPSTREAM_FAILED
        return START if finished else WAIT
    raise ValueError(f"unknown trigger rule {rule!r}")


@dataclass
class Step:
    """What to do next in a pipeline run: tasks to start, and tasks settled without running."""

    start: List[str] = field(default_factory=list)
    settle: Dict[str, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.start or self.settle)


def next_step(tasks: List[Mapping[str, Any]], states: Mapping[str, str]) -> Step:
    """Which not-started tasks to start now and which can never start.

    ``tasks`` are task specs (``name``, ``depends_on``, ``trigger_rule``); ``states`` maps every task name to its
    state. Tasks are visited upstream first, so a settled task is seen by its downstream tasks in the same pass
    (an upstream failure settles the whole branch below it at once).
    """
    by_name = {t["name"]: t for t in tasks}
    work = {name: states.get(name, NONE) for name in by_name}
    step = Step()
    for name in topo_order(tasks):
        if work[name] != NONE:
            continue
        task = by_name[name]
        outcome = rule_outcome(task.get("trigger_rule") or "all_success", [work[d] for d in task.get("depends_on") or []])
        if outcome == START:
            step.start.append(name)
            work[name] = QUEUED
        elif outcome in (UPSTREAM_FAILED, SKIPPED):
            step.settle[name] = outcome
            work[name] = outcome
    return step


def rollup(states: Mapping[str, str]) -> str:
    """A pipeline run's status from its task states (``running`` until every task has finished)."""
    values = list(states.values())
    if not values or any(s not in TASK_TERMINAL for s in values):
        return RUN_RUNNING
    if any(s in _FAILED_LIKE for s in values):
        return RUN_FAILED
    return RUN_SUCCESS


def descendants(tasks: List[Mapping[str, Any]], roots: Iterable[str]) -> Set[str]:
    """``roots`` and every task downstream of them."""
    children: Dict[str, List[str]] = {t["name"]: [] for t in tasks}
    for t in tasks:
        for dep in t.get("depends_on") or []:
            children.setdefault(dep, []).append(t["name"])
    out: Set[str] = set()
    stack = list(roots)
    while stack:
        name = stack.pop()
        if name in out:
            continue
        out.add(name)
        stack.extend(children.get(name, []))
    return out


def rerun_tasks(tasks: List[Mapping[str, Any]], states: Mapping[str, str], from_task: Optional[str] = None) -> Set[str]:
    """The tasks a rerun resets to ``none``.

    With ``from_task``: that task and everything downstream of it. Without: every task that failed or could not
    start because of a failure, and everything downstream of those.
    """
    if from_task is not None:
        if from_task not in {t["name"] for t in tasks}:
            raise ValueError(f"unknown task {from_task!r}")
        return descendants(tasks, [from_task])
    seeds = [name for name, s in states.items() if s in _FAILED_LIKE]
    return descendants(tasks, seeds) if seeds else set()


def task_params(
    *,
    pipeline_name: str,
    pipeline_run_id: str,
    task: Mapping[str, Any],
    pipeline_params: Optional[Mapping[str, str]] = None,
    run_params: Optional[Mapping[str, str]] = None,
    upstream_outputs: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, str]:
    """The params one task run starts with.

    Pipeline defaults, then the task's own params, then the params given when the pipeline run was triggered (so a
    value passed at trigger time reaches every task), then the pipeline's own names. The run date
    (HYDRA_SCHEDULED_TS / HYDRA_EXECUTION_DATE) is added by each edition from the pipeline run's tick, as for any
    scheduled run.
    """
    params: Dict[str, str] = {}
    params.update({str(k): str(v) for k, v in (pipeline_params or {}).items()})
    params.update({str(k): str(v) for k, v in (task.get("params") or {}).items()})
    params.update({str(k): str(v) for k, v in (run_params or {}).items()})
    params["HYDRA_PIPELINE"] = pipeline_name
    params["HYDRA_PIPELINE_RUN_ID"] = pipeline_run_id
    params["HYDRA_PIPELINE_TASK"] = task["name"]
    outputs = {k: v for k, v in (upstream_outputs or {}).items() if v}
    if outputs:
        params["HYDRA_UPSTREAM_OUTPUTS"] = json.dumps(outputs, sort_keys=True, separators=(",", ":"))
    return params


def upstream_outputs(task: Mapping[str, Any], outputs_by_task: Mapping[str, Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """``{upstream task: {artifact name: metadata}}`` for the task's direct upstreams that emitted anything."""
    return {dep: dict(outputs_by_task[dep]) for dep in task.get("depends_on") or [] if outputs_by_task.get(dep)}


def add_output(outputs: Mapping[str, Any], name: str, metadata: Any) -> tuple[Dict[str, Any], Optional[str]]:
    """``outputs`` with ``name`` set to ``metadata``, or the unchanged outputs and why it was refused."""
    current = dict(outputs or {})
    size = len(json.dumps(metadata, separators=(",", ":"), default=str).encode("utf-8"))
    if size > OUTPUT_MAX_BYTES:
        return current, f"output {name!r} is {size} bytes, over the {OUTPUT_MAX_BYTES}-byte limit for values passed between tasks"
    if name not in current and len(current) >= MAX_OUTPUTS_PER_TASK:
        return current, f"a task may pass at most {MAX_OUTPUTS_PER_TASK} outputs; {name!r} was dropped"
    current[name] = metadata
    return current, None


def task_specs(tasks: Iterable[Any]) -> List[Dict[str, Any]]:
    """Plain task dicts (from models or stored documents) with the fields the engine reads."""
    out = []
    for t in tasks:
        d = t.model_dump() if hasattr(t, "model_dump") else dict(t)
        out.append(
            {
                "name": d["name"],
                "job": d.get("job"),
                "job_id": d.get("job_id"),
                "depends_on": list(d.get("depends_on") or []),
                "trigger_rule": d.get("trigger_rule") or "all_success",
                "params": dict(d.get("params") or {}),
            }
        )
    return out
