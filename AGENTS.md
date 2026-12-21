# Hydra Jobs

## Project Overview

Hydra Jobs is a distributed job runner designed for flexibility and scalability. It features a FastAPI-based scheduler, cross-platform workers (Python and Go), and a React-based user interface.

**Key Components:**

*   **Scheduler Service:** A Python FastAPI application that exposes a REST API for job management. It handles job submission, validation, scheduling (cron/interval), and dispatching to workers via Redis. It also supports Server-Sent Events (SSE) for real-time updates.
    *   **AI Integration:** Uses Google Gemini or OpenAI for generating job definitions from natural language, analyzing job failures, diffing a failed run against the job's last success, and estimating expected run duration. A separate, LLM-free "Investigate" set of canned checks (`scheduler/api/investigations.py`) covers common ops questions without needing a provider key.
*   **Worker Service:** Two interchangeable implementations that speak the same Redis protocol/env-var contract, so pools of each can run side by side against one scheduler:
    *   **Python worker** (`worker/`) — full feature set: shell/python/batch/powershell/sql/http/external/sensor executors, Git source provisioning, Linux impersonation, Kerberos pre-auth, and a Windows bootstrap/watchdog (Task Scheduler or a Windows Service via NSSM).
    *   **Go worker** (`go-worker/`) — full executor-type parity with the Python worker (shell/python/batch/powershell/sql/http/external/sensor, Git source provisioning, Linux impersonation, Kerberos pre-auth via `sudo`/`kinit`); the SQL and SQL-sensor paths bridge through a Python interpreter on the host (no native Go DB drivers). No Windows bootstrap/watchdog equivalent (Python-only).
*   **UI:** A React application built with Vite, TypeScript, and Ant Design. It provides a visual interface for monitoring jobs, workers, and run history, with integrated AI tools and canned investigations.
*   **Data Store:**
    *   **Redis:** Used for job queues, worker coordination, heartbeats, and pub/sub.
    *   **MongoDB:** Stores persistent data including job definitions, run history, and domain metadata.

## Architecture

*   **Language:** Python 3.13 (CI target; minimum 3.11 supported), Go (worker, CI target per `go-worker/go.mod`), TypeScript (Frontend)
*   **Frameworks:** FastAPI (Scheduler), React + Vite (UI)
*   **Database:** MongoDB (v6.0 recommended, v5.0 for broader CPU support), Redis (v7-alpine)
*   **AI Provider:** Google Gemini (requires `GEMINI_API_KEY`) or OpenAI (requires `OPENAI_API_KEY`)
*   **Infrastructure:** Docker & Docker Compose (single or multi worker-pool), Kubernetes via the Helm chart in `deploy/helm/hydra/`, Windows Task Scheduler/Service for bare-metal workers

## Workflow & Architecture (Internal Details)

- Scheduler (`scheduler/`) runs ten background loops. When several orchestrators run, a Redis lease (`hydra:orchestrator:lease`, `OrchestratorLease` in `scheduler/orchestrator.py`) elects one leader that runs all of them except `mongo_health_check`; the others stand by. Every trigger (schedule tick, manual run, dependency, artifact, retry, backfill) first writes a `job_runs` doc with status `pending` (see `scheduler/utils/run_queue.py`); Redis only holds run ids. `scheduling_loop` pops run ids from the `job_queue:<domain>:pending` sorted set, claims the run doc (`pending` → `dispatched`) and pushes an envelope carrying `run_id` to `job_queue:<domain>:<worker_id>`, `failover_loop` recovers jobs from offline workers (unstarted ones are requeued, started runs end `failed` and follow `max_retries`) and prunes stale offline worker records after a retention window, `schedule_trigger_loop` advances cron/interval jobs, `run_event_loop` consumes `run_events:<domain>` from Redis and persists run docs in Mongo, `timeout_enforcement_loop` publishes a kill for runs past their job `timeout` (a backstop for executors that don't enforce it themselves; elapsed time comes from the immutable `started_ts` both workers write into `job_running:<domain>:<job_id>` at run start, since the `heartbeat` field in that hash is overwritten every ~2s), `sla_monitoring_loop` checks SLA deadlines, `run_reconcile_loop` promotes delayed runs (retries with backoff, `run_delayed:<domain>`) when they fall due and re-queues runs whose Redis entry was lost (pending past `HYDRA_RECONCILE_PENDING_SECONDS`, default 60; dispatched but not held by their worker past `HYDRA_RECONCILE_DISPATCHED_SECONDS`, default 600), `redis_acl_reconciliation_loop` (every `SCHEDULER_ACL_RECONCILE_INTERVAL`s, default 30) re-applies each domain's persisted worker Redis ACL user so a Redis-only restart (Redis crashes/restarts without the scheduler also restarting) self-heals instead of leaving worker auth broken until an operator intervenes, `mongo_health_check_loop` (every `SCHEDULER_MONGO_HEALTH_CHECK_INTERVAL`s, default 30) pings MongoDB and resets the client singleton on persistent failure so a topology change (e.g. a replica-set failover) doesn't leave the process stuck on a stale connection pool, and `run_retention_loop` purges `job_runs` older than `HYDRA_RUN_RETENTION_DAYS` (unset/`0` disables purging — the default, so upgrading an existing deployment never starts losing history without an explicit opt-in). There is **no** scheduler-side sensor evaluation loop — sensor jobs are dispatched to workers like any other job type.
- **Control-plane separation**: The scheduler supports two runtime modes via `HYDRA_MODE`:
  - `combined` (default): API + all orchestration loops run in one process (backward compatible, easiest for local dev).
  - `api`: API only; no background loops. Run `python -m scheduler.orchestrator_entrypoint` as a separate process for the control-plane.
  - The `OrchestratorManager` in `scheduler/orchestrator.py` owns loop registration, thread startup, stop signaling, and writes a heartbeat to `hydra:orchestrator:heartbeat` in Redis (TTL 30s, refreshed every 10s). Use `GET /health/orchestration` to check orchestrator liveness independently of API health.
- Terminal failures can trigger `on_failure_webhooks` and SMTP email alerts (`on_failure_email_to` + `on_failure_email_credential_ref`).
- Scheduler admin API can provision domain-scoped Redis ACL worker access (`/admin/domains/{domain}/redis_acl/rotate`) and returns credentials for that domain; workers use `DOMAIN` as Redis username and `REDIS_PASSWORD` as secret.
- Worker Redis ACL username is the domain name itself (legacy hashed usernames are cleaned up on rotation/delete).
- Redis ACL credentials are persisted in Mongo domain metadata when created/rotated, and scheduler startup re-applies stored ACL users/passwords to Redis so worker auth survives Redis restarts/recreates without forced credential rotation.
- Scheduler worker APIs include:
  - `GET /workers/` with runtime + 30m metrics summary (memory/process/load), running jobs/users, plus clear `connectivity_status` and `dispatch_status`. Each worker also reports `worker_protocol_version` and a `protocol_mismatch` flag (true when it differs from the scheduler's `EXPECTED_WORKER_PROTOCOL_VERSION`, or the worker reports none); the scheduler logs one warning per worker+version and never rejects a mismatched worker, so rolling upgrades of mixed pools keep working. Bump the constant together with `worker/worker.py` and `go-worker/internal/worker/worker.go`.
  - `GET /workers/{worker_id}/metrics` for time-series points.
  - `GET /workers/{worker_id}/timeline` for per-worker execution spans (for Gantt/timeline UI).
  - `GET /workers/{worker_id}/operations` for operational timeline events (start/restart/dispatch/run lifecycle/state changes/failover).
  - `POST /workers/{worker_id}/state` with JSON body `{ "state": "online|draining|offline" }` (`disabled` accepted as legacy alias).
  - `GET /overview/queue` for domain-scoped `pending` queue rows and `upcoming` scheduled jobs (supports `pending_limit`/`upcoming_limit`). Each pending item includes `no_worker_count`; response includes `pending_total` per domain.
  - `GET /overview/pressure` for per-domain backpressure summary: pending depth, stalled/starvation counts, per-worker dispatch queue depths, online worker count, total running vs capacity.
  - `POST /workers/{worker_id}/detach` to remove an offline worker record from Redis registry (optionally `?force=true`), requeuing worker-queue envelopes back to domain pending queue.
- Scheduler domain self-service APIs (domain token or admin token scoped by `domain`):
  - `GET /domain/settings`, `PUT /domain/settings`
  - `POST /domain/token/rotate`
  - `POST /domain/redis_acl/rotate`
- Domain credential APIs for non-admin users:
  - `GET /credentials/`, `POST /credentials/`, `PUT /credentials/{name}`, `DELETE /credentials/{name}`
- Job definition versioning/audit trail: every `PUT /jobs/{id}` records a before/after snapshot (secrets masked the same way as live job responses) to a separate `job_versions` Mongo collection, monotonically versioned per job. `GET /jobs/{id}/versions` lists metadata only (version, `changed_at`, `changed_by_domain`/`changed_by_is_admin`) newest first; `GET /jobs/{id}/versions/{version}` returns one full snapshot. Both are domain-scoped by querying `job_versions.domain` directly (not by re-checking `job_definitions`), so history remains readable after the job itself is deleted. A diff view should compare at the top-level key only — `update_job`'s merge is shallow, so a partial `schedule.cron` update replaces the entire `schedule` sub-object.
- Worker (`worker/`) registers itself in Redis with tags/allowed users/domain token hash, heartbeats every 2s, BLPOPs its queue, tracks `current_running`/`worker_running_set`, streams logs to Redis (per-domain channels), emits run events to `run_events:<domain>`, and records worker operations to `worker_ops:<domain>:<worker_id>`.
- Worker no longer mutates global domain registry keys; worker Redis writes are domain-scoped to heartbeat/status/queue/log keys.
- Worker heartbeat stores rolling metrics in Redis (`worker_metrics:<domain>:<worker_id>:history`) including `memory_rss_mb`, `process_count`, and Linux load averages.
- **Run params** — full reference in `docs/reference/job-parameters.md` (`POST /jobs/{id}/run`, `hydra-ctl run --param KEY=VALUE`, the UI's "Run with Parameters" modal, plus scheduler-injected `HYDRA_EXECUTION_DATE`/`HYDRA_IS_BACKFILL`/`HYDRA_UPSTREAM_ARTIFACT_METADATA`) become environment variables under their **raw key** on both workers: `FOO=bar` -> `$FOO`, overriding a same-named `executor.env` entry (precedence: worker os.environ < `executor.env` < params < worker-set `KRB5CCNAME`). There is no `HYDRA_PARAM_` prefix. The rule lives in `worker/utils/params.py` and `go-worker` `executor.buildEnv`, pinned for both by `tests/fixtures/param_env_contract.json`. Keys must match `^[A-Za-z_][A-Za-z0-9_]*$` (max 128 chars) and values are strings: enforced by the API (422), the CLI (which never JSON-coerces values) and the UI modal; this is format-only, so a caller can still set names like `PATH` for a run.
- A job with `depends_on` is not enqueued at creation even when its `schedule.mode` is `immediate` (the UI's "dependency" mode submits that way); it runs when an upstream succeeds (`run_events._trigger_dependents`) or when started manually via `POST /jobs/{id}/run`.
- Jobs support `bypass_concurrency`; scheduler can dispatch these even when workers are at quota, and workers execute them outside normal `ThreadPoolExecutor` limits. The scheduler logs a warning when dispatching a bypass job to an overloaded worker. A soft cap (`SCHEDULER_BYPASS_MAX_EXTRA`) can limit how many bypass jobs each worker carries above its normal concurrency limit.
- **No-worker starvation tracking**: `job_enqueue_meta:<domain>:<job_id>` records `no_worker_count` (incremented each time a job is requeued due to no eligible worker). A starvation warning is logged when `no_worker_count` reaches `SCHEDULER_STARVATION_WARN_THRESHOLD` (default 5). The count is visible in `/overview/queue` and `/overview/pressure`.
- **Failover drains per-worker queue**: `failover_loop` / `requeue_jobs_for_worker` now recovers both running jobs (from `worker_running_set`) AND dispatched-but-not-started envelopes from `job_queue:<domain>:<worker_id>`, preventing silent job loss when a worker dies between dispatch and BLPOP. Envelopes put back on the pending queue (failover drain, `POST /workers/{id}/detach`) keep their run `params` via `scheduler/utils/requeue.py::requeue_meta`; a *running* job requeued after its worker died is re-run with its defaults because its params are not recorded anywhere durable. Requeued running jobs keep their configured `priority` (looked up from the job definition; default 5 if unavailable) rather than being reset to the default.
- **Go worker resilience**: `runJob` recovers from a panic anywhere in job execution (source fetch, executor dispatch, completion evaluation) instead of crashing the whole process — it logs the panic, marks that run `failed`, and lets other concurrently-running jobs on the same worker continue unaffected, matching the Python worker's per-job exception isolation. `pollLoop`'s BLPOP error path now backs off exponentially (2s → 60s, matching `worker/worker.py`'s kill-listener reconnect backoff) instead of a fixed 1s retry, resetting to the floor on the next successful poll; the backoff wait is interruptible via `ctx.Done()` so shutdown doesn't have to ride out up to 60s of sleep. Heartbeat and kill-listener run under `supervise()` (restarted after a panic or unexpected exit); output-callback panics and over-long output lines are contained in `scanLines` so they can't kill the process or stall a child. **Graceful shutdown**: on SIGTERM the poll loop stops accepting work but in-flight jobs keep running on a separate work context for `WORKER_SHUTDOWN_GRACE_SECONDS` (default 25), after which they are cancelled individually so each still publishes its `run_end`; an envelope popped while at capacity during shutdown is pushed back onto the queue rather than lost. Keep that grace below the pod/container stop timeout (the Helm chart sets pod `terminationGracePeriodSeconds` per worker pool, default 60, and passes the Go worker `grace - 10`).
- Executors support Linux-only impersonation and Kerberos bootstrap: `executor.impersonate_user` and `executor.kerberos.{principal,keytab,ccache}`. Kerberos credential cache is destroyed (`kdestroy`) in a `finally` block immediately after the job finishes. The `keytab` path is masked (`"********"`) in all job API responses.
- **Credential domain validation**: the `?domain=` query parameter on admin credential endpoints is validated against the live `hydra:domains` Redis set; unknown domains receive a 404.
- **Git PAT hygiene**: `worker/utils/git.py` injects the PAT into the HTTPS clone URL only for the network operation, then rewrites `origin` in `.git/config` to the clean URL before the workspace is cached, so tokens do not persist on disk.
- **SQL temp file security**: SQL driver scripts are written via `tempfile.mkstemp()` (mode `0o600`) so the connection URI is never world-readable during execution.
- **Sensor executor** (`executor.type == "sensor"`): dispatched and executed entirely on workers. The worker polls an HTTP endpoint or SQL query at `poll_interval_seconds` intervals. Scheduler resolves `credential_ref` at dispatch time so the worker needs no MongoDB access. No scheduler-side sensor evaluation loop exists.
- **Worker capabilities are fail-closed**: `_detect_capabilities()` in `worker/executor.py` only advertises an executor type after a concrete preflight check (e.g., `shell` requires a shell binary to execute successfully; `sql` requires Python AND a DB driver; `sensor` is always present since HTTP sensor uses stdlib). `startup_duration_ms` is recorded in worker registration metadata and the start/restart operation event.
- **Run timing fields** in `run_end` events (persisted to `job_runs`): `queue_latency_ms`, `total_run_ms`, `source_fetch_ms` (source provisioning time), `env_prep_ms` (Python env preparation time).
- Domains: default `prod` is seeded on scheduler startup; additional domains live in Mongo (`domains` collection) with token hashes cached in Redis. Admin token bypasses domain scoping; domain tokens scope all other requests. Admin-token use is audit-logged (INFO, `scheduler.utils.auth`) for every state-changing request (non-GET/HEAD) and every cross-domain `?domain=` override; routine admin reads are deliberately not logged because the UI polls.
- Domain naming is strict in admin APIs: `2-63` chars, lowercase letters/numbers with optional `_`/`-`, and must start/end with alphanumeric.
- SSE endpoints (`/events/stream`, `/runs/{id}/stream`) emit *named* events (`log_chunk` etc., which `EventSource.onmessage` does not receive) and never block a worker thread indefinitely: each poll waits at most ~2s so a disconnected client's thread winds down (a bare `q.get()` used to leak one thread per closed tab). sse-starlette keeps a process-wide shutdown flag (`AppStatus.should_exit`) and drains open streams on SIGTERM. `tests/test_sse_streams.py` runs the app on a real loopback uvicorn because Starlette's `TestClient` cannot read an infinite stream.
- UI (`ui/`) consumes the scheduler API/SSE for jobs, workers, history, and log streaming. Docker Compose builds and serves it on port 5173; adjust `VITE_API_BASE_URL` as needed.
- UI auth/UX notes:
  - Login gate: when unauthenticated, only the auth modal/screen is shown.
  - Auth modal clearly separates `Domain Token` and `Admin Token` sign-in modes; admin mode no longer asks for a domain in the same step.
  - Header has tabbed nav for Operate/Observe/Workers, a separate Admin button beside settings, persistent dark/light toggle, and a Settings drawer for domain/token/admin actions.
  - Admin page is also used for domain self-service when logged in with a domain token (domain settings + credentials for active domain).
  - Worker detail page includes metrics trend plotting + concurrency-lane timeline/Gantt + operational event timeline.
  - Workers main page includes an aggregated Execution/Business timeline section (all workers) for recent run spans and operational events.
  - Job detail page supports in-place editing of existing jobs and quick activate/deactivate (schedule enabled) actions.
  - Job creation/edit form's "Advanced Settings" (Placement, Completion Criteria, Notifications, Auth & Impersonation, Source Provisioning, Advanced Retry Settings, Misc) render as `Tabs` rather than a flat scroll, matching `JobDetail.tsx`'s tabbed layout convention.
  - Logs view supports search/highlight, parsed/raw modes, expansion, and copy actions.
  - AI log helper supports multiple analysis modes (failure fix, summary, error extraction, retry tuning, custom question).
  - Theme and key panel states persist via localStorage.
  - Accessibility: `StatusBadge` renders every run status (`pending`/`dispatched`/`running`/`success`/`failed`/`timed_out`, plus unknown values) with a distinct icon and text label and an `aria-label`, so status is never conveyed by color alone; icon-only buttons carry `aria-label`s.
  - **Demo mode** (`useDemoMode()` hook, reads `demo_mode` off `GET /health`, driven by the scheduler's `HYDRA_DEMO_MODE` env var — off by default): gates a "Demo Tools" header button on Home (`DemoToolsDrawer.tsx` — executor smoke test over shell/python, a `depends_on` dependency-graph demo using two real jobs created just-in-time so the second's `depends_on` can reference the first's actual `_id`) and Admin's "Import Jobs" card + "Demo Quick Actions" card (`DemoQuickActions.tsx` — create a throwaway domain pre-seeded with `demo-*` templates; a credential create/list/delete round-trip that asserts the secret payload is never echoed back). This is a UI-declutter switch only, not an authorization boundary — every action goes through endpoints (`POST /jobs/`, `POST /admin/domains`, ...) that work identically regardless of the flag.

## Project Structure & Key Modules

- `scheduler/main.py` bootstraps FastAPI + CORS, reads `HYDRA_MODE`, and (in `combined` mode) starts all orchestration loops via `OrchestratorManager`. Startup and shutdown are wired via a FastAPI `lifespan` context manager (`@asynccontextmanager`); the underlying `on_startup()` and `on_shutdown()` functions remain callable directly for tests.
- `scheduler/startup.py` — shared initialisation helpers (`ensure_admin_token`, `ensure_domains_seeded`, `ensure_indexes`) used by both the API and the standalone orchestrator entrypoint.
- `scheduler/orchestrator.py` — `OrchestratorManager` (loop registry, thread management, Redis heartbeat) and `create_standard_orchestrator()` factory.
- `scheduler/orchestrator_entrypoint.py` — standalone control-plane process; run with `python -m scheduler.orchestrator_entrypoint` when `HYDRA_MODE=api`.
- `scheduler/api/*` expose jobs, workers, health, events (SSE), logs streaming, history, and admin domain/template management.
- `scheduler/api/workers.py` — worker list/state + metrics/timeline endpoints.
- `scheduler/api/metrics.py` + `scheduler/metrics.py` — Prometheus `GET /metrics` and KEDA's `GET /metrics/queue`, hand-written text format with no extra dependency.
- `scheduler/api/ai.py` — AI endpoints: `generate_job` (NL → job JSON), `analyze_run` (single-run log analysis), `predict_duration` (historical duration percentiles, no LLM), `diagnose_regression` (diffs a failed run against the job's last success + duration baseline, returns a structured root-cause hypothesis). `_call_llm()` is the single Gemini/OpenAI dispatch point all four share where applicable; `duration_percentiles()` is shared by `predict_duration`, `diagnose_regression`, and the `long_running_outliers` investigation.
- `scheduler/api/investigations.py` — canned, LLM-free operational checks (`failed_recent`, `long_running_outliers`, `flaky_jobs`, `never_succeeded`, `sla_miss`, `retry_storm`, `dead_letter`, `queue_starvation`, `worker_offline`, `schedule_overdue`) exposed as `GET /investigations/` (catalog) and `GET /investigations/{key}` (run one). Deliberately does not call an LLM — every check is a fixed, whitelisted query, so it needs no provider API key and returns instantly. `retry_attempt` (sent by both workers in every `run_end` event) is persisted onto `job_runs` docs by `run_events.py::_handle_run_end` specifically so `retry_storm`/`dead_letter` have something to query — it was previously received and silently dropped. `dead_letter` flags jobs configured with retries whose most recent run failed/timed out after `retry_attempt` reached `max_retries` — distinct from `retry_storm`, which flags jobs still actively retry-looping. `queue_starvation` reads the pending queue plus `job_enqueue_meta.no_worker_count` (same `SCHEDULER_STARVATION_WARN_THRESHOLD` as the scheduler's warning); `worker_offline` lists registered workers with a lapsed heartbeat that an operator did not deliberately set offline and returns rows with `entity: "worker"` (worker id in `job_id`/`job_name`); `schedule_overdue` flags enabled cron/interval jobs whose `next_run_at` is >5 minutes stale, which means the orchestrator isn't triggering them (the trigger loop advances `next_run_at` the moment it enqueues).
- `scheduler/models/*` define Pydantic models for jobs, runs, workers, executors, and scheduling.
- `scheduler/utils/*` house affinity checks, worker selection, failover logic, auth helpers, schedule math, and logging setup.
- `worker/worker.py` registers the worker, maintains heartbeats, executes jobs, emits `run_start`/`run_end` events to Redis, and records worker operation events.
- `worker/utils/*` contain shell/exec helpers, python env prep (`uv`/venv/system), completion criteria evaluation, concurrency counters, and heartbeats.
- `worker/utils/git.py` — Git clone/checkout logic. PAT is injected for the network operation only; the remote URL is rewritten to strip credentials before the workspace is cached.
- `worker/executor.py` — Job execution engine (shell/python/batch/powershell/sql/http/external/sensor) with git source support.
- `worker/runtime.py` — Host runtime discovery, configured tool paths, and fail-closed capability detection.
- `worker/executor.py` — also handles Linux impersonation + Kerberos pre-auth when configured.
- `worker/__main__.py` — CLI entry point; dispatches to `worker_main()` (default) or `bootstrap.main()` when the first argument is `bootstrap`.
- `worker/bootstrap.py` — Windows worker bootstrap/watchdog: `BootstrapConfig` model, PID-lock helpers, watchdog loop, and `action_install`/`action_remove`/`action_run`/`action_validate` functions. CLI: `python -m worker bootstrap <install|remove|run|validate>`.
- `worker/windows_tasks.py` — Thin wrapper around `schtasks` for Windows Task Scheduler management. All public functions raise `RuntimeError` on non-Windows platforms. (A Windows Service alternative via NSSM wraps the same `bootstrap run` watchdog with no code changes — docs only, see `docs/windows-worker-bootstrap.md`.)
- `go-worker/` — Go worker implementation, same Redis protocol/env-var contract as the Python worker. `main.go` entry point; `internal/worker/worker.go` (dispatch loop + heartbeat file for liveness probes), `internal/executor/executor.go` (shell/python/batch/powershell/sql/http/external — impersonation/Kerberos supported on Linux/macOS via `sudo`/`kinit`, matching Python) + `internal/executor/executor_sensor.go` (sensor executor — HTTP polling via Go's stdlib, SQL polling bridged through a Python interpreter, same as the SQL executor), `internal/source/source.go` (Git provisioning), `internal/workspace/cache.go`, `internal/config/config.go`, `internal/redisclient/client.go`. Tested with `go test ./...`; no Windows bootstrap equivalent (Python-only).
- `ui/src/App.tsx` — Main React component; header holds the Admin button and the "Investigate" button that opens `InvestigateDrawer`.
- `ui/src/api/` — API client with domain-scoped token management; `ui/src/api/investigations.ts` is the client for the canned-checks tool.
- `ui/src/components/JobForm.tsx` — Job creation form with AI generation (re-exports the decomposed `job-form/` module).
- `ui/src/components/JobRuns.tsx` — Run history with AI failure analysis.
- `ui/src/components/FailureInsight.tsx` — AI Log Assistant + "Compare vs Last Success" (Run Diff Copilot) on a run's log view.
- `ui/src/components/InvestigateDrawer.tsx` — canned-investigations drawer; `ui/src/components/ProviderSelect.tsx` — shared Gemini/OpenAI picker used by every AI feature.
- `examples/acceptance-demo-jobs.yaml` — apply with `scripts/hydra-apply.py` to seed a domain with example jobs (echo, bash script, `date`, write/read-a-file, a worker-locality pair) for manually poking around after logging in; the same set (minus the locality pair) is also in `scheduler/examples/templates.py`, one click away via the UI's "Start from Template" drawer (`GET /jobs/templates`, `POST /admin/job_templates/{id}/import`). `deploy/helm/hydra` has the Kubernetes Helm chart (in-cluster Redis has a generated password and an append-only file, MongoDB a generated root user, both kept in the chart Secret with `MONGO_URL`; `redis.enabled`/`mongodb.enabled: false` switch to `externalRedis`/`externalMongodb`, optionally from an `existingSecret`; worker pools take `extraEnv`), including `values.schema.json` (validates types/enums — e.g. rejects a worker pool's `maxConcurrency <= 0` or an unquoted numeric `resources.*.cpu` — while explicitly allowing the chart's several deliberate empty-string sentinels like `storageClassName`/`apiBaseUrl`/`ingress.className`/`allowedUsers`) and an optional `PodDisruptionBudget` per single-pod component (`redis`/`mongodb`/`scheduler`, plus `orchestrator` when `scheduler.mode: separated` splits background-loop orchestration into its own Deployment, each off by default via `<component>.podDisruptionBudget.enabled`); `docker-compose.yml` + `docker-compose.worker.yml`/`docker-compose.worker.go.yml` (single pool) or `docker-compose.workers.yml` (multiple pools side by side) + `docker-compose.separated.yml`/`docker-compose.dev.yml` define local stacks. `docker-compose.yml`'s Redis/MongoDB/worker containers are split onto an internal-only network (no host ports, no path to the internet) with the worker running as a dedicated non-root, read-only-rootfs user; datastore auth is opt-in via `.env` (`SCHEDULER_REDIS_PASSWORD`, `MONGO_INITDB_ROOT_USERNAME`/`PASSWORD` — both gracefully degrade to no-auth when unset, matching this file's long-standing zero-config default). `deploy/compose/` holds operational tooling beyond what compose itself provides: `scripts/backup-volumes.sh`/`restore-isolated.sh` (encrypted volume backup + isolated-restore verification), `scripts/verify-live.sh`/`verify-worker-boundary.sh` (post-deploy checks) — see `deploy/compose/README.md`.
- `.github/workflows/container-images.yml` validates builds for the four
  deployable images (`push: false` — build-validation only, no registry
  push) on every push to main. Tagged with the version release-please
  tracks (read from `pyproject.toml` at build time); never publish an
  implicit `latest` release.
- `.github/workflows/push-images.yml` is the one that actually ships a
  release: triggered on a release-please tag (`v*`), it builds and pushes
  all four images to `ghcr.io/<owner>/<image>` tagged with that release's
  version (derived from the tag itself, no `latest` tag). See the Helm
  chart's README for pointing `image.repository`/`imagePullPolicy` at it.
- `tests/` — Backend integration and unit tests.
- `tests/test_ai.py` — AI endpoint tests (generate/analyze/predict/diagnose). `tests/test_investigations.py` — canned-checks tests. `tests/test_mongo_client.py` — asserts the Mongo client is constructed `tz_aware=True` (a real prior bug: BSON datetimes decode naive by default, which crashes arithmetic against `datetime.now(timezone.utc)` elsewhere in the scheduler). `tests/test_redis_acl_reconciliation.py` — the Redis ACL self-heal loop (below).
- `tests/acceptance/` — home-lab acceptance suite, opt-in (`HYDRA_ACCEPTANCE=1`, never runs in CI): stands up or points at a real deployment and checks domain isolation, the full executor matrix, mixed Python+Go worker-pool routing, and chaos/resilience (worker killed mid-job, Redis/Mongo restarted). Three backends (`docker` fully self-provisioning, `kubectl` verifies an already-Helm-installed deployment, `none` bare API smoke check) — see `tests/acceptance/README.md`. Run via `./scripts/run-acceptance-tests.sh`.

## Hydra lite edition (`hydra_lite/`, branch `feat/hydra-lite`)

A single-host, database-free, user-scoped edition: no Redis, MongoDB or Docker. One daemon process (FastAPI on `127.0.0.1:8000` by default) owns a SQLite (WAL) store, a trigger loop and an in-process thread worker pool; runs execute through the same `worker.executor.execute_job` as the full edition. It is still just "Hydra" to users: config in `%APPDATA%\Hydra` / `~/.config/hydra`, `HYDRA_*` env vars, and **`hydra-ctl` works against either edition** because the lite API mounts the same paths and response shapes (`/jobs/`, `/runs/{id}`, `/history/`, `/workers/`, `/health`...) and accepts `x-api-key`. `GET /health` reports `edition: "lite"|"full"`; areas the lite edition lacks (`/admin`, `/domain`, `/credentials`, `/ai`, `/investigations`, backfill, worker detach) answer 501 "not supported by this Hydra edition".

- **One vocabulary, shared code** (no divergence from the full edition): lite stores only the full edition's run states (`scheduler/models/job_run.py`: `RUN_STATES`, `TERMINAL_STATES`, `ACTIVE_STATES`) and `JobRun` column names (`start_ts`, `end_ts`, `returncode`, `completion_reason`, `retry_attempt`, ...). How a run ended (`killed`, `lost`) is a `completion_reason` plus the `run_events` type, never a new status. Shared modules: `scheduler/utils/post_run.py` (`decide_post_run`, `sla_exceeded` — used by `run_events._handle_run_end` and lite's `Lifecycle`), `scheduler/utils/retry.py` (backoff/jitter, `SCHEDULER_RETRY_*`), `scheduler/utils/notifications.py` (webhooks), `scheduler/utils/job_validation.py`, `scheduler/utils/modes.py` (`HYDRA_MODE`), `scheduler/models/run_params.py`, `WorkerState` in `scheduler/models/worker_info.py`, and `ScheduleConfig` (including its `timezone`, `misfire_policy`, `catch_up_limit`, `overlap_policy`). Lite honors `HYDRA_MODE=combined` only and rejects `api`. When changing any of these, change them once, in the shared module.
- `hydra_lite/store/` — SQLite schema + `Store` (jobs, `job_versions`, runs, `run_events` audit trail, `schedule_events` for decisions that create no run, workers). Queue claim is one atomic `UPDATE ... RETURNING` (priority, then age; honours `not_before` and `overlap_policy: queue` exclusivity); the daemon is the only writer. `finish_run` returns `(run, changed)` so follow-ups run exactly once per run.
- `hydra_lite/lifecycle.py` — `Lifecycle.finalize`: retry (a new pending run carrying `retry_attempt`, the same params and a persisted `not_before` delay, so it survives restarts), dependents (any enabled job whose `depends_on` contains the finished job, on success), failure webhooks (after retries are exhausted), and orphan recovery on startup. `hydra_lite/loops.py` — timeout backstop (kills a run `TIMEOUT_GRACE_SECONDS` past its `timeout` with reason `timeout` → `timed_out`), SLA monitor (`sla_miss_alerted`, once per run), and retention (`HYDRA_RUN_RETENTION_DAYS`, lite default 90, `0` disables; full edition default is off). `hydra_lite/scheduling.py` — trigger loop with misfire policies (`skip|run_once|catch_up`; a tick older than `MISFIRE_GRACE_SECONDS` counts as missed) and overlap policies (`allow|skip|queue`) applied to scheduled ticks only.
- **Workers (phase 4)**: one execution path, `worker/runner.py::execute_run(sink, ...)`, with a `LocalSink` (in-process pool, writes the store directly) or an `HttpSink` (subprocess worker, `python -m hydra_lite.worker`). The wire protocol lives under `/internal/*` (`daemon/internal.py`): `register` (metadata in the full edition's worker-hash shape, stored in `workers.meta`), long-poll `claim` (affinity via `scheduler.utils.affinity.passes_affinity`; returns main-shaped envelopes), `heartbeat` (carries kill orders and drain/stop back to the worker, and flags runs the daemon no longer assigns to it as `orphaned`), `events` (the full edition's own `run_start`/`run_end` payload dicts, plus lite's optional `event_type`/`run_retry`) and batched `logs`. `loops.reap_workers` requeues a dead worker's dispatched runs and fails its running ones as `lost` (then the normal retry decision); `loops.reconcile_worker` does the same for runs a worker no longer reports, which is what catches a worker restarted under the same id. `daemon/supervisor.py` spawns/restarts (backoff 1s→30s) worker processes, scales up when pending work exceeds free capacity (`HYDRA_MAX_WORKERS`), and drains+stops idle non-permanent workers after `idle_stop_seconds`. Workers exit on their own if the daemon is unreachable for `WORKER_ORPHAN_EXIT_SECONDS` (120). Config: `[workers] mode, default_count, max_count, max_concurrency, tags, idle_stop_seconds, heartbeat_ttl` (`SCHEDULER_HEARTBEAT_TTL`, `SCHEDULER_WORKER_OFFLINE_PRUNE_SECONDS` are the full edition's names). `hydra-ctl worker spawn|stop` (lite only). `worker/protocol.py` holds `WORKER_PROTOCOL_VERSION`; the scheduler image keeps its own copy and `tests/test_worker_protocol_mismatch.py` pins them together.
- `hydra_lite/daemon/` (`app.py` API, `runtime.py` `Daemon` + local token file), `worker/` (`runner.py`, `inproc.py`, `client.py`, `router.py`), `logs.py` (per-run `.out`/`.err` files, byte-offset reads), `serialize.py`, `jobs.py` (reuses the main pydantic job models), `cli_lite.py` (`hydra-ctl lite daemon run|start|stop|status`, `lite config path|show|init`).
- **Misfire/overlap in both editions (phase 6d)**: the planner `plan_ticks`/`select_ticks` lives in `scheduler/utils/schedule.py` and is used by `scheduler/scheduler.py::_trigger_job` (the full trigger loop, one compare-and-set per job) and by lite's `Store.trigger_schedule` path. Defaults are `misfire_policy: run_once` and `overlap_policy: allow`. **Behaviour change for the full edition:** after an outage a cron/interval job now runs *once* instead of replaying every missed tick (one per loop pass, which was the old behaviour); `misfire_policy: catch_up` (bounded by `catch_up_limit`, replayed one tick per pass because the pending queue holds one entry per job id) restores it, `skip` drops missed ticks. `overlap_policy: skip` drops a tick while the job is pending or has a `job_running:<domain>:<job_id>` key; `queue` makes the dispatch loop put the job back until that key is gone. A job in the instant between dispatch and start has no `job_running` key yet, so a rare overlap is still possible in the full edition.
- **Cron timezone**: `scheduler/utils/schedule.py::cron_next` evaluates cron in `schedule.timezone` (IANA name via `zoneinfo`; `tzdata` is a Windows dependency) for *both* editions, firing once per local wall-clock time across DST changes. Before this the full edition ignored the field and used UTC.
- Auth: random token in the data dir, sent as `x-api-key` or `Authorization: Bearer`; `hydra-ctl` reads the token file automatically for loopback API URLs when no token is given.
- Shared code: job validation lives in `scheduler/utils/job_validation.py` (used by `scheduler/api/jobs.py` and `hydra_lite/jobs.py`; lite additionally rejects `sql`/`sensor` executors for now). `tests/lite/test_shape_contract.py` validates lite job/run/worker responses against main's pydantic models (`JobDefinition`, `JobRun`, `WorkerInfo`) and requires every main field to be present, so main-side schema changes fail the lite suite.
- `hydra-ctl` exit codes (stable, for scripts): 0 ok, 1 error, 2 usage (argparse), 3 server unreachable, 4 not found, 5 `run --wait` finished non-success.
- **Concurrency rules the stress test established** (see `docs/lite/stress-testing.md`): schedule ticks go through `Store.trigger_schedule`, a single transaction that compare-and-sets `next_run_at` (never read-modify-write a job from the trigger loop, or a concurrent `disable` is lost) and creates no `job_versions` row (versions are user edits only); reads use per-thread read-only WAL connections (`Store._reader`) so API reads never queue behind the writer; `time.monotonic()` must not be compared against 0 for "never ran"; a worker that re-registers or heartbeats is reconciled against the runs the daemon assigned it (`loops.reconcile_worker`). `scripts/lite_stress.py` (profiles `smoke`/`full`; `HYDRA_STRESS=1 pytest tests/lite/test_stress_smoke.py`) starts a real daemon + worker processes and checks exactly-once execution, bounded queues under `overlap_policy: skip`, chaos (`kill -9` of workers and the daemon) and soak behaviour. User guide: `docs/lite/README.md`.
- Tests: `tests/lite/` (store, config, scheduling, API, protocol, subprocess workers, and `hydra-ctl` driven against a real uvicorn). Still to do (see the plan): sql/sensor + bypass + artifacts + status page (phase 6a-c), full-edition misfire/overlap (6d), release plan (6e).
- **Operating the lite daemon (phase 5)**: `hydra-ctl lite service install|remove|start|stop|restart|status` (`hydra_lite/service/`: a per-user Task Scheduler task `\Hydra\Daemon` via `worker/windows_tasks.py` — extended additively with `ONLOGON`/`run_level`/`hidden`/`restart_count`, the worker bootstrap's generated script is pinned unchanged — or a `systemd --user` unit rendered by `systemd_user.render_unit`). The daemon holds an OS file lock (`daemon.lock`, `hydra_lite/pidlock.py`) so two instances never share a data dir, exits non-zero if it cannot bind, and with `--service`/`HYDRA_LOG_FILE` logs to a rotating `daemon.log` (no console on `pythonw`). `hydra-ctl lite doctor` (`hydra_lite/doctor.py`) and `lite backup` (SQLite online backup). **Schema v1 is frozen**: change the database only with `hydra_lite/store/migrations/NNNN_name.sql` (applied in one transaction after a `hydra.db.pre-vN.bak` copy); `tests/fixtures/lite_v1.db` is a committed v1 database that every migration must upgrade — never regenerate it to make a test pass. The in-process worker now honours affinity like a subprocess worker.
- **Artifacts (phase 6b)**: the stdout marker `__HYDRA_ARTIFACT__: {"name": ..., "metadata": {...}}` is parsed by the shared `worker/utils/artifacts.py::parse_artifact_marker` (used by `worker/worker.py` and lite's runner). In lite a published artifact is upserted into the `artifacts` table (migration `0002_artifacts.sql`, the first real migration) and every enabled job whose `triggers_on_artifacts` contains the name is enqueued with the raw-key param `HYDRA_UPSTREAM_ARTIFACT_METADATA` (JSON) and a `triggered_by` event; the publishing job is never re-triggered by its own artifact (the full edition would loop). Over the worker protocol it is the full edition's `artifact_emitted` event. Lite-only read endpoints: `GET /artifacts/`, `/artifacts/{name}`, `/runs/{id}/events`, `/jobs/{id}/schedule_events`. **sql/sensor** jobs are accepted (workers advertise the capability only with SQLAlchemy, i.e. the `sql` extra); `credential_ref` is rejected because lite has no credential store. **`bypass_concurrency`** runs on an extra slot when a worker is at `max_concurrency`, capped by `SCHEDULER_BYPASS_MAX_EXTRA`. Output an executor only *returns* (sensor timeout, etc.) is written to the run log when that stream streamed nothing.
- **Pipelines (both editions)**: a pipeline is a separate definition (`scheduler/models/pipeline.py`: `PipelineSpec`, file key `pipeline:`), unrelated to a job's `depends_on`. The pure engine `scheduler/utils/pipeline_engine.py` (trigger rules, `next_step`, `rollup`, rerun sets, task params, output limits) is shared; the full edition drives it from `scheduler/pipelines.py` (Mongo `pipelines`/`pipeline_runs`, every change a compare-and-set on `version`; called from `run_events` on run start/end/artifact, from the trigger loop for scheduled pipelines and from the reconcile loop) and lite from `hydra_lite/pipelines.py` (migration `0003_pipelines.sql`, holds `store.lock`; called from `Lifecycle._follow_up`/`publish_artifact`, `scheduling.tick` and the maintenance loop). A pipeline run freezes the spec; each task run is an ordinary run with `pipeline_id`/`pipeline_run_id`/`pipeline_task` (and `retry_of` on retries), and a task run never fires its job's `depends_on` dependents. Outputs are the artifacts a task emits (16 KiB each, 32 per task), passed to direct downstream tasks as `HYDRA_UPSTREAM_OUTPUTS`. API in `scheduler/api/pipelines.py` and `hydra_lite/daemon/pipelines_api.py` (same paths and shapes); `hydra-ctl apply/validate` detect pipeline files; `hydra-ctl pipeline run|rerun|cancel|backfill`. Deleting a job a pipeline uses is a 409. Docs: `docs/pipelines.md`.
- **Status page (phase 6c)**: `hydra_lite/daemon/static/index.html` is served at `GET /` (the only open path besides `/health`; it holds no data, `Cache-Control: no-store`). Vanilla JS that builds the DOM from text nodes only (a test bans `innerHTML` and friends and any external URL) and reads the authenticated API every 5 s; strictly read-only. The token arrives in the URL fragment (`hydra-ctl lite ui` opens it) or via the sign-in form and is kept in `sessionStorage`. `tests/lite/test_status_page.py` renders it in headless Chromium when one is available.
- **Dependencies are split**: base = the lean set lite and `hydra-ctl` need; `[full]` = Redis/MongoDB/AI/crypto/sse-starlette (the scheduler and worker images install `--extra full`; CI and dev use `uv sync --dev --all-extras`); `[sql]` = SQLAlchemy. `tests/lite/test_lean_imports.py` fails if any lite module imports a heavy package, and `scripts/lite_install_smoke.py` runs a job from a clean venv with no extras. Docs: `docs/lite/install.md`.

## Building and Running

The project relies heavily on Docker Compose for orchestration.

### Prerequisites

*   Docker
*   Docker Compose
*   Git (for local development)

### Quick Start (Full Stack)

To start the scheduler, worker, UI, Redis, and MongoDB:

```bash
# Using the helper script (recommended for dev)
./scripts/dev-up.sh

# OR using docker-compose directly
ADMIN_TOKEN=admin_secret GEMINI_API_KEY=<your_key> OPENAI_API_KEY=<your_key> docker compose up --build
```

The services will be available at:
*   **UI:** http://localhost:5173
*   **Scheduler API:** http://localhost:8000
*   **Redis:** localhost:6379
*   **MongoDB:** localhost:27017

### Running a Worker Separately

Workers can be run independently to scale processing power.

```bash
API_TOKEN=<domain_token> DOMAIN=prod \
REDIS_URL=redis://localhost:6379/0 REDIS_PASSWORD=<acl_password> \
docker compose -f docker-compose.worker.yml up --build

# Scale workers (WORKER_ID defaults to auto-generated unique IDs)
API_TOKEN=<domain_token> DOMAIN=prod \
docker compose -f docker-compose.worker.yml up --build --scale worker=2

# Go worker variant
API_TOKEN=<domain_token> DOMAIN=prod \
REDIS_URL=redis://localhost:6379/0 REDIS_PASSWORD=<acl_password> \
docker compose -f docker-compose.worker.go.yml up --build

# Scale Go workers
API_TOKEN=<domain_token> DOMAIN=prod \
docker compose -f docker-compose.worker.go.yml up --build --scale go-worker=2
```

### Development Servers

For local development without Docker:

- Scheduler: `uvicorn scheduler.main:app --reload --host 0.0.0.0 --port 8000`
- UI: `npm install && npm run dev` inside `ui/` (set `VITE_API_BASE_URL`)

### Helper Scripts

Located in `scripts/`:
*   `dev-up.sh`: Starts the development stack.
*   `dev-down.sh`: Stops the development stack.
*   `test.sh`: Runs Python backend tests.
*   `test-all.sh`: Quick subset only — `tests/test_scheduler.py` + `tests/test_worker.py` (+ the end-to-end test with `E2E=1`) and the UI build; no ruff, Go checks, vitest or helm.
*   `ci_local.py`: Runs the GitHub Actions CI jobs locally by parsing `.github/workflows/python-ci.yml` (`--list`, `--fast`, `--only a,b`, `--skip-docker`, `--release`, `--strict`, `--dry-run`); jobs whose tools are missing are reported as SKIP with a reason. Per-job logs go to the git-ignored `.ci-local/`. Each CI job must be classified in its `JOB_META`; `tests/test_workflows.py` fails otherwise (and statically checks pins, permissions, paths and container names).
*   `worker-up.sh`: Starts a single worker pool against an existing scheduler; `WORKER_FLAVOR=python` (default) or `WORKER_FLAVOR=go` picks `docker-compose.worker.yml` vs `docker-compose.worker.go.yml`.
*   `build-images.sh`: Builds Docker images.
*   `create-domain.sh`: Creates a new domain via the API.
*   `provision-redis-acl.sh`: Rotates/provisions domain worker Redis ACL credentials via admin API.
*   `configure-external-redis-acl.sh`: Configures domain worker ACL user directly on an external Redis server via `redis-cli`.
*   `start-domain-workers.sh`: Agentic worker bring-up for Docker/Kubernetes/Bare deployments; `WORKER_FLAVOR=python|go` selects the compose file for `WORKER_BACKEND=docker`.
*   `diagnose-domain-admin.sh`: Agentic diagnostics for domain auth and worker visibility (with optional Redis deep checks).
*   `hydra-apply.py`: Applies a job definition (YAML/JSON) via the API — used by `hydra-ctl apply`.
*   `run-acceptance-tests.sh`: Runs the home-lab acceptance suite (`tests/acceptance/`) against an already-running deployment (Docker Compose, live Kubernetes/Helm, or a bare API endpoint).

The Compose files themselves (`docker-compose.worker.go.yml`, `docker-compose.workers.yml`, etc.) live at the repo root, not in `scripts/` — see the "Docker Deployment" section of `README.md` for the full set and how they combine.

## Testing

### Backend (Python)

*   Uses `pytest` for testing.
*   Install dependencies: `uv sync --dev --all-extras` (a plain `uv sync` installs only the lean set the lite edition and `hydra-ctl` need; the scheduler/worker imports Redis, MongoDB and the AI SDKs from the `full` extra, and the Dockerfiles install `--extra full`)
*   Run tests: `./scripts/test.sh` or `uv run pytest tests/`
*   Specific tests: `uv run pytest tests/test_scheduler.py tests/test_worker.py`
*   Test files located in `tests/`
*   Note: The end-to-end test is skipped unless the full stack is running.
*   Dependency canaries (run unmocked SDK/library code so an upgrade can't change behavior silently): `tests/test_encryption_compat.py` (fixed Fernet tokens that must keep decrypting — never regenerate them to make a failure pass), `tests/test_cron_schedule.py` (cron next-run semantics with fixed clocks), `tests/test_llm_clients.py` (the real `openai`/`google-genai` clients against an `httpx.MockTransport`), `tests/test_bson_datetimes.py`, plus the real-server `tests/test_redis_integration.py` and `tests/test_sse_streams.py`. `tests/test_ai.py` mocks whole SDK modules and cannot catch SDK API changes.
*   Home-lab acceptance suite (`tests/acceptance/`) is separate from all of the above — opt-in, minutes not seconds, never runs in CI. `./scripts/run-acceptance-tests.sh` or `HYDRA_ACCEPTANCE=1 uv run pytest tests/acceptance -v`. See `tests/acceptance/README.md`.

### Operator CLI

*   Run `uv run hydra-ctl --help` for the resource-oriented API client.
*   Configure it with `HYDRA_API_URL`, `HYDRA_TOKEN`, and `HYDRA_DOMAIN`; the
    token and domain also fall back to the worker-compatible `API_TOKEN` and
    `DOMAIN` variables.

### Frontend (React)

*   Uses `vitest` for testing.
*   `python scripts/ci_local.py --fast` reproduces the CI jobs (lint, tests, UI, Go) locally before you push.
*   Run tests: `cd ui && npm test`
*   Cypress integration tests: `cd ui && npm run cypress:open` or `cd ui && npm run cypress:run` (expects UI running on `http://localhost:5173`)

## Configuration Notes

### Common Environment Variables

- `REDIS_URL` — Redis connection URL
- `REDIS_SENTINELS` — Comma-separated Sentinel hosts (`host1:26379,host2:26379`)
- `REDIS_SENTINEL_MASTER` — Sentinel master name (e.g. `mymaster`)
- `REDIS_DB` — Redis DB index for Sentinel mode (default `0`)
- `REDIS_SOCKET_TIMEOUT` — Redis/Sentinel socket timeout seconds (default `2`)
- `REDIS_USERNAME` / `REDIS_PASSWORD` — Redis auth for master connection
- `REDIS_SENTINEL_USERNAME` / `REDIS_SENTINEL_PASSWORD` — Optional Sentinel auth
- `MONGO_URL` — MongoDB connection URL
- `MONGO_DB` — MongoDB database name
- `SCHEDULER_HEARTBEAT_TTL` — Heartbeat TTL for workers
- `SCHEDULER_WORKER_OFFLINE_PRUNE_SECONDS` — Age threshold to prune stale offline worker registry records (default `1800`; minimum effectively `3 * SCHEDULER_HEARTBEAT_TTL`)
- `SCHEDULER_STARVATION_WARN_THRESHOLD` — Number of no-worker misses before logging a starvation warning for a pending job (default `5`)
- `SCHEDULER_BYPASS_MAX_EXTRA` — Maximum bypass_concurrency jobs per worker above its `max_concurrency` limit; `0` = unlimited (default `0`)
- `SCHEDULER_ACL_RECONCILE_INTERVAL` — Seconds between passes of the Redis ACL reconciliation loop, which re-applies persisted worker ACL users so a Redis-only restart self-heals (default `30`)
- `SCHEDULER_MONGO_HEALTH_CHECK_INTERVAL` — Seconds between passes of the MongoDB self-healing loop, which pings Mongo and resets the client singleton on persistent failure (default `30`)
- `HYDRA_RUN_RETENTION_DAYS` — Purge `job_runs` older than this many days via the run_retention_loop background loop. Unset or `0` disables purging entirely (default) (full output kept in `run_logs` is purged with them)
- `HYDRA_RUN_DOC_OUTPUT_BYTES` — (scheduler) most bytes of each output stream kept on a run document (default 1 MiB; head and tail with an omitted-bytes marker). A longer stream is stored whole in the `run_logs` collection in 1 MiB chunks and served by `GET /runs/{run_id}/logs?out_offset&err_offset` (same shape as lite), which `hydra-ctl logs <run_id>` pages through
- `SCHEDULER_RUN_RETENTION_CHECK_INTERVAL` — Seconds between passes of the run retention loop (default `3600`)
- `SCHEDULER_RETRY_BACKOFF_CAP_SECONDS` — Ceiling for the exponential backoff applied to scheduler-level job retries (each retry's delay doubles from the job's `retry_delay_seconds`, capped here; default `300`)
- `SCHEDULER_RETRY_JITTER_FRACTION` — +/- fraction of each scheduler-retry delay that is randomised so correlated failures don't retry in lockstep (default `0.2`; `0` disables). Note scheduler-level retries wait in an in-process daemon thread, so a scheduler restart drops retries still waiting out their delay
- `CORS_ALLOW_ORIGINS` — CORS allowed origins
- `ADMIN_TOKEN` — Admin authentication token
- `HYDRA_METRICS_TOKEN` — bearer token for `GET /metrics` (Prometheus text format, `scheduler/metrics.py`) and `GET /metrics/queue?domain=` (JSON queue numbers KEDA scales worker pools on); opens nothing else. The admin token works too. Counters/histograms live in the Redis hash `hydra:metrics:v1` (incremented in `run_events.py` and the SLA monitor); gauges are read at scrape time. See `docs/metrics.md`
- `HYDRA_METRICS_PUBLIC` — `true` serves both metrics endpoints with no token
- `HYDRA_TRUSTED_USER_HEADER` — header a login proxy sets to the signed-in user (the chart's oauth2-proxy sets `X-Forwarded-Email`). Read by `utils/auth.py` into `request.state.user` (`request_user()`); logged on every state-changing call (`audit method=... user=...`), stored as `requested_by` on manual/ad hoc/backfill runs and pipeline runs and as `changed_by_user` on job versions. An audit label only: it grants nothing, and anyone reaching the scheduler around the proxy can set it. See `docs/login-proxy.md`
- `ADMIN_DOMAIN` — Admin domain name
- `GEMINI_API_KEY` — Google Gemini API key for AI features
- `OPENAI_API_KEY` — OpenAI API key for AI features
- `LOG_LEVEL` — Logging level
- `HYDRA_DEMO_MODE` — Surfaces `demo_mode: true` on `GET /health`, which gates demo/test UI elements (Demo Tools drawer, Admin's Import Jobs + Demo Quick Actions cards). Off by default; `docker-compose.dev.yml` defaults it on; the Helm chart's `demoMode.enabled` value controls it for Kubernetes. UI-declutter only, not an authorization boundary.

### Worker Environment Variables

- `DOMAIN` — Domain the worker belongs to
- `API_TOKEN` — Authentication token for the worker
- `REDIS_PASSWORD` — Domain-scoped worker Redis ACL password (Redis username is derived from `DOMAIN`)
- `WORKER_ID` — Unique worker identifier
- `WORKER_TAGS` — Tags for worker affinity
- `ALLOWED_USERS` — Users allowed to submit jobs to this worker
- `MAX_CONCURRENCY` — Maximum concurrent jobs
- `WORKER_STATE` — Initial worker state
- `DEPLOYMENT_TYPE` — Type of deployment. Auto-detected if not set: `docker` (Linux inside a Docker container), `scheduler` (set automatically by the Windows bootstrap watchdog), `standalone` (bare-OS process, not containerised and not managed by Task Scheduler). Override to `kubernetes` or other values as needed.
- `WORKER_METRICS_SAMPLE_SECONDS` — sampling interval for worker metrics history (default `15`)
- `WORKER_METRICS_WINDOW_SECONDS` — rolling metrics retention window in seconds (default `1800`)
- `HYDRA_MAX_LOG_BYTES` — (both workers) most bytes of each output stream a `run_end` event carries (default 64 MiB; head and tail kept, the run is marked `worker_output_truncated`). Live streaming is unaffected
- `WORKER_SHUTDOWN_GRACE_SECONDS` — (both workers) how long in-flight jobs may keep running after SIGTERM before being cancelled (default `25`; keep below the container stop timeout). A job cancelled this way ends `failed` with `completion_reason: "worker shutdown: grace period expired"`, so its `max_retries` decides whether it runs again

### Additional Notes

- Python CI (`.github/workflows/python-ci.yml`) covers 3.11 and 3.13 across Linux, macOS, and Windows, plus separate jobs for lint (ruff), the Go worker (`gofmt` check, `go vet`, `go test -race ./...`), an advisory non-blocking dependency audit (`pip-audit`, `npm audit --omit=dev`, `govulncheck`; flip to blocking once the baseline is triaged), the Helm chart (`helm lint --strict` + `helm template` in several configurations, including metrics, the login proxy and KEDA), Docker image builds (scheduler/worker/go-worker/ui, with GHA layer caching), a full-stack Compose smoke test (`tests/test_end_to_end.py`), and a Cypress browser journey. Python container images use 3.13 slim and install the locked environment with `uv`. A separate `acceptance` job runs the opt-in home-lab acceptance suite (`tests/acceptance/`) against a throwaway Compose stack, gated to only run on the release-please-created release PR (`if: startsWith(github.head_ref, 'release-please--')`) rather than every PR, since it takes minutes and needs a live deployment.
- `.github/dependabot.yml` opens weekly dependency PRs for Python (the `uv` ecosystem, **not** `pip`: CI and the Dockerfiles use `uv sync --frozen`, so only a bump that rewrites `uv.lock` is actually tested), npm, gomod, GitHub Actions and each Dockerfile directory. Minor/patch updates are grouped per ecosystem (all Actions bumps arrive as one PR); majors stay separate. Commit prefixes are `chore(deps)`/`ci`, and `commitlint.config.cjs` does not cap body/footer line length because Dependabot pastes long release-note lines; `tests/test_workflows.py` pins both.
- A separate `.github/workflows/release-please.yml` runs on every push to `main`, driving automatic versioning/changelog/GitHub Releases from commit messages — see the commit-message rule under **Working Agreements** below and `CONTRIBUTING.md`. Release tags have no component prefix (`vX.Y.Z`, `include-component-in-tag: false`), and because tags/releases created with the default `GITHUB_TOKEN` do not trigger workflows, release-please.yml *calls* `push-images.yml` and `release-wheel.yml` (sdist + wheel attached to the Release) when it creates a release; `tests/test_workflows.py` pins this. Merge/release checklist for the lite branch: `docs/development/lite-release.md`.
- Environment variables can be configured via `.env` file (see `.env.example`).
- MongoDB uses a named volume `mongo-data` for persistence.
- The Python `redis` client is 8.x, which negotiates RESP3 by default; `tests/test_redis_integration.py` runs the repo's own client factories and ACL helpers (`ensure_worker_acl_user`/`delete_worker_acl_user`, including a worker connecting as its restricted ACL user) against a real `redis-server` (skipped if the binary is absent) and pins the return shapes the code unpacks (`bzpopmax`, `blpop`, pub/sub, hashes/sets/zsets). The rest of the suite uses fakes that cannot catch a client-behaviour change.
- Redis connection precedence: if both `REDIS_SENTINELS` and `REDIS_SENTINEL_MASTER` are set, scheduler/worker use Sentinel discovery; otherwise they use `REDIS_URL`.

## AI Features

*   **Magic Job Generator:** In the UI "New Job" form, use natural language to generate job JSON. Select between Gemini and OpenAI from the dropdown.
*   **AI Log Assistant:** In Run Logs, use AI helper actions for remediation, summary, error extraction, retry tuning, or custom questions. Select between Gemini and OpenAI.
*   **Duration Prediction:** `POST /ai/predict_duration` — historical median/mean/p90 runtime for a job, no LLM call.
*   **Run Diff Copilot:** In Run Logs, "Compare vs Last Success" (`POST /ai/diagnose_regression`) diffs the failed run's output against the job's last successful run plus its duration baseline, returning a structured cause/confidence/evidence/fix/transience verdict instead of analyzing one run in isolation.
*   **Investigate (not AI):** header button opening canned, LLM-free checks (`GET /investigations/`) — recently failed, running longer than usual, flaky, never succeeded, SLA misses, retry storms, dead-lettered (retries exhausted), queue starvation, offline workers, overdue schedules. No provider key required; complements the AI features above rather than replacing them.
*   **Configuration:** Ensure `GEMINI_API_KEY` and/or `OPENAI_API_KEY` are set in the Scheduler environment for the AI-backed features (not needed for Investigate).

## Git Source Execution

Jobs can now specify a git repository as a source.

```json
{
  "source": {
    "url": "https://github.com/user/repo.git",
    "ref": "main",
    "path": "scripts"
  },
  "executor": { "type": "shell", "script": "./run.sh" }
}
```

The worker will clone the repo to a temporary directory, switch to `path` (if provided), and execute the script within that context.

## Development Conventions

### Backend (Python)

*   **Location:** `scheduler/` and `worker/`
*   **Style:** Adheres to standard Python 3.13 practices. Type hints are encouraged. All datetime values use timezone-aware UTC (`datetime.now(timezone.utc)`).
*   **Linting:** Run `uv run ruff check .`; match existing 4-space indentation and type-hint style.
*   **Windows:** most of this code is written on Linux, and Windows CI (`.github/workflows/windows.yml`) is where that shows. Always pass `encoding=` to `open`, `read_text`/`write_text`, text-mode temp files and `subprocess` calls with `text=True` (Windows otherwise uses the ANSI code page); write script files as bytes with the line endings their interpreter expects; keep POSIX-only calls (`signal.SIGKILL`, `os.killpg`, `start_new_session`, `fcntl`, `/tmp`...) inside a platform branch with a Windows path next to it and mark the line `# portable-ok: <reason>` (`scripts/check_portability.py` runs in the lint job; CI also runs tests with `PYTHONWARNDEFAULTENCODING=1`, which `pytest.ini` turns into errors for our packages). A test that skips on Windows must be listed with a reason in `tests/windows_skips.txt`, or Windows CI fails. Lite tests scale every wait by `TIME_SCALE` (3x on Windows) in `tests/lite/conftest.py`; use `wait_for`, `scaled`, `hard_kill` and `pid_alive` there rather than fixed sleeps or `os.kill(pid, 0)` (which kills the process on Windows).

### Frontend (React)

*   **Location:** `ui/`
*   **Stack:** React 19, TypeScript, Vite 8, Ant Design 6 on Node 24 LTS (`ui/package.json` `engines`, CI `setup-node`, and the UI image all use 24; vitest, jsdom 30 and Cypress 16 need Node >= 22, and jsdom 30 needs >= 24.15 on the 24 line).
*   **Ant Design 6:** antd 6 supports React 19 itself, so no compatibility patch is needed; `src/__tests__/antdStaticMessage.test.tsx` checks that the static methods (`message.success(...)` etc., used throughout the UI) still render. To keep antd 5's look, `src/App.tsx` sets `tag={{ variant: "outlined" }}` on both `ConfigProvider`s and `src/styles.css` restores the 8px gap after each tag. Use antd 6 prop names (Space/Steps `orientation`, Alert `title`, Card `variant`, `styles.body`, Statistic `styles.content`, Drawer `size`, `destroyOnHidden`, Select `popupRender`); the old names still work but log deprecation warnings. Plain lists use `src/components/ItemList.tsx` (built on antd 6's `Listy`), not the deprecated `List`. jsdom lacks `ResizeObserver`, so `src/test/setup.ts` stubs it.
*   **Linting:** Standard Vite/React configurations.

## Known Gaps / Cleanup Targets

- Queue-based routing is not implemented; all dispatching is per worker/domain. If queues are needed, add scheduler-side selection rules and worker registration metadata accordingly.

## Working Agreements

- Commit after each meaningful change with a clear description of what changed and why. Keep commits small and scoped.
- **Commit messages must follow [Conventional Commits](https://www.conventionalcommits.org/)** — `<type>[optional scope]: <description>`, e.g. `fix: correct duration calc when a run has no start_ts` or `feat(worker): add heartbeat liveness file for Go workers`. This isn't just style: `.github/workflows/release-please.yml` parses these on every push to `main` to drive automatic version bumps (`pyproject.toml`, `ui/package.json`, `deploy/helm/hydra/Chart.yaml`), `CHANGELOG.md` generation, and GitHub Releases — a non-conventional commit is silently invisible to that pipeline (no version bump, no changelog line). Types that matter: `fix:` (patch), `feat:` (minor — this repo is pre-1.0 with `bump-minor-pre-major: true`), `fix!:`/`feat!:`/a `BREAKING CHANGE:` footer (major), `perf:` (patch); `docs:`/`chore:`/`refactor:`/`test:`/`build:`/`ci:` don't bump the version or show in the changelog. **This repo merges PRs with a merge commit (not squash)**, so each individual commit reaching `main` is scanned on its own — write every commit message as if it stands alone, not just the PR title. Full details and examples: [`CONTRIBUTING.md`](CONTRIBUTING.md).
- Use `git status`/`git diff` frequently before committing to keep the working tree clean and to avoid drifting config or lockfiles.
- When editing, align affinity/capability expectations across scheduler, worker, and UI to prevent drift between enforcement and presentation.
- Keep `AGENTS.md` current whenever architecture, APIs, auth behavior, deployment workflow, or operator-facing features change.
