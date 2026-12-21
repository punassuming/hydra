# MCP for Hydra Lite

The optional MCP sidecar exposes run and queue metadata to a **local** MCP client. It does not replace the Lite REST
API or start a scheduler. The default server is read-only. With explicit opt-in, an agent can prepare a job change,
but only a separate local operator CLI can apply it after interactive review. Run the adapter as the same trusted
local user as the Lite daemon, and keep the daemon on loopback.

## Install and start

From a Hydra checkout:

```sh
uv tool install '.[mcp]'
hydra-ctl lite daemon start
hydra-ctl lite daemon status
```

Use the same `[mcp]` extra when installing a wheel directly. The lean Lite installation does not pull in the MCP SDK.
Configure your client to launch `hydra-lite-mcp` as a **stdio** server. If it cannot find the executable on its PATH,
use the full path printed by your tool installer.

For Codex CLI, for example:

```sh
codex mcp add hydra-lite -- hydra-lite-mcp
```

If your daemon was started with a custom path or port, add the same options to the server's command:

```sh
codex mcp add hydra-lite -- hydra-lite-mcp --port 8010 --data-dir /path/to/hydra-data
```

The sidecar resolves the port, data directory, and token file from the same Lite configuration and `HYDRA_*`
environment settings as the daemon. A client that does not pass those environment settings must specify matching
options explicitly or use the local Lite configuration file. It reads the token file itself; do not place tokens
in a client command, prompt, or tool arguments. The daemon must already be running at the configured port.

| Tool | Result |
|---|---|
| `health` | Lite health, worker-record count, and pending-job count |
| `get_run_status` | Safe metadata for one run, by its 32-character Lite run ID |
| `list_recent_runs` | Newest runs first, default 10, maximum 50 |
| `queue_summary` | Pending, running, reported worker capacity, and online-worker counts |

Run views contain identifiers, status, timestamps, and return code. They exclude parameters, source/code, log
content, free-form completion messages, credentials, and filesystem paths. Names and tags are not currently
returned. Queue capacity is the value reported by the Lite API, not a hard estimate of immediately available slots.

## Opt in to job-change proposals

Read-only is the default. To enable preparation tools, add `--enable-proposals` to the server launch arguments:

```sh
codex mcp add hydra-lite -- hydra-lite-mcp --enable-proposals
```

- `prepare_create_job(template_id, name)` proposes adding a **disabled** cron or interval job from an operator-owned
  local template. Immediate templates are rejected. No code, generic job definitions, paths, or credentials can
  be passed as tool arguments.
- `prepare_remove_job(job_id)` proposes deleting the definition by exact job ID; historical runs and logs remain
  subject to retention. The adapter refuses removal when work is pending or active (including unfinished
  follow-ups), or a pipeline or another job references the target. These conditions are checked again before deletion.
- `prepare_reschedule_job(job_id, schedule)` proposes replacing the schedule by exact job ID, including whether it
  should be enabled. Only ordinary five-field cron or intervals of 60 seconds or more are accepted, with bounded
  overlap/misfire behavior. It does not change existing queued runs.

For create proposals, provide `mcp-templates.json` in the Lite data directory or start the sidecar and the
approval CLI with the same `--templates-file` path. The catalog maps trusted IDs to ordinary Lite job definitions,
for example:

```json
{
  "status-report": {
    "executor": {"type": "python", "code": "print('status check')"},
    "schedule": {"mode": "cron", "cron": "0 9 * * *", "timezone": "UTC", "enabled": false}
  }
}
```

A proposed create always forces the schedule disabled. Review the actual catalog locally before approving; tool
results contain the template ID and fingerprint, not its code. Only keep definitions in this file that you trust.

To approve, run this yourself in an interactive local terminal, using the same Lite port and data directory as
the server:

```sh
hydra-lite-mcp --approve PROPOSAL_ID
```

The CLI displays the exact effect and asks you to type `APPLY PROPOSAL_ID`. A chat reply, MCP tool call, or piped
input does not approve a change. A proposal expires after 15 minutes. Changes to the trusted template or job
revision invalidate the proposal; REST enforces the revision inside the write transaction. The local ledger
claims the proposal once before sending the write. If a request fails or its outcome is unclear after claim,
check Hydra's actual state before preparing another proposal; the CLI does not retry the write.

## Trust boundary

- This adapter supports **local stdio only**. It does not bind a network port, enable remote MCP, or allow arbitrary
  REST requests. It only makes fixed, capped GET reads directly to the loopback daemon and does not follow redirects
  or use proxy settings.
- Read-only annotations help MCP clients display intent. The default server uses fixed read routes and methods.
  Opt-in proposal tools only write to a bounded local proposal ledger; MCP has no apply tool. Lite currently has
  one privileged API token, not separate observer credentials. Do not give agents filesystem, raw REST, terminal,
  or other same-user capabilities that can bypass the approval workflow if approvals are required. The terminal
  confirmation is enforced through the MCP tool surface, not an OS firewall: a process running as the same user
  may open a pseudo-terminal, read the token, write the proposal ledger, or call REST directly. For real separation,
  put the adapter and approval command under trusted operator/service identities, give agent clients tool-only
  access, and do not distribute the Lite token or grant clients access to the ledger.
- Treat the daemon's host and port as trusted local configuration. This does not isolate from hostile programs under
  the same OS account. Do not expose the Lite daemon on a LAN or the public internet to enable a hosted MCP client.
- If the daemon is down, MCP tools return a bounded error rather than trying to start it. If the daemon is an older
  build without the metadata endpoints, upgrade the daemon and MCP sidecar together.
