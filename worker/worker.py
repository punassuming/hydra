import json
import os
import signal
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from redis.exceptions import RedisError

# Capture process start time before any significant work occurs so that
from hydra_common.execution_mode import TRUSTED, sandbox_only_worker

# worker_startup_duration_ms can be accurately recorded at registration.
_PROCESS_START_TS: float = time.time()

# Identifies the Redis registration/heartbeat/dispatch protocol both worker
# flavors (Python and Go) speak, so a human can see version skew at a glance
# on the workers list — not a dispatch-time gate. Defined in worker/protocol.py.
from .config import (
    get_allowed_users,
    get_domain,
    get_domain_token,
    get_initial_state,
    get_max_concurrency,
    get_tags,
    get_worker_id,
)
from .executor import execute_job
from .protocol import WORKER_PROTOCOL_VERSION  # noqa: E402
from .redis_client import get_redis
from .utils.artifacts import parse_artifact_marker
from .utils.completion import completion_matchers, evaluate_completion, evaluate_file_criteria
from .utils.concurrency import add_active_job, incr_running, remove_active_job
from .utils.heartbeat import start_heartbeat
from .utils.params import inject_params


def append_worker_op(r, domain: str, worker_id: str, op_type: str, message: str, details: dict | None = None):
    event = {
        "ts": time.time(),
        "type": op_type,
        "message": message,
        "details": details or {},
    }
    key = f"worker_ops:{domain}:{worker_id}"
    r.rpush(key, json.dumps(event))
    r.ltrim(key, -1000, -1)
    r.expire(key, 7 * 24 * 3600)


def register_worker(worker_id: str, max_concurrency: int):
    r = get_redis()
    import getpass
    import platform
    import socket

    from .runtime import _detect_capabilities, _detect_shells

    hostname = socket.gethostname()
    try:
        ip_addr = socket.gethostbyname(hostname)
    except Exception:
        ip_addr = ""
    subnet = ".".join(ip_addr.split(".")[:3]) if ip_addr else ""
    import pathlib

    _in_docker = pathlib.Path("/.dockerenv").exists()
    _default_deployment_type = "docker" if _in_docker else "standalone"
    deployment_type = os.getenv("DEPLOYMENT_TYPE", _default_deployment_type)
    domain_token = get_domain_token()
    domain = get_domain()
    worker_key = f"workers:{domain}:{worker_id}"
    is_restart = bool(r.exists(worker_key))

    shells = _detect_shells()
    capabilities = _detect_capabilities()
    startup_duration_ms = round((time.time() - _PROCESS_START_TS) * 1000, 2)

    meta = {
        "os": platform.system().lower(),
        "domain": domain,
        "tags": ",".join(get_tags()),
        "allowed_users": ",".join(get_allowed_users()),
        "max_concurrency": max_concurrency,
        "current_running": 0,
        "status": "online",
        "state": get_initial_state(),
        "cpu_count": os.cpu_count() or 1,
        "python_version": platform.python_version(),
        "cwd": os.getcwd(),
        "hostname": hostname,
        "ip": ip_addr,
        "subnet": subnet,
        "deployment_type": deployment_type,
        "run_user": getpass.getuser(),
        "shells": ",".join(shells),
        "capabilities": ",".join(capabilities),
        "domain_token_hash": __import__("hashlib").sha256(domain_token.encode()).hexdigest(),
        "startup_duration_ms": startup_duration_ms,
        "worker_protocol_version": WORKER_PROTOCOL_VERSION,
    }
    r.hset(worker_key, mapping=meta)
    append_worker_op(
        r=r,
        domain=domain,
        worker_id=worker_id,
        op_type="restart" if is_restart else "start",
        message="Worker process registered" if not is_restart else "Worker process restarted and re-registered",
        details={
            "max_concurrency": max_concurrency,
            "state": meta.get("state"),
            "hostname": hostname,
            "run_user": meta.get("run_user"),
            "pid": os.getpid(),
            "startup_duration_ms": startup_duration_ms,
        },
    )


DEFAULT_SHUTDOWN_GRACE_SECONDS = 25.0
# How long to wait for killed jobs to publish their run_end after the grace
# period, before exiting anyway (mirrors the Go worker's forcedCancelWait).
FORCED_CANCEL_WAIT_SECONDS = 5.0
SHUTDOWN_COMPLETION_REASON = "worker shutdown: grace period expired"


def get_shutdown_grace_seconds() -> float:
    """How long in-flight jobs may keep running after SIGTERM before they are killed.

    Keep it below the container/pod stop timeout (Kubernetes
    terminationGracePeriodSeconds, ``docker stop -t``).
    """
    raw = (os.getenv("WORKER_SHUTDOWN_GRACE_SECONDS") or "").strip()
    if raw:
        try:
            value = float(raw)
            if value >= 0:
                return value
        except ValueError:
            pass
    return DEFAULT_SHUTDOWN_GRACE_SECONDS


DEFAULT_MAX_LOG_BYTES = 4 * 1024 * 1024


def get_max_log_bytes() -> int:
    """Most bytes of each output stream a run_end carries (HYDRA_MAX_LOG_BYTES, default 4 MiB)."""
    try:
        value = int(os.getenv("HYDRA_MAX_LOG_BYTES", "") or DEFAULT_MAX_LOG_BYTES)
    except ValueError:
        return DEFAULT_MAX_LOG_BYTES
    return value if value > 0 else DEFAULT_MAX_LOG_BYTES


def clip_output(text: str, limit: int) -> tuple[str, bool]:
    """Keep the first and last ``limit // 2`` bytes of ``text``, marking what was left out."""
    data = (text or "").encode("utf-8", errors="replace")
    if len(data) <= limit:
        return text or "", False
    half = max(1, limit // 2)
    omitted = len(data) - 2 * half
    head = data[:half].decode("utf-8", errors="ignore")
    tail = data[-half:].decode("utf-8", errors="ignore")
    return f"{head}\n[hydra] ... {omitted} bytes omitted by the worker (HYDRA_MAX_LOG_BYTES) ...\n{tail}", True


def install_shutdown_handlers(shutdown_event: threading.Event) -> None:
    """Set ``shutdown_event`` on SIGTERM/SIGINT so the poll loop can drain.

    Signal handlers can only be installed from the main thread; elsewhere
    (tests driving worker_main in a thread) this is a no-op.
    """

    def _handle(signum, _frame):
        print(f"[worker] received signal {signum}; draining in-flight jobs")
        shutdown_event.set()

    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass


def drain_in_flight(
    get_active_jobs,
    kill_events: dict,
    kill_lock: threading.Lock,
    grace_seconds: float,
    forced_wait_seconds: float = FORCED_CANCEL_WAIT_SECONDS,
    poll_interval: float = 0.25,
) -> bool:
    """Wait for in-flight jobs to finish; kill the rest once the grace period ends.

    Each killed job still publishes its own run_end (with
    SHUTDOWN_COMPLETION_REASON), so the scheduler applies the job's retry
    policy to it. Returns True when every job finished on its own.
    """
    deadline = time.monotonic() + max(0.0, grace_seconds)
    if get_active_jobs():
        print(f"[worker] shutting down; waiting up to {grace_seconds:.0f}s for {len(get_active_jobs())} in-flight job(s)")
    while get_active_jobs() and time.monotonic() < deadline:
        time.sleep(poll_interval)
    if not get_active_jobs():
        return True
    print("[worker] grace period expired; killing in-flight jobs")
    with kill_lock:
        events = list(kill_events.values())
    for evt in events:
        evt.set()
    forced_deadline = time.monotonic() + max(0.0, forced_wait_seconds)
    while get_active_jobs() and time.monotonic() < forced_deadline:
        time.sleep(poll_interval)
    if get_active_jobs():
        print("[worker] jobs still running after forced kill; exiting anyway")
    return False


def _should_retry(success: bool, kill_event: threading.Event) -> bool:
    """Whether the retry loop should run another attempt.

    A killed run must not be retried: kill_event stays set for the rest of the
    run, so every further attempt would just spawn a process that the kill
    watcher terminates immediately.
    """
    return not success and not kill_event.is_set()


def worker_main(shutdown_event: threading.Event | None = None):
    """Run the worker until SIGTERM/SIGINT (or ``shutdown_event``), then drain.

    On shutdown the worker stops taking work and marks itself ``draining`` so
    the scheduler dispatches nothing more to it; running jobs get
    WORKER_SHUTDOWN_GRACE_SECONDS to finish, after which they are killed and
    each publishes a failed run_end, so the job's own retry policy decides
    whether it runs again. Envelopes still queued for this worker are returned
    to the pending queue by the scheduler's failover once the heartbeat stops.
    """
    if shutdown_event is None:
        shutdown_event = threading.Event()
        install_shutdown_handlers(shutdown_event)
    r = get_redis()
    worker_id = get_worker_id()
    max_concurrency = get_max_concurrency()
    domain = get_domain()
    register_worker(worker_id, max_concurrency)

    # Runs this worker is executing, by run id (two runs of one job are tracked apart).
    active_jobs = set()
    active_jobs_lock = threading.Lock()
    # Maps run_id -> threading.Event; set to kill the running subprocess
    active_kill_events: dict = {}
    active_kill_lock = threading.Lock()

    def get_active_jobs():
        with active_jobs_lock:
            return list(active_jobs)

    start_heartbeat(
        worker_id,
        get_active_jobs,
        refresh_registration=lambda: register_worker(worker_id, max_concurrency),
    )

    executor = ThreadPoolExecutor(max_workers=max_concurrency)

    def publish_run_event(event: dict):
        # No expiry: an event waits for the scheduler however long it is down.
        r.rpush(f"run_events:{domain}", json.dumps(event))

    def _kill_listener():
        """Subscribe to job_kill:{domain} and set the kill event for matching run_ids.

        Restarts automatically on any Redis/connection error with exponential
        backoff (2 s → 4 s → … → 60 s) so that transient disconnects recover
        quickly while persistent auth/config failures don't spam the logs.
        """
        _BACKOFF_INITIAL = 2.0
        _BACKOFF_MAX = 60.0
        backoff = _BACKOFF_INITIAL
        while True:
            pubsub = None
            try:
                sub_r = get_redis()
                pubsub = sub_r.pubsub()
                pubsub.subscribe(f"job_kill:{domain}")
                # Successful connection — reset backoff.
                backoff = _BACKOFF_INITIAL
                for msg in pubsub.listen():
                    if msg.get("type") != "message":
                        continue
                    raw = msg.get("data") or b""
                    run_id = (raw.decode("utf-8") if isinstance(raw, bytes) else raw).strip()
                    if not run_id:
                        continue
                    with active_kill_lock:
                        evt = active_kill_events.get(run_id)
                    if evt is not None:
                        evt.set()
            except Exception as exc:
                print(f"Worker {worker_id} kill listener error: {exc}; retrying in {backoff:.0f}s")
                time.sleep(backoff)
                backoff = min(backoff * 2, _BACKOFF_MAX)
            finally:
                if pubsub is not None:
                    try:
                        pubsub.close()
                    except Exception:
                        pass

    threading.Thread(target=_kill_listener, daemon=True).start()

    def run_job(envelope: dict, bypass_override: bool = False):
        job = envelope.get("job") or {}
        job_id = envelope.get("job_id") or job.get("_id") or job.get("id")
        if not job_id:
            return
        run_id = None
        _incremented = False
        _active_job_added = False
        _active_jobs_added = False
        try:
            bypass_concurrency = bool(job.get("bypass_concurrency", False) or bypass_override)
            # The scheduler records every run before dispatching it and sends its id; an envelope from an older
            # scheduler has none, so make one up.
            run_id = str(envelope.get("run_id") or "") or uuid.uuid4().hex
            dispatch_generation = envelope.get("dispatch_generation")
            retries_remaining = int(job.get("retries", 0))
            retry_attempt = int(envelope.get("retry_attempt", 0))
            started_ts = time.time()
            enqueued_ts = envelope.get("enqueued_ts")
            try:
                queue_latency_ms = max(0.0, (started_ts - float(enqueued_ts)) * 1000.0) if enqueued_ts is not None else None
            except Exception:
                queue_latency_ms = None
            with active_jobs_lock:
                active_jobs.add(run_id)
            _active_jobs_added = True
            slot_position = incr_running(worker_id, +1) - 1
            _incremented = True
            # Everything about a running run is keyed by its run id, so two runs of one job don't share it. The
            # hash comes first, so failover finds it for every member of worker_running_set.
            r.hset(
                f"job_running:{domain}:{run_id}",
                mapping={
                    "worker_id": worker_id,
                    "heartbeat": started_ts,
                    # Immutable: the heartbeat tick overwrites "heartbeat" every
                    # ~2s, so the scheduler's timeout backstop needs this.
                    "started_ts": started_ts,
                    "user": job.get("user", ""),
                    "domain": domain,
                    "run_id": run_id,
                    "job_id": job_id,
                    # Lets the scheduler's failover apply the job's retry
                    # policy (with the right attempt count) if this worker dies.
                    "retry_attempt": retry_attempt,
                    "dispatch_generation": dispatch_generation or "",
                },
            )
            add_active_job(worker_id, run_id)
            _active_job_added = True
            publish_run_event(
                {
                    "type": "run_start",
                    "dispatch_generation": dispatch_generation,
                    "run_id": run_id,
                    "job_id": job_id,
                    "user": job.get("user", ""),
                    "domain": domain,
                    "worker_id": worker_id,
                    "start_ts": started_ts,
                    "scheduled_ts": envelope.get("dispatch_ts") or started_ts,
                    "slot": slot_position,
                    "attempt": 1,
                    "retries_remaining": retries_remaining,
                    "schedule_tick": (job.get("schedule") or {}).get("next_run_at"),
                    "schedule_mode": (job.get("schedule") or {}).get("mode", "immediate"),
                    "executor_type": (job.get("executor") or {}).get("type", "shell"),
                    "queue_latency_ms": queue_latency_ms,
                    "bypass_concurrency": bypass_concurrency,
                }
            )
            append_worker_op(
                r=r,
                domain=domain,
                worker_id=worker_id,
                op_type="run_exec",
                message=f"Executing job {job_id}",
                details={"run_id": run_id, "job_id": job_id, "slot": slot_position},
            )

            def stream_log(kind: str, chunk: str):
                if not chunk:
                    return
                payload = {
                    "run_id": run_id,
                    "job_id": job_id,
                    "worker_id": worker_id,
                    "domain": domain,
                    "ts": time.time(),
                    "text": chunk,
                    "stream": kind,
                }
                data = json.dumps(payload)
                channel = f"log_stream:{domain}:{run_id}"
                history_key = f"log_stream:{domain}:{run_id}:history"
                r.rpush(history_key, data)
                r.ltrim(history_key, -400, -1)
                r.publish(channel, data)
                r.expire(history_key, 3600)
                r.expire(channel, 3600)

            # Output-based completion checks watch the stream (the kept output is only its head and tail).
            matchers = completion_matchers(job)
            isolated = job.get("execution_mode", TRUSTED) != TRUSTED or sandbox_only_worker()

            def handle_stdout(text: str):
                if isolated:
                    stream_log("stdout", text)
                    return
                matchers["stdout"].feed(text)
                marker = parse_artifact_marker(text)
                if marker is not None:
                    if not marker.valid:
                        stream_log("stdout", text)
                    elif marker.name:
                        publish_run_event(
                            {
                                "type": "artifact_emitted",
                                "dispatch_generation": dispatch_generation,
                                "worker_id": worker_id,
                                "run_id": run_id,
                                "job_id": job_id,
                                "domain": domain,
                                "artifact_name": marker.name,
                                "metadata": marker.metadata,
                            }
                        )
                    return
                stream_log("stdout", text)

            # Inject runtime params as environment variables
            if not isolated:
                job = inject_params(job, envelope.get("params"))

            # Register kill event for this run
            kill_event = threading.Event()
            with active_kill_lock:
                active_kill_events[run_id] = kill_event

            # Execute with retries
            attempts = int(job.get("retries", 0)) + 1
            rc = 1
            stdout = ""
            stderr = ""
            attempts_used = 0
            last_reason = ""
            success = False
            timings: dict = {}
            first_attempt = True
            timed_out_holder: dict = {}
            for _ in range(max(1, attempts)):
                run_start_time = time.time()
                attempt_timings: dict = {}
                timed_out_holder = {}
                matchers = completion_matchers(job)  # one set per attempt

                def handle_stderr(text: str):
                    matchers["stderr"].feed(text)
                    stream_log("stderr", text)

                rc, stdout, stderr = execute_job(
                    job,
                    log_callback_out=handle_stdout,
                    log_callback_err=handle_stderr,
                    kill_event=kill_event,
                    timings=attempt_timings,
                    timed_out_holder=timed_out_holder,
                )
                # Capture timings from the first attempt only
                if first_attempt:
                    timings = attempt_timings
                    first_attempt = False
                attempts_used += 1
                if isolated:
                    success, last_reason = rc == 0, f"isolated execution exited with code {rc}" if rc else ""
                else:
                    success, last_reason = evaluate_completion(job, rc, stdout, stderr, matchers)
                if success and not isolated:
                    file_ok, file_reason = evaluate_file_criteria(job, run_start_time)
                    if not file_ok:
                        success = False
                        last_reason = file_reason
                        stream_log("stderr", f"[hydra] file validation failed: {file_reason}")
                if not _should_retry(success, kill_event):
                    break

            if not success and kill_event.is_set() and shutdown_event.is_set():
                last_reason = SHUTDOWN_COMPLETION_REASON
            end_ts = time.time()
            # rc == 124 alone isn't reliable: a normally-exiting command can
            # legitimately return 124 for its own reasons, which would
            # otherwise be misreported as a timeout (and become eligible for
            # scheduler-level retry, potentially rerunning non-idempotent
            # work). timed_out_holder is set explicitly by the subprocess
            # layer only when a wait actually timed out.
            status = "success" if success else ("timed_out" if timed_out_holder.get("timed_out") else "failed")
            max_log_bytes = get_max_log_bytes()
            stdout_sent, stdout_clipped = clip_output(stdout, max_log_bytes)
            stderr_sent, stderr_clipped = clip_output(stderr, max_log_bytes)
            publish_run_event(
                {
                    "type": "run_end",
                    "dispatch_generation": dispatch_generation,
                    "run_id": run_id,
                    "job_id": job_id,
                    "user": job.get("user", ""),
                    "domain": domain,
                    "worker_id": worker_id,
                    "status": status,
                    "returncode": rc,
                    "stdout": stdout_sent,
                    "stderr": stderr_sent,
                    "output_truncated": stdout_clipped or stderr_clipped,
                    "attempt": attempts_used,
                    "completion_reason": last_reason or "criteria not met",
                    "end_ts": end_ts,
                    "slot": slot_position,
                    "retries_remaining": retries_remaining,
                    "retry_attempt": retry_attempt,
                    "schedule_tick": (job.get("schedule") or {}).get("next_run_at"),
                    "schedule_mode": (job.get("schedule") or {}).get("mode", "immediate"),
                    "executor_type": (job.get("executor") or {}).get("type", "shell"),
                    "queue_latency_ms": queue_latency_ms,
                    "bypass_concurrency": bypass_concurrency,
                    "start_ts": started_ts,
                    "scheduled_ts": envelope.get("dispatch_ts") or started_ts,
                    "total_run_ms": round((end_ts - started_ts) * 1000, 2),
                    "source_fetch_ms": timings.get("source_fetch_ms"),
                    "env_prep_ms": timings.get("env_prep_ms"),
                }
            )
            append_worker_op(
                r=r,
                domain=domain,
                worker_id=worker_id,
                op_type="run_result",
                message=f"Job {job_id} completed with status {status}",
                details={
                    "run_id": run_id,
                    "job_id": job_id,
                    "status": status,
                    "returncode": rc,
                    "attempt": attempts_used,
                    "completion_reason": last_reason or "criteria not met",
                },
            )
        finally:
            if run_id is not None:
                with active_kill_lock:
                    active_kill_events.pop(run_id, None)
            if _active_job_added:
                remove_active_job(worker_id, run_id)
            if run_id is not None:
                r.delete(f"job_running:{domain}:{run_id}")
            if _incremented:
                incr_running(worker_id, -1)
            if _active_jobs_added:
                with active_jobs_lock:
                    active_jobs.discard(run_id)

    print(f"Worker {worker_id} starting with max_concurrency={max_concurrency}")
    while not shutdown_event.is_set():
        try:
            item = r.blpop([f"job_queue:{domain}:{worker_id}"], timeout=2)
        except RedisError as exc:
            # Keep worker alive across transient Redis disconnects/restarts.
            print(f"Worker {worker_id} Redis error while polling queue: {exc}")
            time.sleep(1)
            continue
        if not item:
            continue
        _, raw_payload = item
        try:
            envelope = json.loads(raw_payload)
        except (json.JSONDecodeError, TypeError):
            # A BLPOP is destructive, so retain malformed payloads for operator
            # inspection instead of silently losing them.
            dead_letter_key = f"job_queue:{domain}:dead_letter"
            r.rpush(dead_letter_key, raw_payload)
            r.expire(dead_letter_key, 7 * 24 * 3600)
            print(f"Malformed queue payload moved to {dead_letter_key}")
            continue
        bypass_concurrency = bool(((envelope.get("job") or {}).get("bypass_concurrency", False)))
        if bypass_concurrency:
            threading.Thread(target=run_job, args=(envelope, True), daemon=True).start()
        else:
            executor.submit(run_job, envelope, False)

    _shutdown(r, domain, worker_id, get_active_jobs, active_kill_events, active_kill_lock)
    executor.shutdown(wait=False, cancel_futures=True)


def _shutdown(r, domain: str, worker_id: str, get_active_jobs, kill_events: dict, kill_lock: threading.Lock) -> None:
    """Stop receiving dispatches and drain running jobs (see worker_main)."""
    try:
        r.hset(f"workers:{domain}:{worker_id}", mapping={"state": "draining"})
        append_worker_op(
            r=r,
            domain=domain,
            worker_id=worker_id,
            op_type="state",
            message="Worker shutting down; draining in-flight jobs",
            details={"active_jobs": len(get_active_jobs()), "grace_seconds": get_shutdown_grace_seconds()},
        )
    except RedisError as exc:
        print(f"Worker {worker_id} could not mark itself draining: {exc}")
    drain_in_flight(get_active_jobs, kill_events, kill_lock, get_shutdown_grace_seconds())


if __name__ == "__main__":
    worker_main()
