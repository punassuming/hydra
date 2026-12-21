from ..config import get_domain
from ..redis_client import get_redis


def incr_running(worker_id: str, delta: int) -> int:
    r = get_redis()
    key = f"workers:{get_domain()}:{worker_id}"
    return r.hincrby(key, "current_running", delta)


def add_active_job(worker_id: str, run_id: str):
    """Add a run to the worker's running set. Members are run ids (job ids before 0.6)."""
    r = get_redis()
    r.sadd(f"worker_running_set:{get_domain()}:{worker_id}", run_id)


def remove_active_job(worker_id: str, run_id: str):
    r = get_redis()
    r.srem(f"worker_running_set:{get_domain()}:{worker_id}", run_id)
