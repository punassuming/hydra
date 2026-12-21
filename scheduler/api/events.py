import json

from fastapi import APIRouter, Request

from ..event_bus import event_bus
from .stream_limits import LimitedEventStream

router = APIRouter()


@router.get("/events/stream")
async def event_stream(request: Request):
    req_domain = getattr(request.state, "domain", None)
    is_admin = getattr(request.state, "is_admin", False)

    async def event_generator():
        identifier, q = event_bus.subscribe_async()
        try:
            while True:
                event = await q.get()
                ev_domain = (event.get("payload") or {}).get("domain") if isinstance(event, dict) else None
                # A domain token only sees its own domain; domainless events are admin-only.
                if not is_admin and ev_domain != (req_domain or "prod"):
                    continue
                yield {"data": json.dumps(event, default=str)}
        finally:
            event_bus.unsubscribe(identifier)

    return LimitedEventStream(request, event_generator())
