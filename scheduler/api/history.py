from fastapi import APIRouter, Request

from ..mongo_client import get_db
from .collection_pages import response as page_response
from .collection_pages import window as page_window
from .jobs import _RUN_SUMMARY_PROJECTION, _RUN_TAILS_PROJECTION

router = APIRouter(prefix="/history", tags=["history"])


@router.get("/")
def list_history(request: Request):
    db = get_db()
    domain = getattr(request.state, "domain", "prod")
    is_admin = getattr(request.state, "is_admin", False)
    force_domain = request.query_params.get("domain")
    query = ({"domain": force_domain} if force_domain else {}) if is_admin else {"domain": domain}
    summary = request.query_params.get("summary", "").lower() == "true"
    include_logs = not summary and request.query_params.get("include_logs", "").lower() == "true"
    projection = None if include_logs else _RUN_SUMMARY_PROJECTION if summary else _RUN_TAILS_PROJECTION
    docs, paged, cursor = page_window(
        db.job_runs, request, query, "start_ts", projection,
        legacy_limit=20 if include_logs else 1000,
        page_limit=20 if include_logs else 200,
    )
    for doc in docs:
        doc["_id"] = str(doc["_id"])
    return page_response(docs, paged, cursor)
