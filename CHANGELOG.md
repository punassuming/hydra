# Changelog

## [0.5.8](https://github.com/punassuming/hydra/compare/v0.5.7...v0.5.8) (2026-12-24)


### Upgrade notes

* **First release with container images since 0.5.3.** 0.5.4 to 0.5.7 published no images because the release's image scan blocked them (0.5.6 and 0.5.7 did publish their wheel and sdist). 0.5.8 is meant to publish all four images. Read the 0.5.4 upgrade notes below before upgrading images from 0.5.3: Kubernetes pods run as user 10001, each run gets its own workspace copy, the scheduler and workers are drained and upgraded together, and new installs default to MongoDB 7.0.50.

### Bug Fixes

* **Images:** every image now takes its base image's latest fixed system packages when it's built (this clears the busybox advisories that blocked 0.5.7's Go worker image). The scheduler and worker images also remove the system pip and setuptools after installing uv; nothing at runtime used them, and job virtualenvs still get pip from Python's bundled ensurepip ([#176](https://github.com/punassuming/hydra/pull/176))
* **Release:** a release scans all four images even if one fails, and image builds on main run the same scan, so findings show up before a release ([#176](https://github.com/punassuming/hydra/pull/176))

## [0.5.7](https://github.com/punassuming/hydra/compare/v0.5.6...v0.5.7) (2026-12-23)


### Upgrade notes

* **First release with container images since 0.5.3.** 0.5.6 published its wheel and sdist, but its images were held back by the release's image scan. 0.5.7 publishes all four images. Read the 0.5.4 upgrade notes below before upgrading images from 0.5.3: Kubernetes pods run as user 10001, each run gets its own workspace copy, the scheduler and workers are drained and upgraded together, and new installs default to MongoDB 7.0.50.

### Bug Fixes

* **Images:** the scheduler and worker images install pip 26.3.1, setuptools 84.2.1 and uv 0.14.0 in place of the base image's older pip and setuptools and uv 0.5.13, which carried known security advisories ([#175](https://github.com/punassuming/hydra/pull/175))
* **Release:** the image scan reads a docker-save copy of each image (it couldn't open the build's OCI archive), and it blocks on findings that have a fix but not on OS packages with no fixed version yet ([#173](https://github.com/punassuming/hydra/pull/173), [#175](https://github.com/punassuming/hydra/pull/175))

## [0.5.6](https://github.com/punassuming/hydra/compare/v0.5.5...v0.5.6) (2026-12-22)


### Upgrade notes

* **First published release since 0.5.3.** 0.5.4 and 0.5.5 were tagged but their wheel, sdist and container images were held back by the release's security checks. 0.5.6 carries everything in both; read the 0.5.4 upgrade notes below before upgrading from 0.5.3: Kubernetes pods run as user 10001, each run gets its own workspace copy, the scheduler and workers are drained and upgraded together, and new installs default to MongoDB 7.0.50.

### Bug Fixes

* **Go worker:** CI and the release's Go security check now use Go 1.26.12, which fixes the 30 Go standard library advisories that held back 0.5.5. Building still needs only Go 1.26.0, and the Go worker image builds with Go 1.27 ([#162](https://github.com/punassuming/hydra/pull/162))

## [0.5.5](https://github.com/punassuming/hydra/compare/v0.5.4...v0.5.5) (2026-12-22)


### Upgrade notes

* **0.5.4 was tagged but never published.** Its wheel, sdist and container images were held back by the release's dependency audit, so 0.5.5 is the first published release with everything in 0.5.4. Read the 0.5.4 upgrade notes below before upgrading from 0.5.3: Kubernetes pods run as user 10001, each run gets its own workspace copy, the scheduler and workers are drained and upgraded together, and new installs default to MongoDB 7.0.50.

### Bug Fixes

* **Dependencies:** anyio, certifi, dnspython, opentelemetry-api, pyasn1 and urllib3 move to versions without the 14 known security advisories that held back 0.5.4 ([#160](https://github.com/punassuming/hydra/pull/160))

## [0.5.4](https://github.com/punassuming/hydra/compare/v0.5.3...v0.5.4) (2026-12-21)


### Upgrade notes

* **Kubernetes jobs run as a non-root user.** The chart now runs the scheduler, orchestrator, workers and domain seed job as UID/GID 10001 with `runAsNonRoot`, no privilege escalation and all capabilities dropped, and mounts no service account token in Hydra's pods. Jobs run as that user too. A job that needs root, or a pool using `impersonate_user`, needs that pool's security context overridden (`podSecurityContext`, `containerSecurityContext`). The images also end with `USER 10001` ([#151](https://github.com/punassuming/hydra/pull/151))
* **Each run gets its own copy of a cached workspace.** Runs of one job no longer share files, and nothing a run writes reaches the next. For very large sources, `WORKER_WORKSPACE_ISOLATION=shared` keeps the old shared folder ([#150](https://github.com/punassuming/hydra/pull/150))
* **Drain workers and upgrade the scheduler and worker pools together.** Workers now key running work by run id, and worker events are tied to the run, worker and dispatch they belong to, so an old worker and a new scheduler (or the reverse) should not run side by side ([#150](https://github.com/punassuming/hydra/pull/150), [#158](https://github.com/punassuming/hydra/pull/158))
* **New deployments use MongoDB 7.0.50.** An existing MongoDB 6.0 volume is not upgraded for you: keep `MONGO_IMAGE_TAG` (Compose) or `mongodb.image.tag` (Helm) at the running version until you have a tested backup and rollback plan, then follow MongoDB's one-major-version upgrade steps. See the Compose and chart READMEs ([#158](https://github.com/punassuming/hydra/pull/158))

### Features

* Opt-in sandboxed jobs that run in rootless Podman (Linux) or Podman Machine (Windows), failing closed when the sandbox engine is missing. Existing jobs stay trusted, and native PowerShell and batch jobs stay trusted-only. Real Podman runs are not yet covered by CI; see `docs/operator-sandbox.md` ([#158](https://github.com/punassuming/hydra/pull/158))
* Lite can be inspected over MCP, read-only by default, with optional create, remove and reschedule proposals that need separate local approval ([#158](https://github.com/punassuming/hydra/pull/158))

### Bug Fixes

* **Security:** an edit that moves an HTTP job, an HTTP sensor or a git source to another host no longer fills the stored header or password back in; the edit asks for it again. Jobs no longer see the secrets Compose shares with workers through `.env` (AI keys, database passwords, other workers' tokens) ([#146](https://github.com/punassuming/hydra/pull/146))
* **Run events:** a run event whose handling fails is retried and, after `RUN_EVENT_MAX_ATTEMPTS` (default 10), kept on `run_events:<domain>:dead` and counted in `/metrics`, instead of being dropped. Events are handled oldest first and no longer expire. A scheduler stop between planning a schedule tick and queuing its run no longer loses the tick. Live events reach the UI from every scheduler process ([#148](https://github.com/punassuming/hydra/pull/148))
* **Lite:** a run's retry, dependents, alert and pipeline step are done again after a daemon stop or a failure (new migration `0004_run_followups`). Workers look past high-priority runs they can't take instead of stopping at the first 50. A stop before a scheduled pipeline's schedule moves on no longer loses the run ([#149](https://github.com/punassuming/hydra/pull/149))
* **Workers:** two runs of one job on one worker are tracked apart, and failover recovers both. Workers keep only the head and tail of each command's output in memory (`HYDRA_MAX_LOG_BYTES`; the full output still goes to the log stream), with output criteria checked on the full stream, in lite runs too, and never against the worker's own note about the cut. The Python worker no longer leaves a thread behind per command ([#150](https://github.com/punassuming/hydra/pull/150), [#156](https://github.com/punassuming/hydra/pull/156))
* **Lifecycle hardening:** worker completions and downstream scheduling recover after a service interruption; REST access, UI sessions, the worker environment and outgoing notifications are tightened; costly queries and worker output are bounded ([#158](https://github.com/punassuming/hydra/pull/158))
* **Failover:** a run whose worker is lost is retried on another worker again, and a run with a queued completion is no longer swept as never started ([#159](https://github.com/punassuming/hydra/pull/159))
* **CI:** the chart is installed on a kind cluster on every PR, retagging only Hydra's own images ([#151](https://github.com/punassuming/hydra/pull/151), [#159](https://github.com/punassuming/hydra/pull/159)); UI tests wait for toast teardown ([#157](https://github.com/punassuming/hydra/pull/157))

### Documentation

* Describe the UI's antd 6 setup in AGENTS.md ([#152](https://github.com/punassuming/hydra/pull/152)), and `WORKER_WORKSPACE_ISOLATION` in the README

## [0.5.3](https://github.com/punassuming/hydra/compare/v0.5.2...v0.5.3) (2026-12-20)


### Tests

* The release-gated acceptance suite's worker failover test now watches the newest run, so it can see the retried run succeed after a worker is killed. It had read the oldest run since 0.4.0 ([#142](https://github.com/punassuming/hydra/pull/142)). No change to Hydra itself in this release.

## [0.5.2](https://github.com/punassuming/hydra/compare/v0.5.1...v0.5.2) (2026-12-20)


### Behaviour change

* Jobs no longer see Hydra's own environment variables from the worker (such as `API_TOKEN` or `REDIS_URL`). Set `WORKER_JOB_ENV_PASSTHROUGH` to pass named ones through, or `WORKER_JOB_ENV=inherit` for all of them ([#141](https://github.com/punassuming/hydra/pull/141))

### Bug Fixes

* **api:** keep a job's domain fixed and its secrets masked everywhere ([e4c77af](https://github.com/punassuming/hydra/commit/e4c77af167f629532e1b0d4f2a42919ff7766532))
* **api:** validate HTTP jobs and refuse unenforced global locks ([05d0aad](https://github.com/punassuming/hydra/commit/05d0aad43db724ca0abf87779c66be8354bc4692))
* keep job domains fixed and secrets masked; accept HTTP jobs; make retry edits stick ([69df968](https://github.com/punassuming/hydra/commit/69df968b5907993d12456efe0f0c65f7ca94d37c))
* **lite:** keep a retried pipeline task from failing in a race ([261b34f](https://github.com/punassuming/hydra/commit/261b34fb456d598e680d6ccde179c98190df232c))
* **scheduler:** stop one unplaceable run from starving others of its priority ([1090f7f](https://github.com/punassuming/hydra/commit/1090f7f52e355f0a63d0e18e86db32a9631b56c0))
* stop one unplaceable run from starving others, and show when the UI can't reach the scheduler ([814b8ce](https://github.com/punassuming/hydra/commit/814b8ce9f06202e7ccf0e9467437ffd80484ba12))
* **ui:** make the two retry inputs one setting ([fb0eeb4](https://github.com/punassuming/hydra/commit/fb0eeb421bf575e44b48f9b4bb0025b6c26120f7))
* **ui:** say so when the scheduler can't be reached instead of showing zeros ([e8bf827](https://github.com/punassuming/hydra/commit/e8bf8278ce68c386f7b285195485dfebdaeb5f78))
* **worker:** keep git tokens out of checkouts, argv and run output ([ad11870](https://github.com/punassuming/hydra/commit/ad118705d3bb304eece76e2316b1293ae2e96d2e))
* **worker:** keep the worker's credentials and git tokens away from jobs ([c0d7692](https://github.com/punassuming/hydra/commit/c0d7692ae2cfcd50e11928d7ecb36c23c8b6722f))
* **worker:** stop jobs inheriting Hydra's own credentials ([2b56361](https://github.com/punassuming/hydra/commit/2b56361456f0d3aac087ae0940949722d9cecd99))

## [0.5.1](https://github.com/punassuming/hydra/compare/v0.5.0...v0.5.1) (2026-12-19)


### Bug Fixes

* **lite:** create a new data dir before registering the Windows service ([0058dc0](https://github.com/punassuming/hydra/commit/0058dc001102797517f9b434985fd448f1fb5c8b))
* **windows:** job text encoding, lite stop and service fixes, Windows CI workflow ([552f71f](https://github.com/punassuming/hydra/commit/552f71f22df6260a6b8b998997c2210ddf534054))
* **windows:** read job text as UTF-8, drain and clean up lite workers, quote service paths ([21bece5](https://github.com/punassuming/hydra/commit/21bece5088f4acfc6ed2b871691bfa6f6ec6cbcf))
* **windows:** read the OS code page without the UTF-8 mode warning and fix Windows test details ([3d6216f](https://github.com/punassuming/hydra/commit/3d6216fac68b8026e8274c37e086131add609855))

## [0.5.0](https://github.com/punassuming/hydra/compare/v0.4.1...v0.5.0) (2026-12-18)


### ⚠ BREAKING CHANGES

* **go-worker:** Go workers no longer run python or sql jobs or SQL sensors. Pools that relied on a Go worker for these need a Python worker; until one is online, such jobs stay pending.

### Features

* **go-worker:** leave python and SQL jobs to Python workers ([ea56eff](https://github.com/punassuming/hydra/commit/ea56eff0e68982d089834efab4133356a9d56951))


### Bug Fixes

* **scheduler:** always require a job's own executor type when matching workers ([8000b25](https://github.com/punassuming/hydra/commit/8000b25a1c496ff2be7faf867f07dc12a233b16f))

## [0.4.1](https://github.com/punassuming/hydra/compare/v0.4.0...v0.4.1) (2026-12-18)


### Bug Fixes

* **go-worker:** keep all output when log streaming is slow ([acdfd99](https://github.com/punassuming/hydra/commit/acdfd99943b942a66f9faa75ac29e77b3a0e5fdd))
* **go-worker:** keep all output when log streaming is slow ([6f07fc9](https://github.com/punassuming/hydra/commit/6f07fc9303c8ce786dc79aa34a9dfd20ead486da))
* **go-worker:** keep long output lines and stop promptly on timeout or kill ([3da1e60](https://github.com/punassuming/hydra/commit/3da1e60d55eb74f649626e8aa515d030872b0971))
* **go-worker:** long output lines, prompt timeout and kill, no retry after kill ([b0ea281](https://github.com/punassuming/hydra/commit/b0ea281cc82b500d2b10ccdf51864ec75a0999df))
* **go-worker:** stop retrying killed runs and dead-letter unreadable envelopes ([4bae356](https://github.com/punassuming/hydra/commit/4bae356207a86d18d358c96b46a70918b108895d))

## [0.4.0](https://github.com/punassuming/hydra/compare/v0.3.0...v0.4.0) (2026-12-17)


### ⚠ BREAKING CHANGES

* **scheduler:** the pending queue holds run ids and envelopes carry run_id (worker protocol 1.1). Upgrade the scheduler before the workers; old queue entries and backfill_queue items are adopted on first start. Scheduled runs now get HYDRA_SCHEDULED_TS/HYDRA_EXECUTION_DATE params, and a backfill of a cron job runs once per tick rather than once per day.
* **worker:** a job whose worker dies or is stopped mid-run is no longer rerun automatically unless it has max_retries set.

### Features

* **cli:** pipeline commands ([a8a8c91](https://github.com/punassuming/hydra/commit/a8a8c9136a971ccbc4139b4f6d986f13262e28ca))
* **helm:** datastore passwords, Redis append-only file and external datastores ([aa25f3e](https://github.com/punassuming/hydra/commit/aa25f3e2965db3e3c49292fd83a934cddfdd923d))
* **helm:** metrics token and ServiceMonitor, oauth2-proxy login, KEDA worker autoscaling ([8c40d7a](https://github.com/punassuming/hydra/commit/8c40d7a3049d76b114694cc61ffd5758bdd703e9))
* **lite:** pipelines on SQLite ([e3c8175](https://github.com/punassuming/hydra/commit/e3c8175af3033f7e7572dc5957d2792449b61ad7))
* **scheduler:** cap run output on the run document and keep the full log retrievable ([3769bc1](https://github.com/punassuming/hydra/commit/3769bc1d66976bb5e451c11062bb30767552057d))
* **scheduler:** elect one orchestrator through a Redis lease ([0fa54fa](https://github.com/punassuming/hydra/commit/0fa54fa004a6f0a1b175e835e82ff0fd4f74674e))
* **scheduler:** pipelines with fan-in, trigger rules, outputs and reruns ([e5de75a](https://github.com/punassuming/hydra/commit/e5de75a8044e682b2353ce092ed900ab5dd4d257))
* **scheduler:** prometheus metrics, KEDA queue numbers and the signed-in user on changes ([538247d](https://github.com/punassuming/hydra/commit/538247d939376c41e961d53e571b6e38e4525fff))
* **scheduler:** record runs at enqueue and dispatch by run id ([703daf1](https://github.com/punassuming/hydra/commit/703daf120fb6ca4ff1ac43ec6ef136f8590ffddb))
* **ui:** pipelines pages ([8f4a707](https://github.com/punassuming/hydra/commit/8f4a7076f1941bbf0b7178988634d9dc7552aae2))
* **worker:** drain workers on SIGTERM and let cut-off runs follow max_retries ([6a49425](https://github.com/punassuming/hydra/commit/6a49425ab47fef11a941d5b581a683ff0d49c642))


### Documentation

* metrics, sample Grafana dashboard, KEDA autoscaling and the login proxy ([7b543a7](https://github.com/punassuming/hydra/commit/7b543a7ce05393ed57750556a51f82a139cff354))
* pipelines guide, example pipeline and params reference ([437ada1](https://github.com/punassuming/hydra/commit/437ada16314c39c9e6663af06e1726faeac4c09d))

## [0.3.0](https://github.com/punassuming/hydra/compare/v0.2.0...v0.3.0) (2026-10-25)


### ⚠ BREAKING CHANGES

* **worker:** the Go worker no longer sets HYDRA_PARAM_<KEY>; scripts that read $HYDRA_PARAM_<KEY> must read $<KEY> instead.

### Features

* add browse page ([8ee885e](https://github.com/punassuming/hydra/commit/8ee885ee5ea2d6038cc08b51488357bf5f66379b))
* add cron scheduling and completion criteria ([486ca72](https://github.com/punassuming/hydra/commit/486ca72f210e401e972e2ca1ab522761791dd11f))
* add cursor pagination to history and worker-operations endpoints ([c9062d4](https://github.com/punassuming/hydra/commit/c9062d47537fccdb79e2dc715bee7dae63120b6d))
* add demo-mode-gated test/admin UI, fix a Helm chart env-merge bug ([fb4aed4](https://github.com/punassuming/hydra/commit/fb4aed404c54175382fe800d276f46354fbdfb07))
* add domain auth, admin UI, and sample job imports ([3c7d8eb](https://github.com/punassuming/hydra/commit/3c7d8ebd200fbf08e40876ac5d61c981fffea42f))
* add executor workflow and react ui ([546d821](https://github.com/punassuming/hydra/commit/546d8216aec45795e573ab5e948630ca3e93b06a))
* add grid/gantt/graph job views ([bc73b7e](https://github.com/punassuming/hydra/commit/bc73b7ec7d0961f45cf3bbd1b6b6a77ef8aa7c75))
* add history page and nav link ([2e7d499](https://github.com/punassuming/hydra/commit/2e7d49965d7ee3c005e38d5fe78dcff44cb5615c))
* add job detail routes and hydra branding ([6e7dc45](https://github.com/punassuming/hydra/commit/6e7dc45d3c6e3f2b5e5d716050e5bb575f633fc7))
* add job overview and log tails ([4be5325](https://github.com/punassuming/hydra/commit/4be532568728f33c65bc4297785637278b77fab4))
* add LICENSE, CI workflow, requirements.txt, and GitHub community health files ([a6d78e2](https://github.com/punassuming/hydra/commit/a6d78e20d74b9c7928cf8c11d1248dc0f062d295))
* add manual and adhoc job runs ([3ec16fe](https://github.com/punassuming/hydra/commit/3ec16fec1e4fc825a402d6128dd08bfb9f1f9778))
* add operator CLI and harden CI ([cc7cfd5](https://github.com/punassuming/hydra/commit/cc7cfd5c7afd3e4216a658f2fe73a0ab37aa50e2))
* add operator CLI and harden CI ([dce8531](https://github.com/punassuming/hydra/commit/dce853171cdf1e85ccf1b46e3fbe9813f8846557))
* add safe job lifecycle operator commands ([4610a87](https://github.com/punassuming/hydra/commit/4610a872c6626cd33a74bcdcc093e9cc15c7dfe1))
* add scripts/ci_local.py to run the GitHub Actions CI jobs locally ([f255ce9](https://github.com/punassuming/hydra/commit/f255ce9a20fc140b25e4d6167eccc8901ee40fb3))
* admin domain override, active domain banner, and worker detail tweaks ([691dca8](https://github.com/punassuming/hydra/commit/691dca8f9dac744fd126f748b9efa8256eaec560))
* **admin/ui:** domain delete, token switches, and active-domain import context ([661f566](https://github.com/punassuming/hydra/commit/661f56667c0ba32d03c0e08e9518450028514146))
* **admin:** add domain stats and token rotation ([740e736](https://github.com/punassuming/hydra/commit/740e7362cbb68d36d66427d58a85e58b83b75687))
* **admin:** allow deleting domains ([fd784d7](https://github.com/punassuming/hydra/commit/fd784d74f7512feec766788dd3f02953dea5ac48))
* **admin:** expose built-in job templates with stats and token rotation ([6fde845](https://github.com/punassuming/hydra/commit/6fde845f0756c92a74eb52d0b7b78bbb79ab2f2e))
* **admin:** template import to active domain, token per domain, and admin adjustments ([6160e9a](https://github.com/punassuming/hydra/commit/6160e9a49c5dea50d0b93e9d3a92f46b26c4b182))
* ant design ui refresh and cors fix ([a1d67e7](https://github.com/punassuming/hydra/commit/a1d67e7b1753751f42326b6ca6a0c1c673ee06b9))
* **cli:** add lite subcommands, loopback token fallback, and edition on /health ([f951326](https://github.com/punassuming/hydra/commit/f9513262acd72bddcb167a4ba8c01ef12c2e226f))
* **cli:** add stable exit codes for scripting ([76091a9](https://github.com/punassuming/hydra/commit/76091a90ab2c6ec9b1441e06668ed9824d99f698))
* **compose:** make the hardened deployment topology the standard docker-compose.yml ([b755643](https://github.com/punassuming/hydra/commit/b755643ff4080f7c51e29451bb71787da97e03d7))
* configurable python runtimes ([c265ca0](https://github.com/punassuming/hydra/commit/c265ca0f4b98340d6bb175bd97883cd05fbe6ba7))
* control-plane pipeline separation (HYDRA_MODE, OrchestratorManager, /health/orchestration) ([1f0d34f](https://github.com/punassuming/hydra/commit/1f0d34f205ed89cd8d5c2c41a7674b617987c9e5))
* control-plane pipeline separation (HYDRA_MODE, OrchestratorManager, orchestrator entrypoint, health endpoint) ([93db5ef](https://github.com/punassuming/hydra/commit/93db5ef2de9108530bd6f55df8ea455f32adddbf))
* expand worker metadata and affinity options ([c169cf9](https://github.com/punassuming/hydra/commit/c169cf9ef37d5f0f7eac1c8c7c3424dc116c862f))
* **helm:** add optional PodDisruptionBudget for single-pod components ([0bedd84](https://github.com/punassuming/hydra/commit/0bedd84d922f4a000c8999c3d3214208fa5efb9c))
* implement active domain context and refactor components to use it ([0711459](https://github.com/punassuming/hydra/commit/0711459796d26940215b7a1923259a678d120132))
* implement Phase 2 Lightweight Artifacts & XComs ([1dea37b](https://github.com/punassuming/hydra/commit/1dea37bbff5ed6dd3b9e3a6c647743d53d68bdff))
* improve operations visibility and worker timeline UX ([8100fd3](https://github.com/punassuming/hydra/commit/8100fd3daf6c8a5bde30d2fbc4a7677c2ec4e5c3))
* **lite:** accept sql and sensor jobs and honour bypass_concurrency ([a66725d](https://github.com/punassuming/hydra/commit/a66725dab29f132877f2229258b58bd431b2a86a))
* **lite:** add a read-only status page and hydra-ctl lite ui ([474879b](https://github.com/punassuming/hydra/commit/474879be5b542113051f3e218964a1896fb0eba4))
* **lite:** add daemon, main-compatible API, trigger loop and in-process worker ([cdc479e](https://github.com/punassuming/hydra/commit/cdc479e3bf708e15afb25948d0461e55a5550add))
* **lite:** add doctor, backup and versioned schema migrations ([93d4b7f](https://github.com/punassuming/hydra/commit/93d4b7f267ee61ad24b11170da122d93f3209e92))
* **lite:** add hydra_lite package skeleton, config and SQLite store ([d42169d](https://github.com/punassuming/hydra/commit/d42169d2556c85c1d0300fbe51d8954de32926cc))
* **lite:** add supervised subprocess workers over a loopback HTTP protocol ([5b2fd56](https://github.com/punassuming/hydra/commit/5b2fd563c462650601e03124fdaa8b2335265483))
* **lite:** add the Hydra lite edition (single-host scheduler) ([4f517c1](https://github.com/punassuming/hydra/commit/4f517c1a49a90bad525a9771e9fc08ea11d245e3))
* **lite:** install the daemon as a per-user service on Windows and Linux ([9dfc938](https://github.com/punassuming/hydra/commit/9dfc93809378df65f5e1e243c037880e63441cd2))
* **lite:** publish artifacts and trigger jobs from them ([6b0b65c](https://github.com/punassuming/hydra/commit/6b0b65c6367e737ca171c0ae5c35a993a8b16a37))
* Phase 2 — Lightweight Artifacts & XComs ([b415c4c](https://github.com/punassuming/hydra/commit/b415c4cf8c3cf0bc7fc2ca0bb8834654044a4ace))
* restructure ui with router and modal job builder ([fd6976a](https://github.com/punassuming/hydra/commit/fd6976ad2c5d436ef8df2263be2c92c350c64267))
* richer worker metadata and status page ([ae9406a](https://github.com/punassuming/hydra/commit/ae9406ac045d65f3d5a08df85140fe87e1bbbd9e))
* run-event ingestion hardening - idempotency, anomaly logging, crash-safe staging ([a1efbc5](https://github.com/punassuming/hydra/commit/a1efbc510195ee2db11e9a8c088de45c7ac5661b))
* run-event ingestion hardening — idempotency, anomaly logging, crash-safe staging ([6911f00](https://github.com/punassuming/hydra/commit/6911f00c54ccf6ae84b16800b2246fc5730ec475))
* **scheduler:** add exponential retry backoff + dead-letter investigation ([1b1c6ee](https://github.com/punassuming/hydra/commit/1b1c6ee961ddb40863af338bc4561d172396e3fb))
* **scheduler:** add jitter to scheduler-level retry backoff ([4ad5474](https://github.com/punassuming/hydra/commit/4ad5474d322d95c12e64b4004d4478cc8eb61279))
* **scheduler:** add queue_starvation, worker_offline, schedule_overdue checks ([0cb6550](https://github.com/punassuming/hydra/commit/0cb6550eda94ed2fb66f51b9884d433e1b2e7ccf))
* **scheduler:** flag workers whose protocol version differs ([90e378c](https://github.com/punassuming/hydra/commit/90e378cb099a767a520e022017d0f87c8c42a2d0))
* seed demo jobs for manual exploration, alongside the automated suite ([b5cba9f](https://github.com/punassuming/hydra/commit/b5cba9f031e16c42e806a24010a0df0bb9701774))
* share Hydra CLI client with OpenClaw integration ([80b8567](https://github.com/punassuming/hydra/commit/80b85679a5e9a9def5658dff17010445dc279046))
* standardize run-param naming and add a local CI runner (slice 3) ([aee5f34](https://github.com/punassuming/hydra/commit/aee5f34922a14408a3c0b8c0a50f0111c02c0230))
* Tier 2 slice 1 — retry backoff, worker resilience, CI/Helm/ops hardening, job-form tabs ([75c810e](https://github.com/punassuming/hydra/commit/75c810e1c218472be55a81208926d4fe7ac7b17c))
* tighten new job form ([36cad1e](https://github.com/punassuming/hydra/commit/36cad1e94e3e672a7f64bd049d39f4c1f69ff4f8))
* ui navigation and log modals ([1dae943](https://github.com/punassuming/hydra/commit/1dae9433669c1b1757304440ec147118c8fe05bc))
* **ui:** admin token shortcut for domain switch and active context in import ([55147f9](https://github.com/punassuming/hydra/commit/55147f9d2aabc202562c922a2ba95dc5008bcb65))
* **ui:** complete v2 design integration — CSS vars, lane timeline, theme colors ([9498a3f](https://github.com/punassuming/hydra/commit/9498a3fa0486f67b61c7d5b2628a48722cacf5fa))
* **ui:** implement v2 design system with dark mode and grid tab ([a684a52](https://github.com/punassuming/hydra/commit/a684a522a9ab24769a7f6f7f5329e3973cad59b2))
* **ui:** implement v2 design system with dark mode and grid tab ([3db98c6](https://github.com/punassuming/hydra/commit/3db98c67fc7c5f8cdee9a337add5aa82e66121d5))
* **ui:** per-domain tokens, admin switch options, and clearer domain context ([1dc3114](https://github.com/punassuming/hydra/commit/1dc31149e16d313335fa9bebbcd63195e720a974))
* **ui:** restructure job form into tabs, delete dead History.tsx ([c3c77b9](https://github.com/punassuming/hydra/commit/c3c77b928c72765d5c13a96d7cdc6ce4326915f3))
* **ui:** show domain token on create and import samples with target domain token ([ec4aa3a](https://github.com/punassuming/hydra/commit/ec4aa3a18620872b1e47a35824eab7db7cd78053))
* **ui:** show token status in domain selector ([2e1b9c3](https://github.com/punassuming/hydra/commit/2e1b9c3c5f951b5e3a5d2ee4a1c512fd62a069df))
* unify run inspection onto RunInspector, wire real infinite scroll ([b26b330](https://github.com/punassuming/hydra/commit/b26b3306c1ed79413b6809fee13f73c4fab9d3e8))


### Bug Fixes

* add history router and mongo defaults ([b9fb943](https://github.com/punassuming/hydra/commit/b9fb9434b47d7af6939a2b1efe139d0b7bb2b336))
* address PR [#58](https://github.com/punassuming/hydra/issues/58) review findings (acceptance gate, orchestrator PDB, BLPOP shutdown) ([b7208d3](https://github.com/punassuming/hydra/commit/b7208d3edc97125009531d34b3151ca0b241bd37))
* admin domain override and domain-aware job import ([327070b](https://github.com/punassuming/hydra/commit/327070bcc22ddffe468674367fe8c89a463bf259))
* align SQL capability with worker runtime ([a13894b](https://github.com/punassuming/hydra/commit/a13894b67e19067a125c5cefae9ddaa7d6510b9d))
* archive protected datastore files as root ([8377b45](https://github.com/punassuming/hydra/commit/8377b45a329338a49be1d85a18a92c67efe2cdcb))
* attach standalone worker compose files to the backend network ([be25b14](https://github.com/punassuming/hydra/commit/be25b14162bbea1fbbc5680a04cd2c1e6e62b1cd))
* close remaining post-Helm-migration gaps found in docs/AGENTS audit ([100c82d](https://github.com/punassuming/hydra/commit/100c82d025a52de7f6b30611fe7d1646f7673769))
* close the false-complete items from the backlog audit (slice 2) ([886fdd1](https://github.com/punassuming/hydra/commit/886fdd1e1e49f93c091bd6922681682f7e7e0be9))
* consolidation and cleanup ([71e5a3b](https://github.com/punassuming/hydra/commit/71e5a3bedff16f7628415936ff6832ef580c13fd))
* **containers:** use internal registry release ([7674e00](https://github.com/punassuming/hydra/commit/7674e005b5a9cb18789b8f1c6f9f442f99003bd5))
* copy services into package paths for docker ([8c3d8dd](https://github.com/punassuming/hydra/commit/8c3d8ddbea5a6de41085c21c65024edf304a88f3))
* default redis/mongo URLs for worker compose ([9d50c0f](https://github.com/punassuming/hydra/commit/9d50c0f61c40ecc2429430ec5282ad2ddae29ff6))
* **deploy:** resolve container names dynamically in verify scripts ([4f771d0](https://github.com/punassuming/hydra/commit/4f771d067b6c48be070da2512eedb88ba151fb8d))
* drop the personal registry default from the Helm chart and CI ([3fdc1c6](https://github.com/punassuming/hydra/commit/3fdc1c6aa71e459aaea37f8054abfe5de5af41d0))
* enhance domain filtering for admin users across API endpoints ([ea27eb0](https://github.com/punassuming/hydra/commit/ea27eb07c040399a27278b759cb49a501d162584))
* expose scheduler as package and allow cors ([8987224](https://github.com/punassuming/hydra/commit/8987224d38e22abeae688a7ec25d65da1be63fc5))
* **go-worker:** advertise batch only when cmd.exe actually runs ([1797b08](https://github.com/punassuming/hydra/commit/1797b084ec9c4e81b57936fe50355ff426798844))
* **go-worker:** recover from job panics, back off BLPOP reconnects ([14e5a16](https://github.com/punassuming/hydra/commit/14e5a161b48002af40d56fddc6ed1d17bc4ee3ae))
* **go-worker:** supervise background goroutines and drain jobs on SIGTERM ([0b870a2](https://github.com/punassuming/hydra/commit/0b870a29f586c89e198ed3f925b5f6dd39dd31d5))
* handle missing ts in orchestration heartbeat; improve default-mode test ([24ed701](https://github.com/punassuming/hydra/commit/24ed701e13479f20187689d81ec0fd0afa8cbfc8))
* **images:** publish from k3s branch ([48f5516](https://github.com/punassuming/hydra/commit/48f55162870ee60d8d84007ecdee0fecd017eeec))
* keep MongoDB on 6.0 to avoid breaking existing data volumes ([f5eb400](https://github.com/punassuming/hydra/commit/f5eb4003b010521162a9ad88ce8e27993bb4a233))
* **lite:** make schedule ticks atomic and reads non-blocking; add stress harness ([fb63536](https://github.com/punassuming/hydra/commit/fb63536c85d8aaff1145e27f43f6a86bd7028e21))
* **lite:** make the lock and tests behave on Windows and under pytest temp dirs ([2410bf0](https://github.com/punassuming/hydra/commit/2410bf087b4ef1e07638dbc9a72a095a47c9e4dc))
* **lite:** stop worker registration blocking on a DNS lookup ([e679bea](https://github.com/punassuming/hydra/commit/e679bea0e372cdfaaa753006910ac9c79dc58ce6))
* **lite:** write the lock holder's PID at the start of the lock file on Windows ([3365dae](https://github.com/punassuming/hydra/commit/3365dae8ee4b4ca12936b60946c1044423b10af4))
* make affinity optional in JobCreate so AI-generated jobs without affinity parse correctly ([276505b](https://github.com/punassuming/hydra/commit/276505b15ee879aeabe7b550bcc4b7c6f29a3d17))
* make the UI's document root writable before dropping to UID 101 ([c26a20b](https://github.com/punassuming/hydra/commit/c26a20bf11742152f39b30f04238f64b4f53f778))
* move job overview endpoint to avoid route clash ([103b62e](https://github.com/punassuming/hydra/commit/103b62ee0fe55e088c16bdb0db7f004626cda35d))
* normalize job run ids and user defaults ([ddd4346](https://github.com/punassuming/hydra/commit/ddd4346d0336ad91f90a7f724a1053cf14aa9023))
* normalize POSIX paths on Windows ([c24be0f](https://github.com/punassuming/hydra/commit/c24be0f1f84bdfd9291f1e77ffa9740f73345789))
* package scheduler and worker in docker images ([9e514b1](https://github.com/punassuming/hydra/commit/9e514b185d0a11167c8530c2a1a9ebcf682489be))
* preserve backup archive ownership for encryption ([1d1503c](https://github.com/punassuming/hydra/commit/1d1503c76cc6d2730710bb98ccd1ca00419d8f6e))
* preserve timeout lifecycle and retries ([ebb81b4](https://github.com/punassuming/hydra/commit/ebb81b43aeb86a72b4edf5290119ee9657877e0b))
* prevent audit export from silently dropping the --domain scope ([a22533e](https://github.com/punassuming/hydra/commit/a22533ef6bd9261288dd4262640c103c97461c4d))
* propagate the UI's new listening port (8080) to the Helm chart ([c8593a8](https://github.com/punassuming/hydra/commit/c8593a8382edff59a937680c0e63fea6ef85deaa))
* remove invalid {} fallback for affinity/completion in job clone ([d41a25c](https://github.com/punassuming/hydra/commit/d41a25cee2cae39ae83e65f001b054e736a64539))
* remove the OpenClaw integration and genericize deploy/compose/ naming ([86e1232](https://github.com/punassuming/hydra/commit/86e1232daba04f0a1501361e3d030f16fb1cd667))
* report aggregate workers in unauthenticated health ([53aef84](https://github.com/punassuming/hydra/commit/53aef84f39d4ba4327f0590939cb1ad10a97b238))
* resolve status page build issues ([81f58e9](https://github.com/punassuming/hydra/commit/81f58e91beac1fe51f1cf1e625a1d386d04b2354))
* resolve ui build errors ([5e638b6](https://github.com/punassuming/hydra/commit/5e638b6f1bbf94eb14502cec025f1623d702dc1d))
* resolve ui build errors ([5f3913f](https://github.com/punassuming/hydra/commit/5f3913fbbf4927b117ffc39d3ee920c24057f899))
* restore the log-stream Redis ACL channel dropped by the job-kill fix ([0666312](https://github.com/punassuming/hydra/commit/0666312e317d2558cabd2d224fd2bc2e56cb1da4))
* restore worker Redis ACL lifecycle permissions ([6631c55](https://github.com/punassuming/hydra/commit/6631c5570173572048cadfc61b895e2f6ad553de))
* retain LAN ingress with isolated worker backend ([952c3bc](https://github.com/punassuming/hydra/commit/952c3bcba84fc287975ca268216c9393a4859f6c))
* run packages from repo root in containers ([bed333e](https://github.com/punassuming/hydra/commit/bed333e999acbe5d8f5dabb33115a8cb528a0c05))
* run worker module entrypoint ([94350fc](https://github.com/punassuming/hydra/commit/94350fc3c8f642e6d2969df68d99a7a5ffc0bc1c))
* **scheduler:** audit-log every state-changing admin-token request ([c8ce074](https://github.com/punassuming/hydra/commit/c8ce07414d89d144f4da1cf6b882ff1c1b0b6cf7))
* **scheduler:** do not run a job with depends_on at creation ([2e8b0ff](https://github.com/punassuming/hydra/commit/2e8b0ff3b93d69f866079df49df381ee657ef01b))
* **scheduler:** evaluate cron schedules in schedule.timezone ([170dce9](https://github.com/punassuming/hydra/commit/170dce961cd0597dfacb38fc93b42e72899eda73))
* **scheduler:** honour misfire_policy and overlap_policy in the full edition ([849fa01](https://github.com/punassuming/hydra/commit/849fa012afc2c6ff8438b9019eac6854453fa273))
* **scheduler:** keep job priority when failing over a running job ([8db54e3](https://github.com/punassuming/hydra/commit/8db54e3d1140dc6e32204d771b475a06605f8dcf))
* **scheduler:** keep run params when requeueing unstarted envelopes ([7052f4c](https://github.com/punassuming/hydra/commit/7052f4ca2f451c6600703b86379194616a24280b))
* **scheduler:** make the timeout enforcement backstop actually fire ([a66d60a](https://github.com/punassuming/hydra/commit/a66d60a0777639489b1ba39f9f2fd3e616914475))
* **scheduler:** race-safe job version numbers and missing job_runs indexes ([c2bc585](https://github.com/punassuming/hydra/commit/c2bc58586a693163e9ffcc3f6d832095d13642c5))
* **scripts:** make ci_local handle Windows temp paths ([eb0dd87](https://github.com/punassuming/hydra/commit/eb0dd871f0783b5c6d11f3c9b451d2738b983c88))
* self-heal Redis worker ACLs after a Redis-only restart ([80d5a76](https://github.com/punassuming/hydra/commit/80d5a76cba0dc0720a53e22ea8d108e52f70c3c1))
* single source of truth for the worker/UI non-root UID/GID ([24e03a8](https://github.com/punassuming/hydra/commit/24e03a8fb68646b4d80394550a7c7c487f0497b8))
* stop misclassifying exit code 124 as a timeout ([4d6bbde](https://github.com/punassuming/hydra/commit/4d6bbdef066287a54ceb06affc4c6ff4258b447a))
* support direct live acceptance execution ([9a279d6](https://github.com/punassuming/hydra/commit/9a279d6fa7b1517e7bba09c7b40b1e58de9174a5))
* surface generated domain token and ignore local resume ([59f0186](https://github.com/punassuming/hydra/commit/59f018680575aa6b5aff58e5d8926a2d392e15ae))
* **ui:** add nginx SPA fallback for docker ([238dd06](https://github.com/punassuming/hydra/commit/238dd06b2401bfb5852231803fdad287ab5f2b9a))
* **ui:** configure SPA fallback in Vite for refresh-friendly routing ([5e698d9](https://github.com/punassuming/hydra/commit/5e698d96200183f9f79d43bc1bf72c44d7570351))
* **ui:** correct nginx SPA config quoting ([d99208e](https://github.com/punassuming/hydra/commit/d99208e16c7d3eff49c6ec7337b2aa802042e1be))
* **ui:** make run status and icon-only buttons accessible ([e173fb5](https://github.com/punassuming/hydra/commit/e173fb5c542a6043089f5a68198176df07ed927c))
* **ui:** receive live log chunks from the named SSE event ([e5d8261](https://github.com/punassuming/hydra/commit/e5d8261e7b77f0a6c11ba81d7fb9f67ca6dc450a))
* **ui:** use bundled nginx.conf for SPA fallback ([ac1c984](https://github.com/punassuming/hydra/commit/ac1c9848f522e6348c6cb2c2cd17255c2169b493))
* update script file permissions to ensure proper execution ([8620ad8](https://github.com/punassuming/hydra/commit/8620ad898f4c3db72250bda85c015000020f25e9))
* updating initial token check ([51c2505](https://github.com/punassuming/hydra/commit/51c2505461378d43bf2b7a8b9845ad669fbb11b3))
* use mongosh instead of the legacy mongo shell for mongo:6.0 ([fda45cc](https://github.com/punassuming/hydra/commit/fda45cc182908ce0e988f3efae723970178b95ad))
* use mounted domain token rotation route ([254b4e9](https://github.com/punassuming/hydra/commit/254b4e99ed6d75930b13f2a62121f2e0781961be))
* validate run param names and send CLI param values as strings ([6664aa2](https://github.com/punassuming/hydra/commit/6664aa28050ee27879b49734892aee7ac0e8028a))
* verify unpublished datastore ports correctly ([8ef0a34](https://github.com/punassuming/hydra/commit/8ef0a34adff5aab320c658ce9776062bd152be34))
* wait reliably for browser test UI ([92d16e6](https://github.com/punassuming/hydra/commit/92d16e6bb5df56e3f9a974211b125aea8b9d194e))
* **worker:** do not retry a run that was killed ([1a4e486](https://github.com/punassuming/hydra/commit/1a4e486b0d95f34b256307a794e6362810f76c7d))
* **worker:** inject run params under their raw key on both workers ([ee306ca](https://github.com/punassuming/hydra/commit/ee306caa9b4db8aefe526c5d2623482a09e6e407))
* **worker:** run SQL driver scripts under the interpreter that has SQLAlchemy ([9d3b585](https://github.com/punassuming/hydra/commit/9d3b585cd050a68c7fad2356ba22a0f8328acfb6))
* **workers:** keep table visible and allow admin fallback on SSE ([978f357](https://github.com/punassuming/hydra/commit/978f357be843c6b2a0698e3e2a63d66f40ddc1e3))


### Documentation

* add improved Mermaid architecture diagrams ([2f04d73](https://github.com/punassuming/hydra/commit/2f04d73e109fce78e3e3945a41945067cb48062d))
* add k8s deployment guidance ([8ddbcad](https://github.com/punassuming/hydra/commit/8ddbcad2b1cb7094ff3fbd822207a4ff8ff87ff1))
* add Mermaid architecture diagrams and revise documentation ([2e7f33a](https://github.com/punassuming/hydra/commit/2e7f33aada220b906ae162bfc69e4a9448a5ffae))
* add operator UI journey and browser CI ([5809c68](https://github.com/punassuming/hydra/commit/5809c68e045472fffec19d652269a682bd151484))
* add Windows Service (NSSM) option alongside Task Scheduler bootstrap ([717b5af](https://github.com/punassuming/hydra/commit/717b5af915f3ec46d82b42c914d15e787a0d1944))
* align pilot cutover runbook with canonical checkout ([fac7bd4](https://github.com/punassuming/hydra/commit/fac7bd4d2bd6fd2820106df5ec77c05501bbac2b))
* clarify workspace cache behavior ([be631bd](https://github.com/punassuming/hydra/commit/be631bd29a356d3d26a26426de17caf2300a58cb))
* document Conventional Commits requirement in AGENTS.md ([eab0efb](https://github.com/punassuming/hydra/commit/eab0efbae1e86f3abbd7d819fb5660ab1559fb84))
* document the job-param convention and the local CI runner ([772e7bf](https://github.com/punassuming/hydra/commit/772e7bf652dfca253993fba655bcddd68ba4a8af))
* fix stale spots in README and AGENTS accumulated across recent sessions ([5f6659b](https://github.com/punassuming/hydra/commit/5f6659bc92952b9ac4298335940b879c3e075e18))
* **lite:** add install guide and document service, doctor, backup and packaging ([e57dbcb](https://github.com/punassuming/hydra/commit/e57dbcbb88cfb2e2c90e4b83375b23b0a20f34ae))
* make harness rollback network-aware ([582c136](https://github.com/punassuming/hydra/commit/582c136904a4727de20ef768339f95af4b90c32e))
* record backup rollback and worker boundary evidence ([2789f54](https://github.com/punassuming/hydra/commit/2789f5431ea4b2ebaa455be7942fa1bd361fc7de))
* record datastore auth cutover evidence ([b94eb11](https://github.com/punassuming/hydra/commit/b94eb11494df022c191cf0a8980b9b25dec88992))
* record final harness acceptance evidence ([ba631cd](https://github.com/punassuming/hydra/commit/ba631cdfe0bcb67851cd1b845d8a541753fd4c1c))
* revise README with badges and first-class capability coverage ([9138929](https://github.com/punassuming/hydra/commit/913892986f725e3de58d160573f588af9acd4157))
* revise README with badges, feature matrix, and comprehensive capability sections ([19b6af3](https://github.com/punassuming/hydra/commit/19b6af3cb50d4cbd35f95171b4ded9a336421597))
* rewrite the harness runbook as a durable, host-agnostic guide ([5827d97](https://github.com/punassuming/hydra/commit/5827d97fd7a86077fb8cf732bc2fb332112b6270))
* update for Python 3.13, hydra-ctl CLI, and security hardening ([e79381a](https://github.com/punassuming/hydra/commit/e79381a60fee29fea9f333c75fd5ec72c8c8c45d))
* update for Python 3.13, hydra-ctl CLI, and security hardening ([233d8f2](https://github.com/punassuming/hydra/commit/233d8f289311347976ac7e179f1e25d5269e3f33))

## [0.2.0](https://github.com/punassuming/hydra/compare/hydra-v0.1.0...hydra-v0.2.0) (2026-09-07)


### Features

* add browse page ([8ee885e](https://github.com/punassuming/hydra/commit/8ee885ee5ea2d6038cc08b51488357bf5f66379b))
* add cron scheduling and completion criteria ([486ca72](https://github.com/punassuming/hydra/commit/486ca72f210e401e972e2ca1ab522761791dd11f))
* add cursor pagination to history and worker-operations endpoints ([c9062d4](https://github.com/punassuming/hydra/commit/c9062d47537fccdb79e2dc715bee7dae63120b6d))
* add demo-mode-gated test/admin UI, fix a Helm chart env-merge bug ([fb4aed4](https://github.com/punassuming/hydra/commit/fb4aed404c54175382fe800d276f46354fbdfb07))
* add domain auth, admin UI, and sample job imports ([3c7d8eb](https://github.com/punassuming/hydra/commit/3c7d8ebd200fbf08e40876ac5d61c981fffea42f))
* add executor workflow and react ui ([546d821](https://github.com/punassuming/hydra/commit/546d8216aec45795e573ab5e948630ca3e93b06a))
* add grid/gantt/graph job views ([bc73b7e](https://github.com/punassuming/hydra/commit/bc73b7ec7d0961f45cf3bbd1b6b6a77ef8aa7c75))
* add history page and nav link ([2e7d499](https://github.com/punassuming/hydra/commit/2e7d49965d7ee3c005e38d5fe78dcff44cb5615c))
* add job detail routes and hydra branding ([6e7dc45](https://github.com/punassuming/hydra/commit/6e7dc45d3c6e3f2b5e5d716050e5bb575f633fc7))
* add job overview and log tails ([4be5325](https://github.com/punassuming/hydra/commit/4be532568728f33c65bc4297785637278b77fab4))
* add LICENSE, CI workflow, requirements.txt, and GitHub community health files ([a6d78e2](https://github.com/punassuming/hydra/commit/a6d78e20d74b9c7928cf8c11d1248dc0f062d295))
* add manual and adhoc job runs ([3ec16fe](https://github.com/punassuming/hydra/commit/3ec16fec1e4fc825a402d6128dd08bfb9f1f9778))
* add operator CLI and harden CI ([cc7cfd5](https://github.com/punassuming/hydra/commit/cc7cfd5c7afd3e4216a658f2fe73a0ab37aa50e2))
* add operator CLI and harden CI ([dce8531](https://github.com/punassuming/hydra/commit/dce853171cdf1e85ccf1b46e3fbe9813f8846557))
* add safe job lifecycle operator commands ([4610a87](https://github.com/punassuming/hydra/commit/4610a872c6626cd33a74bcdcc093e9cc15c7dfe1))
* admin domain override, active domain banner, and worker detail tweaks ([691dca8](https://github.com/punassuming/hydra/commit/691dca8f9dac744fd126f748b9efa8256eaec560))
* **admin/ui:** domain delete, token switches, and active-domain import context ([661f566](https://github.com/punassuming/hydra/commit/661f56667c0ba32d03c0e08e9518450028514146))
* **admin:** add domain stats and token rotation ([740e736](https://github.com/punassuming/hydra/commit/740e7362cbb68d36d66427d58a85e58b83b75687))
* **admin:** allow deleting domains ([fd784d7](https://github.com/punassuming/hydra/commit/fd784d74f7512feec766788dd3f02953dea5ac48))
* **admin:** expose built-in job templates with stats and token rotation ([6fde845](https://github.com/punassuming/hydra/commit/6fde845f0756c92a74eb52d0b7b78bbb79ab2f2e))
* **admin:** template import to active domain, token per domain, and admin adjustments ([6160e9a](https://github.com/punassuming/hydra/commit/6160e9a49c5dea50d0b93e9d3a92f46b26c4b182))
* ant design ui refresh and cors fix ([a1d67e7](https://github.com/punassuming/hydra/commit/a1d67e7b1753751f42326b6ca6a0c1c673ee06b9))
* **compose:** make the hardened deployment topology the standard docker-compose.yml ([b755643](https://github.com/punassuming/hydra/commit/b755643ff4080f7c51e29451bb71787da97e03d7))
* configurable python runtimes ([c265ca0](https://github.com/punassuming/hydra/commit/c265ca0f4b98340d6bb175bd97883cd05fbe6ba7))
* control-plane pipeline separation (HYDRA_MODE, OrchestratorManager, /health/orchestration) ([1f0d34f](https://github.com/punassuming/hydra/commit/1f0d34f205ed89cd8d5c2c41a7674b617987c9e5))
* control-plane pipeline separation (HYDRA_MODE, OrchestratorManager, orchestrator entrypoint, health endpoint) ([93db5ef](https://github.com/punassuming/hydra/commit/93db5ef2de9108530bd6f55df8ea455f32adddbf))
* expand worker metadata and affinity options ([c169cf9](https://github.com/punassuming/hydra/commit/c169cf9ef37d5f0f7eac1c8c7c3424dc116c862f))
* implement active domain context and refactor components to use it ([0711459](https://github.com/punassuming/hydra/commit/0711459796d26940215b7a1923259a678d120132))
* implement Phase 2 Lightweight Artifacts & XComs ([1dea37b](https://github.com/punassuming/hydra/commit/1dea37bbff5ed6dd3b9e3a6c647743d53d68bdff))
* improve operations visibility and worker timeline UX ([8100fd3](https://github.com/punassuming/hydra/commit/8100fd3daf6c8a5bde30d2fbc4a7677c2ec4e5c3))
* Phase 2 — Lightweight Artifacts & XComs ([b415c4c](https://github.com/punassuming/hydra/commit/b415c4cf8c3cf0bc7fc2ca0bb8834654044a4ace))
* restructure ui with router and modal job builder ([fd6976a](https://github.com/punassuming/hydra/commit/fd6976ad2c5d436ef8df2263be2c92c350c64267))
* richer worker metadata and status page ([ae9406a](https://github.com/punassuming/hydra/commit/ae9406ac045d65f3d5a08df85140fe87e1bbbd9e))
* run-event ingestion hardening - idempotency, anomaly logging, crash-safe staging ([a1efbc5](https://github.com/punassuming/hydra/commit/a1efbc510195ee2db11e9a8c088de45c7ac5661b))
* run-event ingestion hardening — idempotency, anomaly logging, crash-safe staging ([6911f00](https://github.com/punassuming/hydra/commit/6911f00c54ccf6ae84b16800b2246fc5730ec475))
* seed demo jobs for manual exploration, alongside the automated suite ([b5cba9f](https://github.com/punassuming/hydra/commit/b5cba9f031e16c42e806a24010a0df0bb9701774))
* share Hydra CLI client with OpenClaw integration ([80b8567](https://github.com/punassuming/hydra/commit/80b85679a5e9a9def5658dff17010445dc279046))
* tighten new job form ([36cad1e](https://github.com/punassuming/hydra/commit/36cad1e94e3e672a7f64bd049d39f4c1f69ff4f8))
* ui navigation and log modals ([1dae943](https://github.com/punassuming/hydra/commit/1dae9433669c1b1757304440ec147118c8fe05bc))
* **ui:** admin token shortcut for domain switch and active context in import ([55147f9](https://github.com/punassuming/hydra/commit/55147f9d2aabc202562c922a2ba95dc5008bcb65))
* **ui:** complete v2 design integration — CSS vars, lane timeline, theme colors ([9498a3f](https://github.com/punassuming/hydra/commit/9498a3fa0486f67b61c7d5b2628a48722cacf5fa))
* **ui:** implement v2 design system with dark mode and grid tab ([a684a52](https://github.com/punassuming/hydra/commit/a684a522a9ab24769a7f6f7f5329e3973cad59b2))
* **ui:** implement v2 design system with dark mode and grid tab ([3db98c6](https://github.com/punassuming/hydra/commit/3db98c67fc7c5f8cdee9a337add5aa82e66121d5))
* **ui:** per-domain tokens, admin switch options, and clearer domain context ([1dc3114](https://github.com/punassuming/hydra/commit/1dc31149e16d313335fa9bebbcd63195e720a974))
* **ui:** show domain token on create and import samples with target domain token ([ec4aa3a](https://github.com/punassuming/hydra/commit/ec4aa3a18620872b1e47a35824eab7db7cd78053))
* **ui:** show token status in domain selector ([2e1b9c3](https://github.com/punassuming/hydra/commit/2e1b9c3c5f951b5e3a5d2ee4a1c512fd62a069df))
* unify run inspection onto RunInspector, wire real infinite scroll ([b26b330](https://github.com/punassuming/hydra/commit/b26b3306c1ed79413b6809fee13f73c4fab9d3e8))


### Bug Fixes

* add history router and mongo defaults ([b9fb943](https://github.com/punassuming/hydra/commit/b9fb9434b47d7af6939a2b1efe139d0b7bb2b336))
* admin domain override and domain-aware job import ([327070b](https://github.com/punassuming/hydra/commit/327070bcc22ddffe468674367fe8c89a463bf259))
* align SQL capability with worker runtime ([a13894b](https://github.com/punassuming/hydra/commit/a13894b67e19067a125c5cefae9ddaa7d6510b9d))
* archive protected datastore files as root ([8377b45](https://github.com/punassuming/hydra/commit/8377b45a329338a49be1d85a18a92c67efe2cdcb))
* attach standalone worker compose files to the backend network ([be25b14](https://github.com/punassuming/hydra/commit/be25b14162bbea1fbbc5680a04cd2c1e6e62b1cd))
* close remaining post-Helm-migration gaps found in docs/AGENTS audit ([100c82d](https://github.com/punassuming/hydra/commit/100c82d025a52de7f6b30611fe7d1646f7673769))
* consolidation and cleanup ([71e5a3b](https://github.com/punassuming/hydra/commit/71e5a3bedff16f7628415936ff6832ef580c13fd))
* **containers:** use internal registry release ([7674e00](https://github.com/punassuming/hydra/commit/7674e005b5a9cb18789b8f1c6f9f442f99003bd5))
* copy services into package paths for docker ([8c3d8dd](https://github.com/punassuming/hydra/commit/8c3d8ddbea5a6de41085c21c65024edf304a88f3))
* default redis/mongo URLs for worker compose ([9d50c0f](https://github.com/punassuming/hydra/commit/9d50c0f61c40ecc2429430ec5282ad2ddae29ff6))
* drop the personal registry default from the Helm chart and CI ([3fdc1c6](https://github.com/punassuming/hydra/commit/3fdc1c6aa71e459aaea37f8054abfe5de5af41d0))
* enhance domain filtering for admin users across API endpoints ([ea27eb0](https://github.com/punassuming/hydra/commit/ea27eb07c040399a27278b759cb49a501d162584))
* expose scheduler as package and allow cors ([8987224](https://github.com/punassuming/hydra/commit/8987224d38e22abeae688a7ec25d65da1be63fc5))
* handle missing ts in orchestration heartbeat; improve default-mode test ([24ed701](https://github.com/punassuming/hydra/commit/24ed701e13479f20187689d81ec0fd0afa8cbfc8))
* **images:** publish from k3s branch ([48f5516](https://github.com/punassuming/hydra/commit/48f55162870ee60d8d84007ecdee0fecd017eeec))
* keep MongoDB on 6.0 to avoid breaking existing data volumes ([f5eb400](https://github.com/punassuming/hydra/commit/f5eb4003b010521162a9ad88ce8e27993bb4a233))
* make affinity optional in JobCreate so AI-generated jobs without affinity parse correctly ([276505b](https://github.com/punassuming/hydra/commit/276505b15ee879aeabe7b550bcc4b7c6f29a3d17))
* make the UI's document root writable before dropping to UID 101 ([c26a20b](https://github.com/punassuming/hydra/commit/c26a20bf11742152f39b30f04238f64b4f53f778))
* move job overview endpoint to avoid route clash ([103b62e](https://github.com/punassuming/hydra/commit/103b62ee0fe55e088c16bdb0db7f004626cda35d))
* normalize job run ids and user defaults ([ddd4346](https://github.com/punassuming/hydra/commit/ddd4346d0336ad91f90a7f724a1053cf14aa9023))
* normalize POSIX paths on Windows ([c24be0f](https://github.com/punassuming/hydra/commit/c24be0f1f84bdfd9291f1e77ffa9740f73345789))
* package scheduler and worker in docker images ([9e514b1](https://github.com/punassuming/hydra/commit/9e514b185d0a11167c8530c2a1a9ebcf682489be))
* preserve backup archive ownership for encryption ([1d1503c](https://github.com/punassuming/hydra/commit/1d1503c76cc6d2730710bb98ccd1ca00419d8f6e))
* preserve timeout lifecycle and retries ([ebb81b4](https://github.com/punassuming/hydra/commit/ebb81b43aeb86a72b4edf5290119ee9657877e0b))
* prevent audit export from silently dropping the --domain scope ([a22533e](https://github.com/punassuming/hydra/commit/a22533ef6bd9261288dd4262640c103c97461c4d))
* propagate the UI's new listening port (8080) to the Helm chart ([c8593a8](https://github.com/punassuming/hydra/commit/c8593a8382edff59a937680c0e63fea6ef85deaa))
* remove invalid {} fallback for affinity/completion in job clone ([d41a25c](https://github.com/punassuming/hydra/commit/d41a25cee2cae39ae83e65f001b054e736a64539))
* remove the OpenClaw integration and genericize deploy/compose/ naming ([86e1232](https://github.com/punassuming/hydra/commit/86e1232daba04f0a1501361e3d030f16fb1cd667))
* report aggregate workers in unauthenticated health ([53aef84](https://github.com/punassuming/hydra/commit/53aef84f39d4ba4327f0590939cb1ad10a97b238))
* resolve status page build issues ([81f58e9](https://github.com/punassuming/hydra/commit/81f58e91beac1fe51f1cf1e625a1d386d04b2354))
* resolve ui build errors ([5e638b6](https://github.com/punassuming/hydra/commit/5e638b6f1bbf94eb14502cec025f1623d702dc1d))
* resolve ui build errors ([5f3913f](https://github.com/punassuming/hydra/commit/5f3913fbbf4927b117ffc39d3ee920c24057f899))
* restore the log-stream Redis ACL channel dropped by the job-kill fix ([0666312](https://github.com/punassuming/hydra/commit/0666312e317d2558cabd2d224fd2bc2e56cb1da4))
* restore worker Redis ACL lifecycle permissions ([6631c55](https://github.com/punassuming/hydra/commit/6631c5570173572048cadfc61b895e2f6ad553de))
* retain LAN ingress with isolated worker backend ([952c3bc](https://github.com/punassuming/hydra/commit/952c3bcba84fc287975ca268216c9393a4859f6c))
* run packages from repo root in containers ([bed333e](https://github.com/punassuming/hydra/commit/bed333e999acbe5d8f5dabb33115a8cb528a0c05))
* run worker module entrypoint ([94350fc](https://github.com/punassuming/hydra/commit/94350fc3c8f642e6d2969df68d99a7a5ffc0bc1c))
* self-heal Redis worker ACLs after a Redis-only restart ([80d5a76](https://github.com/punassuming/hydra/commit/80d5a76cba0dc0720a53e22ea8d108e52f70c3c1))
* single source of truth for the worker/UI non-root UID/GID ([24e03a8](https://github.com/punassuming/hydra/commit/24e03a8fb68646b4d80394550a7c7c487f0497b8))
* stop misclassifying exit code 124 as a timeout ([4d6bbde](https://github.com/punassuming/hydra/commit/4d6bbdef066287a54ceb06affc4c6ff4258b447a))
* support direct live acceptance execution ([9a279d6](https://github.com/punassuming/hydra/commit/9a279d6fa7b1517e7bba09c7b40b1e58de9174a5))
* surface generated domain token and ignore local resume ([59f0186](https://github.com/punassuming/hydra/commit/59f018680575aa6b5aff58e5d8926a2d392e15ae))
* **ui:** add nginx SPA fallback for docker ([238dd06](https://github.com/punassuming/hydra/commit/238dd06b2401bfb5852231803fdad287ab5f2b9a))
* **ui:** configure SPA fallback in Vite for refresh-friendly routing ([5e698d9](https://github.com/punassuming/hydra/commit/5e698d96200183f9f79d43bc1bf72c44d7570351))
* **ui:** correct nginx SPA config quoting ([d99208e](https://github.com/punassuming/hydra/commit/d99208e16c7d3eff49c6ec7337b2aa802042e1be))
* **ui:** use bundled nginx.conf for SPA fallback ([ac1c984](https://github.com/punassuming/hydra/commit/ac1c9848f522e6348c6cb2c2cd17255c2169b493))
* update script file permissions to ensure proper execution ([8620ad8](https://github.com/punassuming/hydra/commit/8620ad898f4c3db72250bda85c015000020f25e9))
* updating initial token check ([51c2505](https://github.com/punassuming/hydra/commit/51c2505461378d43bf2b7a8b9845ad669fbb11b3))
* use mongosh instead of the legacy mongo shell for mongo:6.0 ([fda45cc](https://github.com/punassuming/hydra/commit/fda45cc182908ce0e988f3efae723970178b95ad))
* use mounted domain token rotation route ([254b4e9](https://github.com/punassuming/hydra/commit/254b4e99ed6d75930b13f2a62121f2e0781961be))
* verify unpublished datastore ports correctly ([8ef0a34](https://github.com/punassuming/hydra/commit/8ef0a34adff5aab320c658ce9776062bd152be34))
* wait reliably for browser test UI ([92d16e6](https://github.com/punassuming/hydra/commit/92d16e6bb5df56e3f9a974211b125aea8b9d194e))
* **workers:** keep table visible and allow admin fallback on SSE ([978f357](https://github.com/punassuming/hydra/commit/978f357be843c6b2a0698e3e2a63d66f40ddc1e3))


### Documentation

* add improved Mermaid architecture diagrams ([2f04d73](https://github.com/punassuming/hydra/commit/2f04d73e109fce78e3e3945a41945067cb48062d))
* add k8s deployment guidance ([8ddbcad](https://github.com/punassuming/hydra/commit/8ddbcad2b1cb7094ff3fbd822207a4ff8ff87ff1))
* add Mermaid architecture diagrams and revise documentation ([2e7f33a](https://github.com/punassuming/hydra/commit/2e7f33aada220b906ae162bfc69e4a9448a5ffae))
* add operator UI journey and browser CI ([5809c68](https://github.com/punassuming/hydra/commit/5809c68e045472fffec19d652269a682bd151484))
* add Windows Service (NSSM) option alongside Task Scheduler bootstrap ([717b5af](https://github.com/punassuming/hydra/commit/717b5af915f3ec46d82b42c914d15e787a0d1944))
* align pilot cutover runbook with canonical checkout ([fac7bd4](https://github.com/punassuming/hydra/commit/fac7bd4d2bd6fd2820106df5ec77c05501bbac2b))
* clarify workspace cache behavior ([be631bd](https://github.com/punassuming/hydra/commit/be631bd29a356d3d26a26426de17caf2300a58cb))
* document Conventional Commits requirement in AGENTS.md ([eab0efb](https://github.com/punassuming/hydra/commit/eab0efbae1e86f3abbd7d819fb5660ab1559fb84))
* fix stale spots in README and AGENTS accumulated across recent sessions ([5f6659b](https://github.com/punassuming/hydra/commit/5f6659bc92952b9ac4298335940b879c3e075e18))
* make harness rollback network-aware ([582c136](https://github.com/punassuming/hydra/commit/582c136904a4727de20ef768339f95af4b90c32e))
* record backup rollback and worker boundary evidence ([2789f54](https://github.com/punassuming/hydra/commit/2789f5431ea4b2ebaa455be7942fa1bd361fc7de))
* record datastore auth cutover evidence ([b94eb11](https://github.com/punassuming/hydra/commit/b94eb11494df022c191cf0a8980b9b25dec88992))
* record final harness acceptance evidence ([ba631cd](https://github.com/punassuming/hydra/commit/ba631cdfe0bcb67851cd1b845d8a541753fd4c1c))
* revise README with badges and first-class capability coverage ([9138929](https://github.com/punassuming/hydra/commit/913892986f725e3de58d160573f588af9acd4157))
* revise README with badges, feature matrix, and comprehensive capability sections ([19b6af3](https://github.com/punassuming/hydra/commit/19b6af3cb50d4cbd35f95171b4ded9a336421597))
* rewrite the harness runbook as a durable, host-agnostic guide ([5827d97](https://github.com/punassuming/hydra/commit/5827d97fd7a86077fb8cf732bc2fb332112b6270))
* update for Python 3.13, hydra-ctl CLI, and security hardening ([e79381a](https://github.com/punassuming/hydra/commit/e79381a60fee29fea9f333c75fd5ec72c8c8c45d))
* update for Python 3.13, hydra-ctl CLI, and security hardening ([233d8f2](https://github.com/punassuming/hydra/commit/233d8f289311347976ac7e179f1e25d5269e3f33))
