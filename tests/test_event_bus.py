"""The scheduler event bus shares events between processes through Redis (API pods and the orchestrator)."""

import json
import queue

from runqueue_fakes import FakeRedis

from scheduler.event_bus import REDIS_CHANNEL, SchedulerEventBus


def _drain(q):
    items = []
    while True:
        try:
            items.append(q.get_nowait())
        except queue.Empty:
            return items


def test_without_redis_events_stay_in_the_process():
    bus = SchedulerEventBus()
    _, q = bus.subscribe()
    bus.publish("job_scheduled", {"job_id": "j1", "domain": "prod"})
    [event] = _drain(q)
    assert event["type"] == "job_scheduled" and event["payload"]["job_id"] == "j1"


def test_events_published_in_one_process_reach_subscribers_of_another():
    r = FakeRedis()
    orchestrator, api = SchedulerEventBus(), SchedulerEventBus()
    orchestrator.connect_redis(lambda: r, listen=False)
    _, q = api.subscribe()
    orchestrator.publish("job_run_lost", {"run_id": "r1", "domain": "prod"})
    [(channel, data)] = r.published
    assert channel == REDIS_CHANNEL
    assert api.handle_redis_message(data) is True
    [event] = _drain(q)
    assert event["type"] == "job_run_lost" and event["payload"]["run_id"] == "r1"


def test_a_process_does_not_deliver_its_own_events_twice():
    r = FakeRedis()
    bus = SchedulerEventBus()
    bus.connect_redis(lambda: r, listen=False)
    _, q = bus.subscribe()
    bus.publish("job_dispatched", {"domain": "prod"})
    [(_, data)] = r.published
    assert bus.handle_redis_message(data) is False
    assert len(_drain(q)) == 1


def test_a_redis_failure_never_breaks_publish():
    class Broken:
        def publish(self, *_a):
            raise ConnectionError("redis down")

    bus = SchedulerEventBus()
    bus.connect_redis(lambda: Broken(), listen=False)
    _, q = bus.subscribe()
    bus.publish("job_scheduled", {"domain": "prod"})
    assert len(_drain(q)) == 1


def test_junk_on_the_channel_is_ignored():
    bus = SchedulerEventBus()
    _, q = bus.subscribe()
    for data in ("not json", json.dumps([1]), json.dumps({"origin": "x", "event": {"no": "type"}})):
        assert bus.handle_redis_message(data) is False
    assert _drain(q) == []
