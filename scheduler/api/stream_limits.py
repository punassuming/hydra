"""Shared per-process SSE admission and cancellation cleanup."""

import os
import threading
from collections import Counter
from contextlib import suppress

from anyio import move_on_after
from fastapi import HTTPException, Request
from sse_starlette.sse import EventSourceResponse

_lock = threading.Lock()
_active: Counter = Counter()
_total = 0


def _limit(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


class LimitedEventStream(EventSourceResponse):
    """Reserve before sending headers; release even if the body never starts."""

    def __init__(self, request: Request, content):
        super().__init__(content, send_timeout=10)
        self._domain = getattr(request.state, "domain", None) or "prod"
        self._released = False
        global _total
        with _lock:
            if _total >= _limit("HYDRA_SSE_MAX_CONNECTIONS", 128) or _active[self._domain] >= _limit(
                "HYDRA_SSE_MAX_PER_DOMAIN", 32
            ):
                raise HTTPException(429, "too many event streams", headers={"Retry-After": "5"})
            _total += 1
            _active[self._domain] += 1

    async def __call__(self, scope, receive, send):
        global _total
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                with move_on_after(3, shield=True), suppress(Exception):
                    await close()
            with _lock:
                if not self._released:
                    self._released = True
                    _total -= 1
                    _active[self._domain] -= 1
                    if _active[self._domain] == 0:
                        del _active[self._domain]
