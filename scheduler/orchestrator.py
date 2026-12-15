"""Orchestration bootstrap for Hydra's control-plane loops.

Provides ``OrchestratorManager``, a lightweight registry for background
reconciliation threads (scheduling, dispatch, failover, event ingestion,
timeout/SLA monitoring, run-queue reconciliation).

Usage — combined mode (API + orchestrator in one process, the default):

    mgr = create_standard_orchestrator()
    mgr.start()          # starts loops + heartbeat thread
    ...
    mgr.stop()           # signals stop_event and joins threads

Usage — API-only mode (``HYDRA_MODE=api``):
    # Don't create or start a manager; the standalone orchestrator process
    # runs the loops and writes the heartbeat independently.

The manager also writes a lightweight heartbeat key to Redis
(``hydra:orchestrator:heartbeat``) so operators and the ``/health/orchestration``
endpoint can distinguish "API is up" from "orchestration is healthy".

Several orchestrators may run at once (two replicas of the separated
orchestrator, or several combined API pods). An :class:`OrchestratorLease`
in Redis (``hydra:orchestrator:lease``, ``SET NX PX``, renewed) decides
which one runs the control-plane loops; the others are hot standbys that
take over when the holder stops renewing. Loops registered with
``leader_only=False`` (the per-process MongoDB health check) run everywhere.
"""

import json
import os
import socket
import threading
import time
import uuid
from typing import Callable, List, Optional, Tuple

from .redis_client import get_redis
from .utils.logging import setup_logging

log = setup_logging("scheduler.orchestrator")

# Redis key written by the running orchestrator.
ORCHESTRATOR_HEARTBEAT_KEY = "hydra:orchestrator:heartbeat"
# How often (seconds) the heartbeat is refreshed.
HEARTBEAT_INTERVAL = 10
# TTL (seconds) set on the Redis key; if the process dies the key expires.
HEARTBEAT_TTL = 30

# Redis key naming the orchestrator that runs the control-plane loops.
ORCHESTRATOR_LEASE_KEY = "hydra:orchestrator:lease"
# Prefix of the keys each standby orchestrator writes (``<prefix><holder id>``).
ORCHESTRATOR_STANDBY_PREFIX = "hydra:orchestrator:standby:"
# How long (seconds) a lease lasts without renewal. A standby takes over at most
# this long after the holder dies; the holder renews every third of it and stops
# its loops once two thirds pass without a successful renewal, so its loops are
# stopped before the key can expire and another orchestrator can take it.
LEASE_TTL_SECONDS = float(os.getenv("HYDRA_ORCHESTRATOR_LEASE_TTL_SECONDS", "15") or 15)

# Renew only while we still hold the lease (compare-and-expire).
_RENEW_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end"
)
# Release only our own lease (compare-and-delete).
_RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def _default_holder_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class OrchestratorLease:
    """A renewed Redis lease that elects one orchestrator among several.

    :meth:`tick` makes one acquire-or-renew attempt; the manager calls it every
    :attr:`renew_interval` seconds. While the lease is held, :meth:`current_term`
    returns an event that is set when leadership ends (lost, given up, or the
    manager stops), which is the stop event the leader-only loops run with.
    """

    def __init__(
        self,
        holder_id: Optional[str] = None,
        ttl_seconds: float = LEASE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("lease ttl must be positive")
        self.holder_id = holder_id or _default_holder_id()
        self.ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._term: Optional[threading.Event] = None
        self._last_renewed = 0.0

    @property
    def renew_interval(self) -> float:
        return self.ttl_seconds / 3

    @property
    def _step_down_after(self) -> float:
        return self.ttl_seconds * 2 / 3

    @property
    def is_leader(self) -> bool:
        with self._lock:
            return self._term is not None

    def current_term(self) -> Optional[threading.Event]:
        with self._lock:
            return self._term

    def wait_for_term(self, timeout: float) -> Optional[threading.Event]:
        """Block up to *timeout* seconds until this process leads; return the term event or None."""
        with self._changed:
            if self._term is None:
                self._changed.wait(timeout)
            return self._term

    def tick(self) -> bool:
        """Acquire or renew the lease once. Returns whether this process leads afterwards."""
        ttl_ms = int(self.ttl_seconds * 1000)
        now = self._clock()
        held: Optional[bool]
        try:
            r = get_redis()
            held = False
            if self.is_leader:
                held = bool(r.eval(_RENEW_SCRIPT, 1, ORCHESTRATOR_LEASE_KEY, self.holder_id, ttl_ms))
            if not held:
                # Free (first start, holder gone, or Redis lost the key): take it.
                held = bool(r.set(ORCHESTRATOR_LEASE_KEY, self.holder_id, nx=True, px=ttl_ms))
        except Exception as exc:
            log.warning("Orchestrator lease check failed: %s", exc)
            held = None

        if held:
            self._last_renewed = now
            self._begin_term()
        elif held is False:
            self._end_term("another orchestrator holds the lease")
        elif self.is_leader and now - self._last_renewed >= self._step_down_after:
            # Can't reach Redis: stop before the lease can expire and pass to someone else.
            self._end_term("lease could not be renewed")
        return self.is_leader

    def release(self) -> None:
        """Give the lease up (clean shutdown) so a standby takes over at once."""
        self._end_term("orchestrator stopping")
        try:
            get_redis().eval(_RELEASE_SCRIPT, 1, ORCHESTRATOR_LEASE_KEY, self.holder_id)
        except Exception as exc:
            log.warning("Orchestrator lease release failed: %s", exc)

    def end_term(self) -> None:
        """Stop the leader-only loops without giving the lease up."""
        self._end_term("orchestrator stopping")

    def _begin_term(self) -> None:
        with self._changed:
            if self._term is None:
                self._term = threading.Event()
                log.info("Orchestrator %s now leads the control plane", self.holder_id)
                self._changed.notify_all()

    def _end_term(self, reason: str) -> None:
        with self._changed:
            term, self._term = self._term, None
            if term is not None:
                term.set()
                log.warning("Orchestrator %s stepped down: %s", self.holder_id, reason)
                self._changed.notify_all()


class OrchestratorManager:
    """Manages a set of named background loop threads.

    Each loop function must accept a single argument — a :class:`threading.Event`
    — and return when that event is set.

    The manager also runs a heartbeat thread that periodically writes a
    JSON payload to ``hydra:orchestrator:heartbeat`` in Redis so the
    health endpoint can report orchestration status independently of API
    availability.

    With a *lease*, loops registered as leader-only run only while this
    process holds it (each loop gets the lease term's event as its stop
    event, and starts again on the next term); without one, every loop runs
    as soon as :meth:`start` is called.
    """

    def __init__(self, lease: Optional[OrchestratorLease] = None) -> None:
        self._loops: List[Tuple[str, Callable, bool]] = []
        self._threads: List[Tuple[str, threading.Thread]] = []
        self.stop_event: threading.Event = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._lease = lease
        self._lease_thread: threading.Thread | None = None

    @property
    def lease(self) -> Optional[OrchestratorLease]:
        return self._lease

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register(self, name: str, fn: Callable, *, leader_only: bool = True) -> "OrchestratorManager":
        """Register a loop function under *name*. Returns self for chaining.

        *leader_only* loops run only while this process holds the lease (when
        the manager has one); others run in every orchestrator process.
        """
        self._loops.append((name, fn, leader_only))
        return self

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start all registered loops and the heartbeat writer."""
        if self.stop_event.is_set():
            raise RuntimeError("OrchestratorManager.start() called after stop_event is already set")
        if self._lease is not None:
            # Try once before the loop threads start, so a lone orchestrator leads at once.
            self._lease.tick()
            self._lease_thread = threading.Thread(target=self._lease_loop, daemon=True, name="orchestrator-lease")
            self._lease_thread.start()
        for name, fn, leader_only in self._loops:
            if self._lease is not None and leader_only:
                target, args = self._run_while_leader, (name, fn)
            else:
                target, args = fn, (self.stop_event,)
            t = threading.Thread(target=target, args=args, daemon=True, name=f"orchestrator-{name}")
            t.start()
            self._threads.append((name, t))
        log.info(
            "Orchestration loops started (%d): %s",
            len(self._threads),
            [n for n, _ in self._threads],
        )
        self._start_heartbeat()

    def stop(self, join_timeout: float = 2.0) -> None:
        """Signal all loops to stop and wait for them to finish."""
        log.info("Stopping orchestration loops")
        self.stop_event.set()
        if self._lease is not None:
            self._lease.end_term()
        for _name, t in self._threads:
            t.join(timeout=join_timeout)
        if self._lease is not None:
            if self._lease_thread is not None:
                self._lease_thread.join(timeout=join_timeout)
            # Only after the loops have returned, so a standby never overlaps them.
            self._lease.release()

    def _lease_loop(self) -> None:
        assert self._lease is not None
        while not self.stop_event.wait(self._lease.renew_interval):
            self._lease.tick()

    def _run_while_leader(self, name: str, fn: Callable) -> None:
        """Run *fn* for each lease term this process holds, until the manager stops."""
        assert self._lease is not None
        while not self.stop_event.is_set():
            term = self._lease.wait_for_term(timeout=1.0)
            if term is None or self.stop_event.is_set():
                continue
            log.info("Loop %s starting (this orchestrator leads)", name)
            try:
                fn(term)
            except Exception:
                log.exception("Loop %s crashed; restarting", name)
                self.stop_event.wait(1.0)

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def loop_names(self) -> List[str]:
        return [n for n, _, _ in self._loops]

    def is_alive(self) -> bool:
        """Return True if at least one loop thread is still running."""
        return any(t.is_alive() for _, t in self._threads)

    # ------------------------------------------------------------------
    # Heartbeat
    # ------------------------------------------------------------------

    def _start_heartbeat(self) -> None:
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            daemon=True,
            name="orchestrator-heartbeat",
        )
        self._heartbeat_thread.start()

    def _leads(self) -> bool:
        return self._lease is None or self._lease.is_leader

    def _heartbeat_loop(self) -> None:
        loop_names = self.loop_names
        holder = self._lease.holder_id if self._lease is not None else None
        while not self.stop_event.is_set():
            try:
                data = {"ts": time.time(), "loops": loop_names}
                if holder is not None:
                    data["holder"] = holder
                if self._leads():
                    get_redis().set(ORCHESTRATOR_HEARTBEAT_KEY, json.dumps(data), ex=HEARTBEAT_TTL)
                else:
                    # Standbys announce themselves without touching the leader's heartbeat.
                    get_redis().set(f"{ORCHESTRATOR_STANDBY_PREFIX}{holder}", json.dumps(data), ex=HEARTBEAT_TTL)
            except Exception as exc:
                log.warning("Orchestrator heartbeat write failed: %s", exc)
            self.stop_event.wait(HEARTBEAT_INTERVAL)
        # Clear our own heartbeat on clean shutdown so stale data is not left behind.
        try:
            if holder is None:
                get_redis().delete(ORCHESTRATOR_HEARTBEAT_KEY)
            else:
                get_redis().delete(f"{ORCHESTRATOR_STANDBY_PREFIX}{holder}")
                raw = get_redis().get(ORCHESTRATOR_HEARTBEAT_KEY)
                if raw and json.loads(raw).get("holder") == holder:
                    get_redis().delete(ORCHESTRATOR_HEARTBEAT_KEY)
        except Exception:
            log.exception("Failed to clear orchestrator heartbeat during shutdown")


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def _lease_enabled() -> bool:
    return os.getenv("HYDRA_ORCHESTRATOR_LEASE", "true").strip().lower() not in ("0", "false", "no", "off")


def create_standard_orchestrator() -> OrchestratorManager:
    """Return an ``OrchestratorManager`` pre-loaded with all standard loops.

    The manager elects a leader through :class:`OrchestratorLease` (set
    ``HYDRA_ORCHESTRATOR_LEASE=false`` to run every loop unconditionally, as
    releases before 0.4 did). Every loop but **mongo_health_check** is
    leader-only: dispatch and event ingestion included, because two
    processes consuming the same run-event list could record a run's end
    before its start.

    Loops registered:

    * **scheduling** — dispatch pending jobs from the domain queue to workers
    * **failover** — requeue jobs from offline workers; prune stale worker records
    * **schedule_trigger** — advance cron/interval schedules and enqueue due runs
    * **run_event** — consume ``run_events:<domain>`` from Redis → persist to MongoDB
    * **timeout** — mark stale running jobs as failed
    * **sla** — check SLA deadlines and emit alerts
    * **reconcile** — keep the Redis queues in step with the run documents
      (due retries, runs Redis lost, dispatched runs no worker holds)
    * **redis_acl_reconcile** — periodically re-apply persisted worker Redis ACL
      users, so a Redis-only restart self-heals without needing the scheduler
      to also restart
    * **mongo_health_check** — periodically ping MongoDB and reset the client
      singleton on persistent failure, so a topology change (e.g. a
      replica-set failover) doesn't leave the process stuck on a stale
      connection pool
    * **run_retention** — purge job_runs older than HYDRA_RUN_RETENTION_DAYS;
      disabled (no-op) unless that env var is set to a positive value
    """
    from .run_events import run_event_loop
    from .scheduler import (
        failover_loop,
        mongo_health_check_loop,
        redis_acl_reconciliation_loop,
        run_reconcile_loop,
        run_retention_loop,
        schedule_trigger_loop,
        scheduling_loop,
        sla_monitoring_loop,
        timeout_enforcement_loop,
    )

    mgr = OrchestratorManager(lease=OrchestratorLease() if _lease_enabled() else None)
    mgr.register("scheduling", scheduling_loop)
    mgr.register("failover", failover_loop)
    mgr.register("schedule_trigger", schedule_trigger_loop)
    mgr.register("run_event", run_event_loop)
    mgr.register("timeout", timeout_enforcement_loop)
    mgr.register("sla", sla_monitoring_loop)
    mgr.register("reconcile", run_reconcile_loop)
    mgr.register("redis_acl_reconcile", redis_acl_reconciliation_loop)
    mgr.register("mongo_health_check", mongo_health_check_loop, leader_only=False)
    mgr.register("run_retention", run_retention_loop)
    return mgr
