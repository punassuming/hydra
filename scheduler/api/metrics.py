"""``GET /metrics`` (Prometheus text format) and ``GET /metrics/queue`` (JSON for KEDA). See scheduler/metrics.py.

Both need ``HYDRA_METRICS_TOKEN`` as a bearer token or the admin token, unless ``HYDRA_METRICS_PUBLIC`` is set
(checked in scheduler/utils/auth.py).
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

from .. import metrics
from ..mongo_client import get_db
from ..redis_client import get_redis

router = APIRouter()

_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


@router.get("/metrics", response_class=PlainTextResponse)
def prometheus_metrics():
    return PlainTextResponse(metrics.render(get_redis(), get_db()), media_type=_CONTENT_TYPE)


@router.get("/metrics/queue")
def queue_metrics(request: Request, domain: str = ""):
    """Queue numbers for one domain. ``demand`` (pending + dispatched + running) is what a worker pool scales on."""
    domain = (domain or "").strip()
    if not domain:
        raise HTTPException(status_code=422, detail="domain is required")
    numbers = metrics.queue_numbers(get_redis(), get_db(), domain)
    return {"domain": domain, **numbers}
