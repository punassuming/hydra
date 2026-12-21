"""Mixed worker pools (Python + Go) actually route jobs by affinity tag
rather than either flavor grabbing whatever's queued first.

Docker backend only: this needs to dynamically stand up two independently
tagged pools, which the kubectl backend deliberately does not do (see
_infra.py's KubectlInfra docstring — pool topology there is Helm's job).
"""

import time

import pytest

from ._config import SKIP_REASON, enabled
from ._domains import wait_for_worker_online
from ._jobs import TERMINAL_STATES, submit_and_wait, submit_job

pytestmark = pytest.mark.skipif(not enabled(), reason=SKIP_REASON)


@pytest.fixture(autouse=True)
def _require_docker_backend(config):
    if config.backend != "docker":
        pytest.skip("worker-pool routing test requires ACCEPTANCE_BACKEND=docker")


def test_job_lands_on_the_tagged_pool(domain_factory, infra, config):
    domain = domain_factory()

    python_worker = f"hydra-accept-{domain.name}-python-only"
    go_worker = f"hydra-accept-{domain.name}-go-only"
    infra.start_worker(
        name=python_worker, domain=domain.name, api_token=domain.token,
        redis_url=config.docker_redis_url, redis_password=domain.redis_password,
        tags="python-only", flavor="python", max_concurrency=config.docker_max_concurrency,
    )
    infra.start_worker(
        name=go_worker, domain=domain.name, api_token=domain.token,
        redis_url=config.docker_redis_url, redis_password=domain.redis_password,
        tags="go-only", flavor="go", max_concurrency=config.docker_max_concurrency,
    )
    domain.worker_names.extend([python_worker, go_worker])
    wait_for_worker_online(domain.client, timeout=config.timeout_seconds, count=2)

    workers = domain.client.get("/workers/")
    assert len(workers) == 2, f"expected both pools registered, got: {workers}"

    # Both worker flavors speak the same Redis registration/heartbeat/
    # dispatch protocol — a regression guard against future drift between
    # the Python and Go implementations of worker_protocol_version.
    protocol_versions = {w.get("worker_id"): w.get("worker_protocol_version") for w in workers}
    assert all(protocol_versions.values()), f"expected every worker to report a protocol version, got: {protocol_versions}"
    assert len(set(protocol_versions.values())) == 1, (
        f"expected matching protocol versions across flavors, got: {protocol_versions}"
    )

    # Job affinity-tagged for the Go-only pool must run there, not on the
    # Python-only pool (which the Go job's affinity excludes).
    run = submit_and_wait(
        domain.client,
        {
            "name": "routing-check-go",
            "affinity": {"tags": ["go-only"]},
            "executor": {"type": "shell", "shell": "bash", "script": "echo pinned-to-go"},
            "timeout": 30,
        },
        timeout=config.timeout_seconds,
    )
    assert run.get("status") == "success", run
    assert run.get("worker_id") == go_worker, (
        f"expected the go-only-tagged job to run on '{go_worker}', ran on '{run.get('worker_id')}' instead"
    )

    # And the reverse, for the python-only pool.
    run2 = submit_and_wait(
        domain.client,
        {
            "name": "routing-check-python",
            "affinity": {"tags": ["python-only"]},
            "executor": {"type": "shell", "shell": "bash", "script": "echo pinned-to-python"},
            "timeout": 30,
        },
        timeout=config.timeout_seconds,
    )
    assert run2.get("status") == "success", run2
    assert run2.get("worker_id") == python_worker


def test_python_and_sql_jobs_never_go_to_a_go_worker(domain_factory, infra, config):
    """Python and SQL jobs run only on Python workers. The Go worker advertises
    neither "python" nor "sql" (its image carries no Python at all), and the
    scheduler always requires the job's own executor type, so with only a Go
    worker that matches the job's tags such a job stays pending instead of
    being dispatched to a worker that cannot run it."""
    domain = domain_factory()
    go_worker = f"hydra-accept-{domain.name}-go-caps"
    infra.start_worker(
        name=go_worker, domain=domain.name, api_token=domain.token,
        redis_url=config.docker_redis_url, redis_password=domain.redis_password,
        tags="go-caps", flavor="go", max_concurrency=config.docker_max_concurrency,
    )
    domain.worker_names.append(go_worker)
    wait_for_worker_online(domain.client, timeout=config.timeout_seconds)

    workers = domain.client.get("/workers/")
    go_info = next(w for w in workers if w.get("worker_id") == go_worker)
    capabilities = go_info.get("capabilities") or []
    assert "python" not in capabilities and "sql" not in capabilities, go_info
    assert "shell" in capabilities, go_info

    job_ids = []
    for payload in (
        {
            "name": "routing-python-on-go-only",
            "affinity": {"tags": ["go-caps"]},
            "executor": {"type": "python", "code": "print('should not run on go')"},
            "timeout": 30,
        },
        {
            "name": "routing-sql-on-go-only",
            # A hand-written executor_types list that leaves out "sql" must not let the job through.
            "affinity": {"tags": ["go-caps"], "executor_types": ["shell"]},
            "executor": {"type": "sql", "dialect": "postgres", "connection_uri": "postgresql://unused/db", "query": "SELECT 1"},
            "timeout": 30,
        },
    ):
        job = submit_job(domain.client, payload)
        job_ids.append(job.get("_id") or job.get("id"))

    # Give the scheduler several dispatch passes; nothing may start on the Go worker.
    time.sleep(15)
    for job_id in job_ids:
        for run in domain.client.get(f"/jobs/{job_id}/runs"):
            assert not run.get("worker_id"), f"job {job_id} was dispatched to {run.get('worker_id')}: {run}"
            assert run.get("status") not in TERMINAL_STATES | {"running", "dispatched"}, run
