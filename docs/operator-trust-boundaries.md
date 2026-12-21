# Operator trust boundaries

## Coordinated worker protocol upgrade

New Python and Go workers echo a scheduler-issued dispatch generation and the
assigned worker ID in every lifecycle and artifact event. The scheduler only
accepts events from that assignment and the matching Redis domain queue. This
rejects stale events after re-dispatch, including to the same worker ID. Older
workers do not send the new fields and are no longer eligible for dispatch.
Pause new work and verify worker inboxes, active runs, staged events and retry
queues are drained before updating the scheduler and worker pools together.
Existing not-yet-dispatched jobs can wait in the scheduler pending queue.
If a run cannot be drained, record and reconcile its outcome before retrying
it; do not assume an old, rejected completion means the job did no work.

A domain's legacy worker credential still permits access to worker queues
within that domain; this is not a distinct authenticated identity per worker.
Keep workers within one trust tier per domain. The generation binds events to
the assignment, but it is not a per-worker secret against other workers with
the same domain credential.

## Job identities

Jobs can execute code with the worker's privileges. Per-run source copies keep
normal jobs from overwriting a shared workspace but do not create a security
sandbox. Use separate OS identities and dedicated worker pools per trust tier,
restrict mounts and network access, and do not run untrusted jobs without a
separate sandboxed executor. Keep Lite on loopback on a trusted host.

The default child environment is now minimal. Authenticated proxy URLs are
dropped from automatic inheritance. For trusted jobs, explicitly list required
non-Hydra variables in WORKER_JOB_ENV_PASSTHROUGH, or select scrub mode to
preserve compatibility. The inherit mode is only for code already trusted with
all worker credentials. Neither mode enforces a filesystem or process boundary.

## Optional data export

Webhooks are off until the operator sets HYDRA_WEBHOOK_ALLOWED_ORIGINS to a
comma-separated list of exact scheme/host/port origins (for example,
https://notify.example.invalid). Only HTTP(S) on those origins is allowed.
Redirects and environment proxies are not used. Restrict DNS and network
egress for both workers and the control plane independently. Delivery is
bounded and best effort; payloads carry job/run identifiers, not stderr. A
failure or SLA alert is not a durable external-delivery guarantee.

SMTP alerts require certificate-verifying TLS and an explicit operator relay
allowlist in HYDRA_SMTP_ALLOWED_RELAYS, for example
smtp+starttls://mail.example.invalid:587 or smtps://mail.example.invalid:465.
Use a relay account limited to approved recipients and prevent untrusted jobs
from changing notification definitions.

Provider-based run-log analysis and regression diagnosis are off until
HYDRA_AI_ALLOW_LOG_EXPORT=true is explicitly set in the scheduler environment.
Enable it only after deciding what data those providers are allowed to receive.
The service bounds prompt sizes and concurrent provider calls, and removes
common credential forms, but cannot guarantee removal of sensitive content.
Use synthetic data for testing. Add per-tenant or upstream quotas where
providers are shared. Deterministic duration estimation does not export logs.

For Helm, use `outbound.webhookAllowedOrigins`, `outbound.smtpAllowedRelays`,
and `outbound.aiAllowLogExport`. The same explicit settings cover combined
and separated scheduler/orchestrator deployments.
