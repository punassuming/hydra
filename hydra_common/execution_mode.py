"""Shared execution-mode contract. No runtime dependencies (Lite uses it too)."""

import os
from typing import Literal

ExecutionMode = Literal["trusted", "sandboxed"]
TRUSTED = "trusted"
SANDBOXED = "sandboxed"
SANDBOX_CAPABILITY = "sandbox_podman_v1"
SANDBOX_ONLY_CAPABILITY = "sandbox_only_v1"
MODE_UPDATE_ERROR = "execution_mode cannot be changed; create a separate job with the required mode"
SANDBOX_PIPELINE_ERROR = "sandboxed jobs cannot be pipeline tasks"


def sandbox_only_worker() -> bool:
    return os.environ.get("HYDRA_WORKER_SANDBOX_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}


def sandbox_job_errors(job: dict) -> list[str]:
    """Conservative standalone sandbox profile; use at ingestion and again before spawn."""
    errors: list[str] = []
    executor = job.get("executor")
    if not isinstance(executor, dict):
        return ["sandboxed jobs require an inline shell or Python executor"]
    kind = executor.get("type")
    if kind == "shell":
        script = executor.get("script")
        if executor.get("shell", "bash") != "bash" or not isinstance(script, str) or not script.strip():
            errors.append("sandboxed shell requires non-empty inline code and the default bash shell")
    elif kind == "python":
        env = executor.get("environment") or {}
        if (
            executor.get("interpreter", "python3") != "python3"
            or not isinstance(env, dict)
            or env.get("type", "system") != "system"
            or any(value for key, value in env.items() if key != "type")
            or not isinstance(executor.get("code"), str)
            or not executor["code"].strip()
        ):
            errors.append("sandboxed Python requires non-empty inline code, the default interpreter, and no environment setup")
    else:
        errors.append("sandboxed jobs support only inline shell and Python")
    host_settings = ("args", "env", "workdir", "impersonate_user", "kerberos", "credential_ref", "output_encoding")
    if any(executor.get(key) for key in host_settings):
        errors.append("sandboxed jobs do not accept executor arguments, environment, credentials or host settings")
    if job.get("source") is not None:
        errors.append("sandboxed jobs do not accept source repositories or host files")
    if any(job.get(key) for key in ("depends_on", "triggers_on_artifacts", "pipeline_run_id", "on_failure_webhooks",
                                    "on_failure_email_to", "on_failure_email_credential_ref", "sla_max_duration_seconds")):
        errors.append("sandboxed jobs must be standalone and cannot use dependencies, artifacts, or notifications")
    if job.get("bypass_concurrency") or job.get("global_locks"):
        errors.append("sandboxed jobs cannot bypass worker concurrency or declare global locks")
    completion = job.get("completion") or {}
    if (
        not isinstance(completion, dict)
        or completion.get("exit_codes", [0]) != [0]
        or any(value for key, value in completion.items() if key != "exit_codes")
    ):
        errors.append("sandboxed jobs require exit code 0 and cannot run host file or output completion checks")
    return errors
