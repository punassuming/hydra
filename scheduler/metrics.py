"""Prometheus metrics for the full edition, with no extra dependency.

Two kinds of numbers:

* **Counters and histograms** (runs started and finished, run duration, time spent queued, retries, SLA misses) are
  incremented where the event is handled, which is the leader orchestrator. They live in one Redis hash so every
  scheduler replica serves the same totals and they survive restarts; Prometheus' ``rate()`` copes with the rare
  reset when Redis loses them.
* **Gauges** (queue depth, active runs, workers and their slots, orchestrator health, pipeline runs) are read from
  Redis and MongoDB when ``GET /metrics`` is scraped.

``GET /metrics/queue?domain=<d>`` answers the same queue numbers as JSON for KEDA's ``metrics-api`` scaler.

Recording never raises: metrics must not break run handling.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from typing import Dict, Iterable, List, Optional, Tuple

from .utils.logging import setup_logging

log = setup_logging("scheduler.metrics")

METRICS_KEY = "hydra:metrics:v1"

# Seconds. Runs range from sub-second shell commands to multi-hour batch jobs.
DURATION_BUCKETS = (1, 5, 15, 30, 60, 120, 300, 600, 1800, 3600, 7200, 21600, 86400)
QUEUE_WAIT_BUCKETS = (0.5, 1, 2, 5, 10, 30, 60, 120, 300, 900, 3600)

_HELP: Dict[str, Tuple[str, str]] = {
    "hydra_runs_started_total": ("counter", "Runs a worker started."),
    "hydra_runs_finished_total": ("counter", "Runs that ended, by final status of that attempt."),
    "hydra_run_retries_total": ("counter", "Retries queued after a failed or timed-out run."),
    "hydra_sla_misses_total": ("counter", "Runs that went past their job's SLA."),
    "hydra_run_events_dead_total": ("counter", "Run events parked after failing every retry (their runs need a look)."),
    "hydra_run_duration_seconds": ("histogram", "How long runs took, start to end."),
    "hydra_run_queue_wait_seconds": ("histogram", "Time from a run being queued to a worker starting it."),
    "hydra_queue_pending": ("gauge", "Runs waiting for a worker."),
    "hydra_queue_delayed": ("gauge", "Runs waiting for a retry delay or a later start time."),
    "hydra_runs_active": ("gauge", "Runs handed to a worker (dispatched) or executing (running)."),
    "hydra_queue_demand": ("gauge", "Pending plus dispatched plus running runs: the work that needs a worker slot."),
    "hydra_workers": ("gauge", "Registered workers by state (offline when the heartbeat has lapsed)."),
    "hydra_worker_slots": ("gauge", "Job slots (max_concurrency) of online workers."),
    "hydra_worker_slots_busy": ("gauge", "Slots of online workers in use."),
    "hydra_pipeline_runs_active": ("gauge", "Pipeline runs queued or running."),
    "hydra_run_events_retrying": ("gauge", "Run events whose handling failed and that wait to be tried again."),
    "hydra_run_events_dead": ("gauge", "Run events parked after failing every retry."),
    "hydra_orchestrator_heartbeat_age_seconds": ("gauge", "Seconds since the leader orchestrator's last heartbeat."),
    "hydra_orchestrator_leader": ("gauge", "1 when an orchestrator holds the lease (or runs without one), else 0."),
    "hydra_orchestrator_standbys": ("gauge", "Orchestrators waiting as hot standbys."),
    "hydra_scrape_errors": ("gauge", "Gauge groups that could not be read in this scrape."),
}


# ---------------------------------------------------------------------------
# Series names
# ---------------------------------------------------------------------------


def _escape(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def series(name: str, labels: Optional[Dict[str, object]] = None) -> str:
    """``name{k="v",...}`` with labels sorted, as Prometheus' text format writes them."""
    if not labels:
        return name
    inner = ",".join(f'{k}="{_escape(v)}"' for k, v in sorted(labels.items()))
    return f"{name}{{{inner}}}"


def _format_le(bound: float) -> str:
    return "+Inf" if math.isinf(bound) else (str(int(bound)) if float(bound).is_integer() else str(bound))


# ---------------------------------------------------------------------------
# Recording (called from event handlers)
# ---------------------------------------------------------------------------


def _redis():
    from .redis_client import get_redis

    return get_redis()


def inc(name: str, labels: Optional[Dict[str, object]] = None, amount: float = 1, r=None) -> None:
    try:
        (r or _redis()).hincrbyfloat(METRICS_KEY, series(name, labels), amount)
    except Exception as exc:  # pragma: no cover - logged only
        log.debug("metric %s not recorded: %s", name, exc)


def observe(name: str, value: float, buckets: Iterable[float], labels: Optional[Dict[str, object]] = None, r=None) -> None:
    """Add one observation to a cumulative histogram."""
    try:
        value = max(0.0, float(value))
    except (TypeError, ValueError):
        return
    labels = dict(labels or {})
    try:
        pipe = (r or _redis()).pipeline(transaction=False)
        for bound in list(buckets) + [math.inf]:
            # Every bucket is written (0 when the value is above it) so the exposition always lists all of them.
            hit = 1 if value <= bound else 0
            pipe.hincrbyfloat(METRICS_KEY, series(f"{name}_bucket", {**labels, "le": _format_le(bound)}), hit)
        pipe.hincrbyfloat(METRICS_KEY, series(f"{name}_sum", labels), value)
        pipe.hincrbyfloat(METRICS_KEY, series(f"{name}_count", labels), 1)
        pipe.execute()
    except Exception as exc:  # pragma: no cover - logged only
        log.debug("metric %s not recorded: %s", name, exc)


def record_run_started(domain: str, queue_wait_seconds: Optional[float] = None, r=None) -> None:
    inc("hydra_runs_started_total", {"domain": domain}, r=r)
    if queue_wait_seconds is not None:
        observe("hydra_run_queue_wait_seconds", queue_wait_seconds, QUEUE_WAIT_BUCKETS, {"domain": domain}, r=r)


def record_run_finished(domain: str, status: str, duration_seconds: Optional[float], r=None) -> None:
    inc("hydra_runs_finished_total", {"domain": domain, "status": status or "unknown"}, r=r)
    if duration_seconds is not None:
        observe("hydra_run_duration_seconds", duration_seconds, DURATION_BUCKETS, {"domain": domain}, r=r)


def record_retry(domain: str, r=None) -> None:
    inc("hydra_run_retries_total", {"domain": domain}, r=r)


def record_sla_miss(domain: str, r=None) -> None:
    inc("hydra_sla_misses_total", {"domain": domain}, r=r)


# ---------------------------------------------------------------------------
# Scrape-time gauges
# ---------------------------------------------------------------------------


def known_domains(r, db) -> List[str]:
    domains = set()
    try:
        domains.update(d for d in (r.smembers("hydra:domains") or []) if d)
    except Exception:
        pass
    try:
        domains.update(d for d in db.domains.distinct("domain") if d)
    except Exception:
        pass
    return sorted(domains) or ["prod"]


def _worker_numbers(r, domain: str) -> Dict[str, object]:
    ttl = max(2, int(os.getenv("SCHEDULER_HEARTBEAT_TTL", "10")))
    states: Dict[str, int] = {}
    slots = busy = 0
    now = time.time()
    for key in r.scan_iter(f"workers:{domain}:*"):
        parts = key.split(":")
        if len(parts) != 3:
            continue
        worker_id = parts[2]
        data = r.hgetall(key) or {}
        heartbeat = r.zscore(f"worker_heartbeats:{domain}", worker_id)
        online = heartbeat is not None and now - float(heartbeat) <= ttl
        state = (data.get("state") or "online").strip().lower()
        if state == "disabled":
            state = "offline"
        if state not in ("online", "draining", "offline"):
            state = "online"
        if not online:
            state = "offline"
        states[state] = states.get(state, 0) + 1
        if state == "online":
            try:
                slots += int(data.get("max_concurrency") or 1)
                busy += int(data.get("current_running") or 0)
            except (TypeError, ValueError):
                pass
    return {"states": states, "slots": slots, "busy": busy}


def queue_numbers(r, db, domain: str) -> Dict[str, int]:
    """The numbers KEDA scales a worker pool on, for one domain."""
    from .utils import run_queue

    pending = int(r.zcard(run_queue.pending_key(domain)) or 0)
    delayed = int(r.zcard(run_queue.delayed_key(domain)) or 0)
    dispatched = int(db.job_runs.count_documents({"domain": domain, "status": run_queue.DISPATCHED}))
    running = int(db.job_runs.count_documents({"domain": domain, "status": "running"}))
    return {
        "pending": pending,
        "delayed": delayed,
        "dispatched": dispatched,
        "running": running,
        "demand": pending + dispatched + running,
    }


def _gauge_lines(r, db) -> Tuple[List[str], int]:
    lines: List[str] = []
    errors = 0
    for domain in known_domains(r, db):
        try:
            q = queue_numbers(r, db, domain)
            lines.append(f"{series('hydra_queue_pending', {'domain': domain})} {q['pending']}")
            lines.append(f"{series('hydra_queue_delayed', {'domain': domain})} {q['delayed']}")
            lines.append(f"{series('hydra_runs_active', {'domain': domain, 'status': 'dispatched'})} {q['dispatched']}")
            lines.append(f"{series('hydra_runs_active', {'domain': domain, 'status': 'running'})} {q['running']}")
            lines.append(f"{series('hydra_queue_demand', {'domain': domain})} {q['demand']}")
        except Exception as exc:
            errors += 1
            log.warning("metrics: queue numbers for %s unavailable: %s", domain, exc)
        try:
            w = _worker_numbers(r, domain)
            for state in ("online", "draining", "offline"):
                lines.append(f"{series('hydra_workers', {'domain': domain, 'state': state})} {w['states'].get(state, 0)}")
            lines.append(f"{series('hydra_worker_slots', {'domain': domain})} {w['slots']}")
            lines.append(f"{series('hydra_worker_slots_busy', {'domain': domain})} {w['busy']}")
        except Exception as exc:
            errors += 1
            log.warning("metrics: worker numbers for %s unavailable: %s", domain, exc)
        try:
            retrying = int(r.zcard(f"run_events:{domain}:retry") or 0)
            dead = int(r.llen(f"run_events:{domain}:dead") or 0)
            lines.append(f"{series('hydra_run_events_retrying', {'domain': domain})} {retrying}")
            lines.append(f"{series('hydra_run_events_dead', {'domain': domain})} {dead}")
        except Exception as exc:
            errors += 1
            log.warning("metrics: run event numbers for %s unavailable: %s", domain, exc)
        try:
            for status in ("queued", "running"):
                n = db.pipeline_runs.count_documents({"domain": domain, "status": status})
                lines.append(f"{series('hydra_pipeline_runs_active', {'domain': domain, 'status': status})} {n}")
        except Exception as exc:
            errors += 1
            log.warning("metrics: pipeline numbers for %s unavailable: %s", domain, exc)
    try:
        lines.extend(_orchestrator_lines(r))
    except Exception as exc:
        errors += 1
        log.warning("metrics: orchestrator numbers unavailable: %s", exc)
    return lines, errors


def _orchestrator_lines(r) -> List[str]:
    from .orchestrator import ORCHESTRATOR_HEARTBEAT_KEY, ORCHESTRATOR_LEASE_KEY, ORCHESTRATOR_STANDBY_PREFIX

    lines: List[str] = []
    raw = r.get(ORCHESTRATOR_HEARTBEAT_KEY)
    ts = None
    if raw:
        try:
            ts = float(json.loads(raw).get("ts"))
        except Exception:
            ts = None
    if ts is not None:
        lines.append(f"hydra_orchestrator_heartbeat_age_seconds {max(0.0, round(time.time() - ts, 3))}")
    lease_off = os.getenv("HYDRA_ORCHESTRATOR_LEASE", "true").strip().lower() in ("0", "false", "no", "off")
    leader = 1 if (r.get(ORCHESTRATOR_LEASE_KEY) or (lease_off and ts is not None)) else 0
    lines.append(f"hydra_orchestrator_leader {leader}")
    standbys = sum(1 for _ in r.scan_iter(f"{ORCHESTRATOR_STANDBY_PREFIX}*"))
    lines.append(f"hydra_orchestrator_standbys {standbys}")
    return lines


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _base_name(series_name: str) -> str:
    name = series_name.split("{", 1)[0]
    for suffix in ("_bucket", "_sum", "_count"):
        if name.endswith(suffix) and name[: -len(suffix)] in _HELP and _HELP[name[: -len(suffix)]][0] == "histogram":
            return name[: -len(suffix)]
    return name


_LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
_SUFFIX_ORDER = {"_bucket": 0, "_sum": 1, "_count": 2}


def _sort_key(series_name: str):
    """Order stored series so each histogram reads bucket by bucket in rising ``le``, then ``_sum``, ``_count``."""
    name, _, rest = series_name.partition("{")
    labels = dict(_LABEL_RE.findall(rest))
    le = labels.pop("le", None)
    suffix = next((sfx for sfx in _SUFFIX_ORDER if name.endswith(sfx) and _base_name(name) != name), "")
    try:
        bound = math.inf if le == "+Inf" else float(le) if le is not None else 0.0
    except ValueError:
        bound = 0.0
    return (_base_name(name), sorted(labels.items()), _SUFFIX_ORDER.get(suffix, 0), bound, name)


def _format_value(raw) -> str:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return "0"
    return str(int(value)) if value.is_integer() else repr(value)


def render(r, db) -> str:
    """The whole exposition, Prometheus text format 0.0.4."""
    groups: Dict[str, List[str]] = {}
    try:
        stored = r.hgetall(METRICS_KEY) or {}
    except Exception as exc:
        log.warning("metrics: stored counters unavailable: %s", exc)
        stored = {}
    for key, raw in sorted(stored.items(), key=lambda item: _sort_key(item[0])):
        groups.setdefault(_base_name(key), []).append(f"{key} {_format_value(raw)}")
    gauges, errors = _gauge_lines(r, db)
    for line in gauges:
        groups.setdefault(_base_name(line.split(" ", 1)[0]), []).append(line)
    groups.setdefault("hydra_scrape_errors", []).append(f"hydra_scrape_errors {errors}")

    out: List[str] = []
    for name in sorted(groups):
        kind, text = _HELP.get(name, ("untyped", ""))
        if text:
            out.append(f"# HELP {name} {text}")
        out.append(f"# TYPE {name} {kind}")
        out.extend(groups[name])
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


def metrics_public() -> bool:
    return os.getenv("HYDRA_METRICS_PUBLIC", "").strip().lower() in ("1", "true", "yes", "on")


def metrics_token() -> str:
    return os.getenv("HYDRA_METRICS_TOKEN", "").strip()
