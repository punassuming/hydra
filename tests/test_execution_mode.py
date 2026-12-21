from scheduler.utils.affinity import normalize_affinity, passes_affinity
from scheduler.utils.run_queue import build_run_doc
from worker.utils.execution_mode import SANDBOX_CAPABILITY, SANDBOX_ONLY_CAPABILITY


def test_scheduler_keeps_pending_mode_and_requires_capable_worker():
    old = {"_id": "t1", "executor": {"type": "shell", "script": "echo ready"}}
    isolated = {**old, "_id": "s1", "execution_mode": "sandboxed"}
    jobs = [normalize_affinity(job) for job in (old, isolated)]
    generic = {"capabilities": ["shell"]}
    dual = {"capabilities": ["shell", SANDBOX_CAPABILITY]}
    only = {"capabilities": ["shell", SANDBOX_CAPABILITY, SANDBOX_ONLY_CAPABILITY]}
    assert [passes_affinity(job, generic) for job in jobs] == [True, False]
    assert [passes_affinity(job, dual) for job in jobs] == [True, True]
    assert [passes_affinity(job, only) for job in jobs] == [False, True]
    assert build_run_doc(isolated, reason="manual")["execution_mode"] == "sandboxed"
    assert build_run_doc(old, reason="manual")["execution_mode"] == "trusted"
    assert not passes_affinity({**jobs[0], "execution_mode": "unknown"}, dual)


def test_scheduler_cannot_publish_a_sandbox_artifact_event():
    import pytest
    from runqueue_fakes import FakeMongo

    from scheduler.utils.worker_event_identity import InvalidWorkerEvent, validate_worker_event

    generation = "1c36991df32f408caf10439dc75dd30e"
    owner = {"domain": "prod", "job_id": "job", "worker_id": "worker", "dispatch_generation": generation}
    db = FakeMongo(runs=[{"_id": "run", **owner, "status": "running", "execution_mode": "sandboxed"}])
    with pytest.raises(InvalidWorkerEvent, match="sandboxed jobs cannot publish"):
        validate_worker_event(db, "prod", {**owner, "run_id": "run", "type": "artifact_emitted"})
