# Optional scoped REST credentials (distributed Hydra only)

The admin token and existing domain token are still privileged. A domain token can author and run executable jobs
within its domain, so don't give it to a read-only integration. Instead, provision an optional scheduler config
file and set `HYDRA_SCOPED_PRINCIPALS_FILE` to its mounted path. Every API replica must read the same configuration
at startup; a missing or malformed configured file prevents startup. For Compose, supply a read-only file mount and
the environment variable through a deployment override. For Kubernetes, mount an operator-managed Secret
as a read-only file on the scheduler API pods. Never mount it on workers. Atomically replace the file and roll the
API replicas to change or revoke a principal. Expiry enforcement doesn't require a restart.

Give each caller a unique, independently generated bearer token with at least 32 random bytes. Store only the
lowercase hex SHA-256 digest of the bearer text in the scheduler file. Deliver the actual bearer through your
secrets manager, not a query string, commit, or shared job log. Protect the file and its containing mount against
writes by the scheduler/worker identities. Prefer HTTPS; review your proxy's header handling and audit retention.

```json
{
  "principals": [
    {
      "name": "observer-1",
      "domain": "prod",
      "role": "observer",
      "token_sha256": "replace-with-the-digest-of-a-new-unique-random-token",
      "expires_at": "2027-01-01T00:00:00Z"
    },
    {
      "name": "release-workflow",
      "domain": "prod",
      "role": "trigger",
      "token_sha256": "replace-with-a-different-token-digest",
      "expires_at": "2027-01-01T00:00:00Z",
      "job_ids": ["replace-with-the-exact-reviewed-job-id"]
    }
  ]
}
```

The placeholders must be replaced; they are not valid digests. Send `Authorization: Bearer …` (or `X-API-Key`)
and the matching `X-Domain` on requests. All other protected routes reject these credentials, including job
definition reads, logs, raw parameters, credentials and administration. Public health probes remain public.
The authenticated principal is logged separately from the proxy's human attribution. Tokens should never be reused
across a scoped principal, the legacy domain API, metrics, and admin.

| Role | Routes and limits |
| --- | --- |
| `observer` | `GET /ops/runs?limit=10` (maximum 50), `GET /ops/runs/{run_id}`, `GET /ops/queue`. No command, logs, or parameters. |
| `trigger` | `POST /ops/jobs/{job_id}/run`, allowlisted IDs only, empty body, required UUID `Idempotency-Key`, 30 new launch attempts per wall-clock minute per principal. Poll via a separate observer credential. |

A repeated launch with the same principal, job and idempotency key returns the same run ID while the original run
remains in history. **Don't rely on deduplication after retention has pruned the original run.** An enabled trigger
principal authorizes launching the *currently configured* job for an allowlisted ID. An author can edit that job
without changing its ID: this policy doesn't pin a revision and is not a human-approval mechanism. Use trigger
credentials only for jobs under trusted change control, and disable them until reviewed. The Lite MCP sidecar
does not use this policy or inherit launch rights.
