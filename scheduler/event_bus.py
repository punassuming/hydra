"""Scheduler events (job scheduled, run dispatched, run lost, ...) for the UI's live feed (``/events/stream``).

Each process keeps its own subscriber queues. Once :meth:`SchedulerEventBus.connect_redis` has been called, every
event is also published on the Redis channel ``hydra:events``, and a process that serves the feed (``listen=True``)
passes on events that other processes published. That matters where the API and the orchestrator run as separate
processes or pods (the Helm layout, ``HYDRA_MODE=api`` plus the orchestrator entrypoint): events raised by the
orchestrator still reach the browsers connected to any API replica. Without Redis it works within one process, as
before.
"""

import asyncio
import json
import logging
import queue
import threading
import time
import uuid
from typing import Callable, Dict, Optional, Tuple

log = logging.getLogger("scheduler.event_bus")

REDIS_CHANNEL = "hydra:events"


class AsyncSubscriber:
    """One bounded queue and a coalesced, thread-safe event-loop wakeup."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._ready = asyncio.Event()
        self._queue: queue.Queue = queue.Queue(maxsize=256)
        self._lock = threading.Lock()

    def put_nowait(self, event: Dict) -> None:
        with self._lock:
            was_empty = self._queue.empty()
            self._queue.put_nowait(event)
            if was_empty:
                try:
                    self._loop.call_soon_threadsafe(self._ready.set)
                except RuntimeError:
                    # A publisher can hold a snapshot after its stream unsubscribed.
                    pass

    async def get(self) -> Dict:
        while True:
            await self._ready.wait()
            with self._lock:
                try:
                    event = self._queue.get_nowait()
                except queue.Empty:
                    self._ready.clear()
                    continue
                if self._queue.empty():
                    self._ready.clear()
                return event


class SchedulerEventBus:
    def __init__(self):
        self._subscribers: Dict[str, queue.Queue | AsyncSubscriber] = {}
        self._lock = threading.Lock()
        self._origin = uuid.uuid4().hex
        self._get_redis: Optional[Callable] = None
        self._listener: Optional[threading.Thread] = None
        self._stop = threading.Event()

    # -- local subscribers -------------------------------------------------
    def subscribe(self) -> Tuple[str, queue.Queue]:
        identifier = f"sub-{time.time_ns()}-{uuid.uuid4().hex[:6]}"
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers[identifier] = q
        return identifier, q

    def subscribe_async(self) -> Tuple[str, AsyncSubscriber]:
        identifier = f"sub-{time.time_ns()}-{uuid.uuid4().hex[:6]}"
        subscriber = AsyncSubscriber()
        with self._lock:
            self._subscribers[identifier] = subscriber
        return identifier, subscriber

    def unsubscribe(self, identifier: str):
        with self._lock:
            self._subscribers.pop(identifier, None)

    def _deliver(self, event: Dict):
        with self._lock:
            queues = list(self._subscribers.values())
        for q in queues:
            try:
                q.put_nowait(event)
            except queue.Full:
                # drop events for slow consumers
                continue

    def publish(self, event_type: str, payload: Dict):
        event = {
            "type": event_type,
            "payload": payload,
            "ts": time.time(),
        }
        self._deliver(event)
        get_redis = self._get_redis
        if get_redis is not None:
            try:
                get_redis().publish(REDIS_CHANNEL, json.dumps({"origin": self._origin, "event": event}, default=str))
            except Exception as exc:  # the live feed is best effort; never fail the caller over it
                log.debug("event bus: Redis publish failed: %s", exc)

    # -- Redis ---------------------------------------------------------------
    def connect_redis(self, get_redis: Callable, *, listen: bool) -> None:
        """Share events through Redis. ``listen`` starts the thread that passes on other processes' events."""
        self._get_redis = get_redis
        if listen and (self._listener is None or not self._listener.is_alive()):
            self._stop.clear()
            self._listener = threading.Thread(target=self._listen, daemon=True, name="event-bus-redis")
            self._listener.start()

    def disconnect_redis(self) -> None:
        self._stop.set()
        self._get_redis = None

    def handle_redis_message(self, data) -> bool:
        """Pass on one message from the channel. Returns True when it was delivered locally."""
        try:
            message = json.loads(data)
        except (TypeError, ValueError):
            return False
        if not isinstance(message, dict) or message.get("origin") == self._origin:
            return False  # our own event, already delivered when it was published
        event = message.get("event")
        if not isinstance(event, dict) or "type" not in event:
            return False
        self._deliver(event)
        return True

    def _listen(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            get_redis = self._get_redis
            if get_redis is None:
                return
            pubsub = None
            try:
                pubsub = get_redis().pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(REDIS_CHANNEL)
                backoff = 1.0
                while not self._stop.is_set():
                    message = pubsub.get_message(timeout=1.0)
                    if message and message.get("type") == "message":
                        self.handle_redis_message(message.get("data"))
            except Exception as exc:
                log.warning("event bus: Redis subscription lost (%s); retrying in %.0fs", exc, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
            finally:
                if pubsub is not None:
                    try:
                        pubsub.close()
                    except Exception:
                        pass


event_bus = SchedulerEventBus()
