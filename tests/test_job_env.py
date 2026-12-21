"""Jobs don't inherit Hydra's own credentials from the worker (or lite daemon) environment."""

import json
import re
from pathlib import Path

import pytest

from worker.utils import job_env
from worker.utils.os_exec import run_command

REPO = Path(__file__).resolve().parent.parent
FIXTURE = REPO / "tests" / "fixtures" / "job_env_contract.json"

# Secret-looking names in the deploy files that never reach a worker's environment, so jobs can't inherit them.
NOT_IN_WORKER_ENV = {
    "OAUTH2_PROXY_COOKIE_SECRET": "only set on the chart's login proxy pod",
    "K8S_TOKEN": "a shell variable inside the chart's domain seed job",
}
SECRET_NAME = re.compile(r"\b([A-Z][A-Z0-9_]*(?:TOKEN|PASSWORD|SECRET|API_KEY|ENCRYPTION_KEY|PRIVATE_KEY)[A-Z0-9_]*)\b")

WORKER_ENV = {
    "PATH": "/usr/bin",
    "HOME": "/home/hydra",
    "LC_ALL": "C.UTF-8",
    "API_TOKEN": "domain-token",
    "REDIS_PASSWORD": "redis-pw",
    "REDIS_URL": "redis://:pw@redis:6379/0",
    "HYDRA_TOKEN": "lite-token",
    "MY_APP_SETTING": "keep-me",
}


def test_lists_match_the_contract_shared_with_the_go_worker():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert sorted(job_env.HYDRA_OWN_SECRETS) == fixture["hydra_own_secrets"]
    assert sorted(job_env.MINIMAL_KEEP) == fixture["minimal_keep"]
    assert list(job_env._MINIMAL_KEEP_PREFIXES) == fixture["minimal_keep_prefixes"]


def test_every_secret_in_the_deploy_files_is_scrubbed():
    """A secret named in .env.example, a Compose file or the chart must be on the scrub list (or explained above).

    The Compose files give every worker the whole shared .env, so anything listed there reaches a worker's
    environment, and from there every job, unless it is on the list. This catches the next new variable.
    """
    files = [REPO / ".env.example", *REPO.glob("docker-compose*.yml"), *REPO.glob("deploy/helm/*/templates/*.yaml")]
    found = {name: path.name for path in files for name in SECRET_NAME.findall(path.read_text(encoding="utf-8"))}
    allowed = job_env.HYDRA_OWN_SECRETS | NOT_IN_WORKER_ENV.keys()
    missing = {name: where for name, where in found.items() if name not in allowed}
    assert not missing, f"add these to HYDRA_OWN_SECRETS (Python, Go and the contract fixture): {missing}"
    assert {"GEMINI_API_KEY", "OPENAI_API_KEY", "WORKER_GO_API_TOKEN"} <= found.keys()  # the scan itself works


def test_compose_env_secrets_never_reach_a_job():
    names = ["GEMINI_API_KEY", "OPENAI_API_KEY", "MONGO_INITDB_ROOT_PASSWORD", "SCHEDULER_REDIS_PASSWORD",
             "WORKER_PYTHON_API_TOKEN", "WORKER_GO_API_TOKEN"]
    env = job_env.base_job_env({**WORKER_ENV, **{name: "s3cret" for name in names}})
    assert not set(names) & env.keys()


def test_explicit_scrub_drops_hydra_credentials():
    env = job_env.base_job_env({**WORKER_ENV, "WORKER_JOB_ENV": "scrub"})
    assert not {"API_TOKEN", "REDIS_PASSWORD", "REDIS_URL", "HYDRA_TOKEN"} & env.keys()
    assert {"PATH", "HOME", "LC_ALL", "MY_APP_SETTING"} <= env.keys()


def test_minimal_keeps_only_the_basics():
    env = job_env.base_job_env(WORKER_ENV)
    assert env == {"PATH": "/usr/bin", "HOME": "/home/hydra", "LC_ALL": "C.UTF-8"}


def test_passthrough_and_inherit():
    env = job_env.base_job_env({**WORKER_ENV, "WORKER_JOB_ENV_PASSTHROUGH": "REDIS_URL,MY_APP_SETTING"})
    assert env["MY_APP_SETTING"] == "keep-me" and not {"REDIS_URL", "API_TOKEN"}.intersection(env)
    assert job_env.base_job_env({**WORKER_ENV, "WORKER_JOB_ENV": "inherit"})["API_TOKEN"] == "domain-token"
    assert job_env.job_env_mode({"WORKER_JOB_ENV": "bogus"}) == "minimal"


@pytest.mark.skipif(not __import__("shutil").which("bash"), reason="needs bash")
def test_a_job_cannot_read_the_worker_token(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "synthetic-domain-token")
    monkeypatch.setenv("REDIS_PASSWORD", "synthetic-redis-pw")
    rc, out, _ = run_command('echo "[$API_TOKEN][$REDIS_PASSWORD]"', shell="bash")
    assert rc == 0 and out.strip() == "[][]"


@pytest.mark.skipif(not __import__("shutil").which("bash"), reason="needs bash")
def test_job_env_still_overrides(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "synthetic-domain-token")
    rc, out, _ = run_command('echo "$API_TOKEN"', shell="bash", env={"API_TOKEN": "the-job-set-this"})
    assert out.strip() == "the-job-set-this"


def test_failed_fetch_leaves_no_cache_entry(tmp_path):
    from worker.utils.workspace_cache import WorkspaceCache

    cache = WorkspaceCache(cache_root=str(tmp_path))

    def boom(dest, cfg):
        raise RuntimeError("network down")

    source = {"protocol": "copy", "url": "/nope", "cache": "auto"}
    for _ in range(2):  # the second call must try to fetch again, not run in an empty directory
        with pytest.raises(RuntimeError):
            cache.get_or_create("prod", "j1", source, boom)
    with pytest.raises(RuntimeError):
        cache.get_or_create("prod", "j1", {**source, "cache": "never"}, boom)
    leftovers = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert leftovers == []


def test_minimal_keeps_only_proxy_urls_without_credentials():
    env = job_env.base_job_env({"HTTP_PROXY": "http://user:fixture@proxy.invalid", "HTTPS_PROXY": "https://proxy.invalid"})
    assert env == {"HTTPS_PROXY": "https://proxy.invalid"}
