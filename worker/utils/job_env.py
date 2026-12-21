"""The environment a job process starts with.

A worker (and the lite daemon) runs with Hydra's own credentials in its environment: the domain token, the Redis
password or URL, the daemon token. A job must not inherit those, or any job could read them and act as the worker.

``WORKER_JOB_ENV`` chooses what a job gets from the worker's environment:

- ``scrub`` (trusted compatibility): everything except Hydra's own credentials (``HYDRA_OWN_SECRETS``).
- ``minimal`` (default): only the basics a process needs to run (``MINIMAL_KEEP``: PATH, HOME, locale, temp dirs, proxies, and
  the Windows system variables).
- ``inherit``: everything, as before. Only for hosts where every job author is trusted with the worker's credentials.

``WORKER_JOB_ENV_PASSTHROUGH`` (comma-separated names) keeps named non-Hydra variables, for a job that really needs
one. The job's own env, params and Hydra's run variables are added afterwards and always reach the job.

The Go worker applies the same lists (go-worker/internal/executor/jobenv.go); tests/fixtures/job_env_contract.json
pins both.
"""

from __future__ import annotations

import os
from typing import Dict, Mapping, Optional
from urllib.parse import urlsplit

MODE_VAR = "WORKER_JOB_ENV"
PASSTHROUGH_VAR = "WORKER_JOB_ENV_PASSTHROUGH"
MODES = ("scrub", "minimal", "inherit")

# Credentials Hydra itself reads from the environment (worker, Go worker, lite daemon and workers, scheduler, chart),
# and those the Compose files hand every worker through the shared .env. tests/test_job_env.py checks that every
# secret-looking name in .env.example, the Compose files and the chart's secret templates is here.
HYDRA_OWN_SECRETS = frozenset(
    {
        "API_TOKEN",
        "ADMIN_TOKEN",
        "HYDRA_TOKEN",
        "HYDRA_TOKEN_FILE",
        "HYDRA_METRICS_TOKEN",
        "SEED_DOMAIN_TOKEN",
        "SEED_DOMAIN_REDIS_PASSWORD",
        "CREDENTIAL_ENCRYPTION_KEY",
        "REDIS_URL",
        "REDIS_USERNAME",
        "REDIS_PASSWORD",
        "REDIS_SENTINEL_USERNAME",
        "REDIS_SENTINEL_PASSWORD",
        "MONGO_URL",
        # Shared with workers by the Compose files' common .env: the scheduler's AI keys, the datastores'
        # passwords and the other workers' tokens.
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "MONGO_INITDB_ROOT_USERNAME",
        "MONGO_INITDB_ROOT_PASSWORD",
        "MONGO_ROOT_USERNAME",
        "MONGO_ROOT_PASSWORD",
        "MONGO_APP_PASSWORD",
        "SCHEDULER_REDIS_PASSWORD",
        "WORKER_PYTHON_API_TOKEN",
        "WORKER_GO_API_TOKEN",
        "WORKER_GPU_API_TOKEN",
    }
)

# What a process needs to start and behave normally. Matched case-insensitively (Windows names vary in case).
MINIMAL_KEEP = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LANGUAGE",
        "TZ",
        "TERM",
        "TMPDIR",
        "TMP",
        "TEMP",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        # Windows
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "USERNAME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "PSMODULEPATH",
    }
)
_MINIMAL_KEEP_UPPER = frozenset(name.upper() for name in MINIMAL_KEEP)
_MINIMAL_KEEP_PREFIXES = ("LC_",)


def job_env_mode(environ: Optional[Mapping[str, str]] = None) -> str:
    environ = os.environ if environ is None else environ
    mode = (environ.get(MODE_VAR) or "minimal").strip().lower()
    return mode if mode in MODES else "minimal"


def _passthrough(environ: Mapping[str, str]) -> set[str]:
    return {name.strip() for name in (environ.get(PASSTHROUGH_VAR) or "").split(",") if name.strip()}


def base_job_env(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The part of the worker's environment a job inherits, per ``WORKER_JOB_ENV``."""
    environ = os.environ if environ is None else environ
    mode = job_env_mode(environ)
    keep = _passthrough(environ)
    if mode == "inherit":
        return dict(environ)
    result: Dict[str, str] = {}
    for name, value in environ.items():
        if name in keep and name.upper() not in HYDRA_OWN_SECRETS:
            result[name] = value
        elif mode == "scrub":
            if name.upper() not in HYDRA_OWN_SECRETS:
                result[name] = value
        elif name.upper() in _MINIMAL_KEEP_UPPER or name.upper().startswith(_MINIMAL_KEEP_PREFIXES):
            if name.upper() in {"HTTP_PROXY", "HTTPS_PROXY"}:
                try:
                    proxy = urlsplit(value if "://" in value else "//" + value)
                    if proxy.username is not None or proxy.password is not None:
                        continue
                except ValueError:
                    continue
            result[name] = value
    return result
