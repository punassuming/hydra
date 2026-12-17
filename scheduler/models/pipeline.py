"""Pipeline definitions, shared by the full and lite editions.

A pipeline is a separate definition (usually a YAML file applied with ``hydra-ctl apply``) that lists tasks and the
edges between them. Each task runs an existing job of the same domain. Every trigger of the pipeline (a schedule
tick, a manual run, a backfill date) creates one *pipeline run* that groups the task runs it starts, carries the
run date and params to every task, and starts a task only once its upstream tasks in that same pipeline run have
finished, according to the task's trigger rule. ``depends_on`` on a job is unchanged and unrelated.

Example::

    pipeline: nightly-etl
    schedule: {mode: cron, cron: "0 2 * * *", timezone: Europe/London}
    params: {REGION: eu}
    tasks:
      - name: extract
        job: extract-orders
      - name: transform
        job: transform-orders
        depends_on: [extract]
      - name: report
        job: send-report
        depends_on: [transform]
        trigger_rule: all_done
"""

import re
import uuid
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .job_definition import ScheduleConfig
from .run_params import PARAM_KEY_MAX_LENGTH, PARAM_KEY_PATTERN

# When a task may start, given the final states of its direct upstream tasks:
#   all_success  every upstream succeeded (the default)
#   all_done     every upstream finished, however it ended
#   one_success  at least one upstream succeeded (starts without waiting for the rest)
#   one_failed   at least one upstream failed (starts without waiting for the rest)
#   none_failed  every upstream finished and none failed (succeeded or skipped)
TRIGGER_RULES = ("all_success", "all_done", "one_success", "one_failed", "none_failed")
TriggerRule = Literal["all_success", "all_done", "one_success", "one_failed", "none_failed"]

# Task names appear in storage paths (Mongo field names, SQLite rows) and env values: no dots or dollar signs.
TASK_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
MAX_TASKS = 200
MAX_ACTIVE_RUNS_LIMIT = 100


def _check_params(params: Dict[str, str]) -> Dict[str, str]:
    for key in params:
        if len(key) > PARAM_KEY_MAX_LENGTH or not PARAM_KEY_PATTERN.match(key):
            raise ValueError(
                f"invalid param name {key!r}: must match {PARAM_KEY_PATTERN.pattern} "
                f"and be at most {PARAM_KEY_MAX_LENGTH} characters"
            )
    return {str(k): "" if v is None else str(v) for k, v in params.items()}


class PipelineTask(BaseModel):
    name: str
    job: str = Field(description="Name or id of the job this task runs, in the pipeline's domain")
    job_id: Optional[str] = Field(default=None, description="Set by the server: the job id `job` resolved to")
    depends_on: List[str] = Field(default_factory=list)
    trigger_rule: TriggerRule = "all_success"
    params: Dict[str, str] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = (value or "").strip()
        if not TASK_NAME_PATTERN.match(value):
            raise ValueError(
                f"invalid task name {value!r}: letters, digits, '_' and '-', starting with a letter or digit, "
                "at most 64 characters"
            )
        return value

    @field_validator("job")
    @classmethod
    def _job(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("task job must name a job")
        return value

    @field_validator("params", mode="before")
    @classmethod
    def _params(cls, value):
        return _check_params(dict(value or {}))


def topo_order(tasks: Iterable) -> List[str]:
    """Task names in an order where every task comes after its upstreams. Raises ``ValueError`` on a cycle."""
    tasks = list(tasks)
    deps = {_name(t): list(_deps(t)) for t in tasks}
    order: List[str] = []
    done: set = set()
    visiting: set = set()

    def visit(name: str, path: List[str]) -> None:
        if name in done:
            return
        if name in visiting:
            cycle = path[path.index(name):] + [name]
            raise ValueError("tasks depend on each other in a cycle: " + " -> ".join(cycle))
        visiting.add(name)
        for dep in deps.get(name, []):
            visit(dep, path + [name])
        visiting.discard(name)
        done.add(name)
        order.append(name)

    for task in tasks:
        visit(_name(task), [])
    return order


def _name(task) -> str:
    return task["name"] if isinstance(task, dict) else task.name


def _deps(task) -> List[str]:
    return list((task.get("depends_on") if isinstance(task, dict) else task.depends_on) or [])


class PipelineSpec(BaseModel):
    """What a user writes: the body of ``POST /pipelines/`` and the content of a pipeline file."""

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(validation_alias="pipeline", serialization_alias="name")
    description: str = ""
    # Omitted: the pipeline runs only when triggered by hand (or a backfill). Otherwise a cron or interval schedule.
    schedule: Optional[ScheduleConfig] = None
    params: Dict[str, str] = Field(default_factory=dict)
    # Pipeline runs allowed to be in progress at once; a run triggered beyond that waits as `queued`.
    max_active_runs: int = Field(default=1, ge=1, le=MAX_ACTIVE_RUNS_LIMIT)
    tags: List[str] = Field(default_factory=list)
    tasks: List[PipelineTask] = Field(min_length=1, max_length=MAX_TASKS)

    @model_validator(mode="before")
    @classmethod
    def _accept_name_or_pipeline(cls, data):
        # Files may say `pipeline: <name>` (and `kind: pipeline`); the API also takes `name`.
        if isinstance(data, dict):
            data = dict(data)
            data.pop("kind", None)
            if "pipeline" not in data and "name" in data:
                data["pipeline"] = data.pop("name")
        return data

    @field_validator("name")
    @classmethod
    def _pipeline_name(cls, value: str) -> str:
        value = (value or "").strip()
        if not value or len(value) > 128:
            raise ValueError("pipeline name must be 1 to 128 characters")
        return value

    @field_validator("params", mode="before")
    @classmethod
    def _params(cls, value):
        return _check_params(dict(value or {}))

    @model_validator(mode="after")
    def _check_graph(self):
        if self.schedule is not None and self.schedule.mode not in ("cron", "interval"):
            raise ValueError("a pipeline schedule must be mode 'cron' or 'interval' (leave it out for manual runs)")
        names = [t.name for t in self.tasks]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"task names must be unique: {', '.join(duplicates)}")
        known = set(names)
        for task in self.tasks:
            unknown = [d for d in task.depends_on if d not in known]
            if unknown:
                raise ValueError(f"task {task.name!r} depends on unknown task(s): {', '.join(unknown)}")
            if task.name in task.depends_on:
                raise ValueError(f"task {task.name!r} depends on itself")
            if len(set(task.depends_on)) != len(task.depends_on):
                raise ValueError(f"task {task.name!r} lists an upstream task twice")
        topo_order(self.tasks)
        return self


class PipelineDefinition(PipelineSpec):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex, alias="_id")
    domain: str = "prod"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def to_mongo(self) -> dict:
        doc = self.model_dump(by_alias=True)
        doc["created_at"] = self.created_at
        doc["updated_at"] = self.updated_at
        return doc


class PipelineRunRequest(BaseModel):
    params: Dict[str, str] = Field(default_factory=dict)

    @field_validator("params", mode="before")
    @classmethod
    def _params(cls, value):
        return _check_params(dict(value or {}))


class PipelineRerunRequest(BaseModel):
    # Rerun this task and everything downstream of it; without it, rerun the failed tasks and everything downstream.
    from_task: Optional[str] = None
