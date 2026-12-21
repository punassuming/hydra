"""Reduced projections and explicitly allowlisted launch operations for scoped tokens."""

from __future__ import annotations

import json
import time
from typing import Annotated
from uuid import UUID, uuid5

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict
from pymongo.errors import DuplicateKeyError
from redis.exceptions import RedisError

from ..mongo_client import get_db
from ..redis_client import get_redis
from ..utils import run_queue
from ..utils.auth import request_user
from ..utils.scoped_principals import Principal

router = APIRouter(prefix="/ops")
_PROJECTION = {"_id": 1, "job_id": 1, "status": 1, "start_ts": 1, "end_ts": 1}
_TRIGGER_NAMESPACE = UUID("51019605-51d6-43ae-9d25-14553b9ffe25")
_RATE_LIMIT_PER_MINUTE = 30
_RATE_LUA = """
local n = redis.call("INCR", KEYS[1])
if n == 1 then
  redis.call("EXPIRE", KEYS[1], 120)
end
return n
"""


class LaunchBody(BaseModel):
    # A trigger token cannot change a job's command, parameters or target.
    model_config = ConfigDict(extra="forbid")


def _scope(request: Request, role: str) -> Principal:
    context = getattr(request.state, "scoped_principal", None)
    if not isinstance(context, Principal) or context.role != role:
        raise HTTPException(403, "scoped credential required")
    return context


def _safe_run(doc: dict) -> dict:
    return {
        "_id": str(doc["_id"]),
        "job_id": str(doc.get("job_id", "")),
        **{key: doc.get(key) for key in ("status", "start_ts", "end_ts")},
    }


def _limit_launches(r, principal: Principal) -> None:
    minute = int(time.time()) // 60
    key = f"scoped_launch_rate:{principal.domain}:{principal.name}:{minute}"
    try:
        count = r.eval(_RATE_LUA, 1, key)
    except RedisError:
        raise HTTPException(503, "scoped launch limit unavailable") from None
    if count > _RATE_LIMIT_PER_MINUTE:
        raise HTTPException(429, "scoped launch rate limit reached", headers={"Retry-After": "60"})


@router.get("/runs")
def recent_runs(request: Request, limit: Annotated[int, Query(ge=1, le=50)] = 10):
    principal = _scope(request, "observer")
    cursor = get_db().job_runs.find({"domain": principal.domain}, _PROJECTION).sort([("start_ts", -1), ("_id", -1)])
    return {"runs": [_safe_run(doc) for doc in cursor.limit(limit)]}


@router.get("/runs/{run_id}")
def run_status(run_id: str, request: Request):
    principal = _scope(request, "observer")
    runs = get_db().job_runs
    run = runs.find_one({"_id": run_id, "domain": principal.domain}, _PROJECTION)
    if not run and ObjectId.is_valid(run_id):
        run = runs.find_one({"_id": ObjectId(run_id), "domain": principal.domain}, _PROJECTION)
    if not run:
        raise HTTPException(404, "run not found")
    return _safe_run(run)


@router.get("/queue")
def queue(request: Request):
    principal = _scope(request, "observer")
    runs = get_db().job_runs
    return {state: runs.count_documents({"domain": principal.domain, "status": state}) for state in ("pending", "running")}


@router.post("/jobs/{job_id}/run", status_code=202)
def trigger_job(
    job_id: str,
    request: Request,
    idempotency_key: Annotated[UUID, Header()],
    _body: LaunchBody = LaunchBody(),
):
    principal = _scope(request, "trigger")
    if job_id not in principal.job_ids:
        raise HTTPException(403, "job not permitted")
    db = get_db()
    # Bind an idempotency key to the caller and operation while that run remains
    # in history; do not expose or persist the supplied raw bearer credential.
    run_id = uuid5(_TRIGGER_NAMESPACE, json.dumps([principal.domain, principal.name, job_id, str(idempotency_key)])).hex
    run_filter = {"_id": run_id, "domain": principal.domain, "job_id": job_id}
    existing = db.job_runs.find_one(run_filter, {"_id": 1})
    if not existing:
        job = db.job_definitions.find_one({"_id": job_id, "domain": principal.domain})
        if not job:
            raise HTTPException(404, "job not found")
        redis = get_redis()
        _limit_launches(redis, principal)
        try:
            run_queue.enqueue_run(
                redis, db, job, reason="scoped_manual_run", run_id=run_id, domain=principal.domain,
                # A scoped launch never supplies run parameters.
                extra={"requested_by": request_user(request)},
            )
        except DuplicateKeyError:
            if db.job_runs.find_one(run_filter, {"_id": 1}) is None:
                raise HTTPException(409, "run identity conflict") from None
    return {"job_id": job_id, "run_id": run_id, "queued": True}
