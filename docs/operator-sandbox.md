# Job execution modes: trusted host and sandbox

Set `execution_mode` when creating a job. The mode is immutable on a job definition; create a separate reviewed job to change modes.

| Mode | Linux worker host | Windows worker host |
|---|---|---|
| `trusted` (legacy default) | Runs using the existing worker’s OS privileges and executor capabilities. | Runs using the existing worker’s OS privileges; continue to use this for native PowerShell, batch, and host integrations. |
| `sandboxed` | Runs inline shell or Python in a rootless Podman Linux container. | Runs the **same Linux sandbox payload** in rootless Podman Machine. This is not a Windows container. Native Windows sandboxed jobs are not implemented. |

For a sandboxed job, choose plain inline shell or Python. The worker does not use a host interpreter, package installer, source checkout, mounted host workspace, host credentials, injected execution parameters, or an external executable. Networking is disabled, and no writable host filesystem is mounted. The initial limits are 128 KiB of source, 256 MiB memory, one CPU, 64 PIDs, no swap, and at most 300 seconds of runtime. The engine also gets a cleanup backstop. Output is data, not an artifact trigger. Use a standalone job: run it explicitly after creation or give it a cron or interval schedule. Sandbox mode does not support existing job dependency chaining, artifact triggers, pipelines, backfill, or outbound notifications. A job with no eligible sandbox worker stays queued. If a worker loses the engine or security prerequisites once assigned, the run fails safely and does not switch to trusted execution.

```yaml
name: example-sandbox
execution_mode: sandboxed
executor:
  type: python
  code: "print('hello from the sandbox')"
timeout: 20
schedule:
  mode: cron
  cron: "0 0 1 1 *"
  enabled: false
```

## Prepare a worker

1. Set up Podman under a dedicated, unprivileged worker identity. Use a rootless engine with cgroup v2 and available resource controllers. On Windows, provision a dedicated Podman Machine for the **same account that will run Hydra**. Podman Machine uses a Linux VM on Windows (WSL is the default provider; Hyper-V is another option). Verify the machine is reachable when that account runs Hydra, not just in an admin shell. [Podman Machine documentation](https://docs.podman.io/en/latest/markdown/podman-machine.1.html)
2. Choose and review a Linux image with `/usr/local/bin/python3` and `/bin/bash`. Preload it in that account’s **rootless** image store. Provide the exact trusted image digest through `HYDRA_SANDBOX_PODMAN_IMAGE`; Hydra does not fetch an image at job launch. On Windows use `HYDRA_SANDBOX_PODMAN_MACHINE` only to select the running dedicated machine; the default name is `podman-machine-default`.
3. Keep the sandbox pool separate from the host-trusted pool. Set `HYDRA_WORKER_SANDBOX_ONLY=1` for dedicated Python workers. Confirm `sandbox_podman_v1` appears in the worker list. If the engine probe fails, Hydra does not advertise it; fix the engine or configuration, then restart the worker. Do not mount a Docker socket or give the worker administrator rights to get it working.
4. Audit the engine itself. A rootless container is not a VM security boundary on a Linux host. Podman configuration can add automatic mounts or change defaults. Use a clean, dedicated engine/VM with no private mounts, injected credentials, privileged hooks, or shared service identity. For arbitrary code from a hostile tenant, use a separately hardened VM boundary and dedicated pool; do not run it beside privileged trusted jobs or give its authors general Hydra author/admin access.
5. Run the smoke below on each host first, then verify the exact installed service account: success, denial without a sandbox worker, timeout, cancellation, cleanup, a worker/engine restart, and which data persists. If you need native Windows untrusted payloads, evaluate a separate short-lived Hyper-V guest backend rather than treating a Windows Job Object or execution policy as a security boundary.

```sh
uv run python scripts/sandbox_lifecycle_smoke.py --image 'registry/repo@sha256:<reviewed-digest>'
```

Add `--machine <name>` for a non-default Windows Podman Machine. The smoke starts an isolated Lite daemon on a temporary loopback port, runs the supported sandbox and trusted paths, checks guest invariants, and exercises timeout/cancellation. It does not pull the image or touch an existing deployment. Use `--verify-unavailable` instead of `--image` to verify the fail-closed control-plane path without Podman. Run it as an operator, never as an untrusted workload.

## Warnings and rollout

- Only job authors you already trust should have the normal write API. Selecting sandboxed does not stop an authorized job author from creating a different trusted job through the same API. Treat scope/authorization and execution isolation as different controls. An MCP-approved creation keeps the trusted operator template’s mode; agents do not supply executable code through that flow.
- Sandbox mode is additive, and it needs the scheduler and worker to agree on the envelope and capability. When deploying the earlier worker-protocol changes in the same update, drain and upgrade the scheduler and worker pools together.
- There is no live network, host-file, native Windows, or general-purpose workspace support in this first profile. Start with a known image and a small deterministic job, not a production workflow.
