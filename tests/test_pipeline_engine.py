"""The pipeline rules shared by both editions (scheduler/utils/pipeline_engine.py) and the definition model."""

import json

import pytest
from pydantic import ValidationError

from scheduler.models.pipeline import PipelineSpec, topo_order
from scheduler.utils import pipeline_engine as engine
from scheduler.utils.pipeline_engine import (
    FAILED,
    NONE,
    QUEUED,
    RUNNING,
    SKIPPED,
    START,
    SUCCESS,
    UPSTREAM_FAILED,
    WAIT,
)


def _tasks(*specs):
    out = []
    for spec in specs:
        name, deps, *rest = spec
        out.append({"name": name, "depends_on": list(deps), "trigger_rule": rest[0] if rest else "all_success"})
    return out


@pytest.mark.parametrize(
    "rule,upstreams,expected",
    [
        ("all_success", [SUCCESS, SUCCESS], START),
        ("all_success", [SUCCESS, RUNNING], WAIT),
        ("all_success", [SUCCESS, FAILED], UPSTREAM_FAILED),
        ("all_success", [RUNNING, FAILED], UPSTREAM_FAILED),
        ("all_success", [SUCCESS, UPSTREAM_FAILED], UPSTREAM_FAILED),
        ("all_success", [SUCCESS, SKIPPED], SKIPPED),
        ("all_done", [SUCCESS, FAILED], START),
        ("all_done", [SKIPPED, UPSTREAM_FAILED], START),
        ("all_done", [SUCCESS, QUEUED], WAIT),
        ("one_success", [RUNNING, SUCCESS], START),
        ("one_success", [FAILED, RUNNING], WAIT),
        ("one_success", [FAILED, FAILED], UPSTREAM_FAILED),
        ("one_success", [SKIPPED, SKIPPED], SKIPPED),
        ("one_failed", [RUNNING, FAILED], START),
        ("one_failed", [SUCCESS, RUNNING], WAIT),
        ("one_failed", [SUCCESS, SUCCESS], SKIPPED),
        ("none_failed", [SUCCESS, SKIPPED], START),
        ("none_failed", [SUCCESS, RUNNING], WAIT),
        ("none_failed", [SUCCESS, FAILED], UPSTREAM_FAILED),
        ("all_success", [], START),
    ],
)
def test_trigger_rules(rule, upstreams, expected):
    assert engine.rule_outcome(rule, upstreams) == expected


def test_a_task_waits_for_every_upstream_before_it_starts():
    tasks = _tasks(("a", []), ("b", []), ("join", ["a", "b"]))
    step = engine.next_step(tasks, {"a": NONE, "b": NONE, "join": NONE})
    assert sorted(step.start) == ["a", "b"] and not step.settle
    assert not engine.next_step(tasks, {"a": SUCCESS, "b": RUNNING, "join": NONE})
    assert engine.next_step(tasks, {"a": SUCCESS, "b": SUCCESS, "join": NONE}).start == ["join"]


def test_a_failure_settles_the_whole_branch_below_it_at_once():
    tasks = _tasks(("a", []), ("b", ["a"]), ("c", ["b"]), ("cleanup", ["c"], "all_done"), ("alert", ["a"], "one_failed"))
    step = engine.next_step(tasks, {"a": FAILED, "b": NONE, "c": NONE, "cleanup": NONE, "alert": NONE})
    assert step.settle == {"b": UPSTREAM_FAILED, "c": UPSTREAM_FAILED}
    assert sorted(step.start) == ["alert", "cleanup"]


def test_rollup():
    assert engine.rollup({"a": SUCCESS, "b": RUNNING}) == engine.RUN_RUNNING
    assert engine.rollup({"a": SUCCESS, "b": SKIPPED}) == engine.RUN_SUCCESS
    assert engine.rollup({"a": SUCCESS, "b": UPSTREAM_FAILED}) == engine.RUN_FAILED
    assert engine.rollup({"a": FAILED, "b": SUCCESS}) == engine.RUN_FAILED


def test_rerun_resets_failed_tasks_and_everything_downstream():
    tasks = _tasks(("a", []), ("b", ["a"]), ("c", ["b"]), ("side", ["a"]))
    states = {"a": SUCCESS, "b": FAILED, "c": UPSTREAM_FAILED, "side": SUCCESS}
    assert engine.rerun_tasks(tasks, states) == {"b", "c"}
    assert engine.rerun_tasks(tasks, states, from_task="a") == {"a", "b", "c", "side"}
    assert engine.rerun_tasks(tasks, {"a": SUCCESS, "b": SUCCESS, "c": SUCCESS, "side": SUCCESS}) == set()
    with pytest.raises(ValueError):
        engine.rerun_tasks(tasks, states, from_task="nope")


def test_task_params_precedence_and_upstream_outputs():
    params = engine.task_params(
        pipeline_name="etl",
        pipeline_run_id="pr1",
        task={"name": "load", "params": {"REGION": "us", "MODE": "full"}},
        pipeline_params={"REGION": "eu", "OWNER": "data"},
        run_params={"MODE": "delta"},
        upstream_outputs={"extract": {"rows": {"count": 42}}},
    )
    assert params["OWNER"] == "data"  # pipeline default
    assert params["REGION"] == "us"  # task overrides the pipeline default
    assert params["MODE"] == "delta"  # a value given at trigger time reaches every task
    assert params["HYDRA_PIPELINE"] == "etl"
    assert params["HYDRA_PIPELINE_RUN_ID"] == "pr1"
    assert params["HYDRA_PIPELINE_TASK"] == "load"
    assert json.loads(params["HYDRA_UPSTREAM_OUTPUTS"]) == {"extract": {"rows": {"count": 42}}}


def test_upstream_outputs_come_from_direct_upstreams_only():
    task = {"name": "c", "depends_on": ["b"]}
    assert engine.upstream_outputs(task, {"a": {"x": 1}, "b": {"y": 2}}) == {"b": {"y": 2}}


def test_outputs_are_kept_small():
    outputs, refused = engine.add_output({}, "rows", {"count": 1})
    assert outputs == {"rows": {"count": 1}} and refused is None
    _, refused = engine.add_output(outputs, "big", {"blob": "x" * (engine.OUTPUT_MAX_BYTES + 1)})
    assert "limit" in refused
    many = {f"o{i}": i for i in range(engine.MAX_OUTPUTS_PER_TASK)}
    same, refused = engine.add_output(many, "one_more", 1)
    assert "one_more" not in same and refused
    replaced, refused = engine.add_output(many, "o1", 99)  # replacing an existing output is fine
    assert replaced["o1"] == 99 and refused is None


# ---------------------------------------------------------------------------
# Definition model
# ---------------------------------------------------------------------------


def _spec(**overrides):
    data = {
        "pipeline": "etl",
        "tasks": [{"name": "a", "job": "job-a"}, {"name": "b", "job": "job-b", "depends_on": ["a"]}],
    }
    data.update(overrides)
    return data


def test_a_pipeline_file_parses():
    spec = PipelineSpec.model_validate(
        _spec(kind="pipeline", schedule={"mode": "cron", "cron": "0 2 * * *"}, params={"REGION": "eu"})
    )
    assert spec.name == "etl"
    assert spec.max_active_runs == 1
    assert spec.tasks[1].trigger_rule == "all_success"
    by_name = {k: v for k, v in _spec().items() if k != "pipeline"}
    assert PipelineSpec.model_validate({**by_name, "name": "by-name"}).name == "by-name"


@pytest.mark.parametrize(
    "tasks,message",
    [
        ([{"name": "a", "job": "j", "depends_on": ["b"]}, {"name": "b", "job": "j", "depends_on": ["a"]}], "cycle"),
        ([{"name": "a", "job": "j", "depends_on": ["zzz"]}], "unknown task"),
        ([{"name": "a", "job": "j"}, {"name": "a", "job": "j"}], "unique"),
        ([{"name": "a", "job": "j", "depends_on": ["a"]}], "itself"),
        ([{"name": "a.b", "job": "j"}], "invalid task name"),
        ([{"name": "a", "job": "j", "trigger_rule": "sometimes"}], "trigger_rule"),
        ([{"name": "a", "job": "j", "params": {"1BAD": "x"}}], "invalid param name"),
        ([], "at least 1"),
    ],
)
def test_bad_definitions_are_refused(tasks, message):
    with pytest.raises(ValidationError) as exc:
        PipelineSpec.model_validate(_spec(tasks=tasks))
    assert message in str(exc.value)


def test_a_pipeline_schedule_must_be_cron_or_interval():
    with pytest.raises(ValidationError):
        PipelineSpec.model_validate(_spec(schedule={"mode": "immediate"}))


def test_topo_order_puts_upstreams_first():
    order = topo_order(_tasks(("c", ["b"]), ("b", ["a"]), ("a", [])))
    assert order == ["a", "b", "c"]
