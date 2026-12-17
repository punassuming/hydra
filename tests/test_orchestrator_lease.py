"""Leader election between orchestrators (Phase 2c).

Several orchestrators may run at once; the Redis lease picks the one that
runs the control-plane loops, and a standby takes over when the holder dies
or stops renewing.
"""

import json
import threading
import time
import unittest
from unittest.mock import patch

from scheduler.orchestrator import (
    _RELEASE_SCRIPT,
    _RENEW_SCRIPT,
    ORCHESTRATOR_HEARTBEAT_KEY,
    ORCHESTRATOR_LEASE_KEY,
    ORCHESTRATOR_STANDBY_PREFIX,
    OrchestratorLease,
    OrchestratorManager,
    create_standard_orchestrator,
)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class LeaseRedis:
    """Just enough Redis for the lease: string keys with millisecond expiry on a fake clock."""

    def __init__(self, clock):
        self.clock = clock
        self.data = {}
        self.expires = {}
        self.down = False
        self.lock = threading.Lock()

    def _check(self):
        if self.down:
            raise ConnectionError("redis down")

    def _alive(self, key):
        exp = self.expires.get(key)
        if exp is not None and self.clock() >= exp:
            self.data.pop(key, None)
            self.expires.pop(key, None)
        return key in self.data

    def get(self, key):
        self._check()
        with self.lock:
            return self.data.get(key) if self._alive(key) else None

    def set(self, key, value, nx=False, px=None, ex=None):
        self._check()
        with self.lock:
            if nx and self._alive(key):
                return None
            self.data[key] = value
            self.expires.pop(key, None)
            if px is not None:
                self.expires[key] = self.clock() + px / 1000
            elif ex is not None:
                self.expires[key] = self.clock() + ex
            return True

    def delete(self, *keys):
        self._check()
        with self.lock:
            n = 0
            for key in keys:
                if self._alive(key):
                    n += 1
                self.data.pop(key, None)
                self.expires.pop(key, None)
            return n

    def scan_iter(self, match=None):
        self._check()
        prefix = (match or "*").rstrip("*")
        with self.lock:
            return [k for k in list(self.data) if self._alive(k) and k.startswith(prefix)]

    def eval(self, script, numkeys, key, holder, *args):
        self._check()
        with self.lock:
            if not (self._alive(key) and self.data[key] == holder):
                return 0
            if script == _RENEW_SCRIPT:
                self.expires[key] = self.clock() + int(args[0]) / 1000
                return 1
            if script == _RELEASE_SCRIPT:
                self.data.pop(key, None)
                self.expires.pop(key, None)
                return 1
        raise AssertionError("unexpected script")


class TestOrchestratorLease(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.redis = LeaseRedis(self.clock)
        patcher = patch("scheduler.orchestrator.get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    def lease(self, name):
        return OrchestratorLease(holder_id=name, ttl_seconds=15, clock=self.clock)

    def test_only_one_of_two_orchestrators_leads(self):
        a, b = self.lease("a"), self.lease("b")
        self.assertTrue(a.tick())
        self.assertFalse(b.tick())
        self.assertEqual(self.redis.get(ORCHESTRATOR_LEASE_KEY), "a")
        # Renewal keeps it with the holder.
        self.clock.now += 5
        self.assertTrue(a.tick())
        self.assertFalse(b.tick())

    def test_standby_takes_over_after_the_holder_stops_renewing(self):
        a, b = self.lease("a"), self.lease("b")
        a.tick()
        self.clock.now += 14
        self.assertFalse(b.tick())
        self.clock.now += 1.5
        self.assertTrue(b.tick())
        self.assertEqual(self.redis.get(ORCHESTRATOR_LEASE_KEY), "b")
        # The old holder learns it lost and ends its term.
        self.assertFalse(a.tick())
        self.assertIsNone(a.current_term())

    def test_losing_the_lease_sets_the_term_event(self):
        a, b = self.lease("a"), self.lease("b")
        a.tick()
        term = a.current_term()
        self.assertIsNotNone(term)
        self.clock.now += 16
        b.tick()
        a.tick()
        self.assertTrue(term.is_set())
        self.assertFalse(a.is_leader)

    def test_holder_steps_down_before_its_lease_can_expire_when_redis_is_unreachable(self):
        a, b = self.lease("a"), self.lease("b")
        a.tick()
        term = a.current_term()
        self.redis.down = True
        self.clock.now += 5
        self.assertTrue(a.tick())  # one failed renewal is tolerated
        self.clock.now += 5.1  # 10.1s since the last renewal, past two thirds of 15
        self.assertFalse(a.tick())
        self.assertTrue(term.is_set())
        # Its loops are stopped before anyone else can take the lease.
        self.redis.down = False
        self.assertFalse(b.tick())
        self.clock.now += 5
        self.assertTrue(b.tick())

    def test_release_hands_over_at_once_and_never_frees_someone_elses_lease(self):
        a, b = self.lease("a"), self.lease("b")
        a.tick()
        b.release()
        self.assertEqual(self.redis.get(ORCHESTRATOR_LEASE_KEY), "a")
        a.release()
        self.assertIsNone(self.redis.get(ORCHESTRATOR_LEASE_KEY))
        self.assertTrue(b.tick())

    def test_lease_lost_with_redis_is_taken_again(self):
        a = self.lease("a")
        a.tick()
        term = a.current_term()
        self.redis.data.clear()  # Redis restarted without persistence
        self.assertTrue(a.tick())
        self.assertIs(a.current_term(), term)


def _wait(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class TestManagerWithLease(unittest.TestCase):
    def setUp(self):
        self.clock = time.monotonic
        self.redis = LeaseRedis(self.clock)
        patcher = patch("scheduler.orchestrator.get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    def manager(self, name, ttl=0.6):
        runs = {"leader": 0, "everywhere": 0}
        active = {"leader": threading.Event()}

        def leader_loop(stop):
            runs["leader"] += 1
            active["leader"].set()
            stop.wait()
            active["leader"].clear()

        def everywhere_loop(stop):
            runs["everywhere"] += 1
            stop.wait()

        mgr = OrchestratorManager(lease=OrchestratorLease(holder_id=name, ttl_seconds=ttl))
        mgr.register("leader_loop", leader_loop)
        mgr.register("everywhere", everywhere_loop, leader_only=False)
        return mgr, runs, active

    def test_leader_only_loops_run_on_one_manager_and_move_on_stop(self):
        a, a_runs, a_active = self.manager("a")
        b, b_runs, b_active = self.manager("b")
        a.start()
        self.addCleanup(a.stop)
        self.assertTrue(_wait(a_active["leader"].is_set))
        b.start()
        self.addCleanup(b.stop)
        self.assertTrue(_wait(lambda: b_runs["everywhere"] == 1))
        time.sleep(0.4)
        self.assertEqual(b_runs["leader"], 0)
        self.assertEqual(self.redis.get(ORCHESTRATOR_LEASE_KEY), "a")

        a.stop()
        self.assertFalse(a_active["leader"].is_set())
        self.assertTrue(_wait(b_active["leader"].is_set))
        self.assertEqual(self.redis.get(ORCHESTRATOR_LEASE_KEY), "b")

    def test_heartbeat_is_written_by_the_leader_and_standbys_announce_themselves(self):
        a, _, a_active = self.manager("a")
        b, _, _ = self.manager("b")
        a.start()
        self.addCleanup(a.stop)
        self.assertTrue(_wait(a_active["leader"].is_set))
        b.start()
        self.addCleanup(b.stop)
        self.assertTrue(_wait(lambda: self.redis.get(f"{ORCHESTRATOR_STANDBY_PREFIX}b") is not None))
        beat = json.loads(self.redis.get(ORCHESTRATOR_HEARTBEAT_KEY))
        self.assertEqual(beat["holder"], "a")


class TestStandardOrchestratorLease(unittest.TestCase):
    def test_lease_on_by_default_and_mongo_health_check_runs_everywhere(self):
        mgr = create_standard_orchestrator()
        self.assertIsNotNone(mgr.lease)
        leader_only = {name: lo for name, _fn, lo in mgr._loops}
        self.assertFalse(leader_only["mongo_health_check"])
        self.assertTrue(all(lo for name, lo in leader_only.items() if name != "mongo_health_check"))

    def test_lease_can_be_turned_off(self):
        with patch.dict("os.environ", {"HYDRA_ORCHESTRATOR_LEASE": "false"}):
            mgr = create_standard_orchestrator()
        self.assertIsNone(mgr.lease)


class TestOrchestrationHealthReportsTheLeader(unittest.TestCase):
    def test_leader_and_standbys(self):
        from scheduler.api.health import orchestration_health

        redis = LeaseRedis(time.monotonic)
        redis.set(ORCHESTRATOR_HEARTBEAT_KEY, json.dumps({"ts": time.time(), "loops": ["scheduling"], "holder": "a"}))
        redis.set(ORCHESTRATOR_LEASE_KEY, "a")
        redis.set(f"{ORCHESTRATOR_STANDBY_PREFIX}b", "{}")
        with patch("scheduler.api.health.get_redis", return_value=redis):
            data = orchestration_health()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["leader"], "a")
        self.assertEqual(data["standbys"], ["b"])


if __name__ == "__main__":
    unittest.main()
