from typing import Dict, List

from hydra_common.execution_mode import SANDBOX_CAPABILITY, SANDBOX_ONLY_CAPABILITY, SANDBOXED, TRUSTED


def user_allowed(job_user: str, allowed_users: List[str]) -> bool:
    return not allowed_users or job_user in allowed_users


def os_matches(job_oses: List[str], worker_os: str) -> bool:
    return not job_oses or worker_os.lower() in {o.lower() for o in job_oses}


def tags_match(job_tags: List[str], worker_tags: List[str]) -> bool:
    # All job tags must be present in worker tags
    if not job_tags:
        return True
    worker_set = {t.lower() for t in worker_tags}
    return all(t.lower() in worker_set for t in job_tags)


def hostnames_match(job_hosts: List[str], worker_host: str) -> bool:
    return not job_hosts or worker_host.lower() in {h.lower() for h in job_hosts}


def subnets_match(job_subnets: List[str], worker_subnet: str) -> bool:
    return not job_subnets or worker_subnet in job_subnets


def deployment_matches(job_types: List[str], worker_type: str) -> bool:
    return not job_types or worker_type.lower() in {t.lower() for t in job_types}


def executor_types_match(job_exec_types: List[str], worker_capabilities: List[str]) -> bool:
    if not job_exec_types:
        return True
    worker_set = {c.lower() for c in worker_capabilities}
    return all(t.lower() in worker_set for t in job_exec_types)


def normalize_affinity(job: Dict) -> Dict:
    """Make affinity.executor_types always include what the job's own executor needs.

    A job can omit executor_types and still be matched only to workers that can run it. An explicit list is kept
    as it is, but the job's own executor type is added when the list leaves it out, so a hand-written list (say
    ``["shell"]`` on a python job) can never send a job to a worker that lacks its executor. That matters because
    the worker flavors differ on purpose: python and SQL jobs run only on Python workers.
    """
    executor = job.get("executor") or {}
    executor_type = executor.get("type", "")
    if not executor_type:
        return job
    required = [executor_type]
    # A SQL-flavored sensor needs a worker with real SQL runtime deps (sqlalchemy importable), not just any worker
    # that can run sensors at all (the HTTP sensor path needs nothing beyond stdlib) -- require both capabilities
    # so dispatch doesn't land on a worker that would fail the poll at runtime.
    if executor_type == "sensor" and executor.get("sensor_type") == "sql":
        required.append("sql")
    affinity = job.get("affinity") or {}
    current = list(affinity.get("executor_types") or [])
    have = {t.lower() for t in current}
    missing = [t for t in required if t.lower() not in have]
    if not missing:
        return job
    return {**job, "affinity": {**affinity, "executor_types": current + missing}}


def passes_affinity(job: Dict, worker: Dict) -> bool:
    mode = job.get("execution_mode", TRUSTED)
    advertised = {c.lower() for c in worker.get("capabilities", [])}
    if mode == SANDBOXED:
        if SANDBOX_CAPABILITY not in advertised:
            return False
    elif mode != TRUSTED or SANDBOX_ONLY_CAPABILITY in advertised:
        return False
    affinity = job.get("affinity", {})
    executor = job.get("executor", {})
    # If job requires impersonation, only allow Linux/macOS workers
    if executor.get("impersonate_user"):
        worker_os = worker.get("os", "").lower()
        if worker_os not in ("linux", "darwin"):
            return False
    return (
        os_matches(affinity.get("os", []), worker.get("os", ""))
        and tags_match(affinity.get("tags", []), worker.get("tags", []))
        and user_allowed(job.get("user", ""), worker.get("allowed_users", []))
        and hostnames_match(affinity.get("hostnames", []), worker.get("hostname", ""))
        and subnets_match(affinity.get("subnets", []), worker.get("subnet", ""))
        and deployment_matches(affinity.get("deployment_types", []), worker.get("deployment_type", ""))
        and executor_types_match(affinity.get("executor_types", []), worker.get("capabilities", []))
    )
