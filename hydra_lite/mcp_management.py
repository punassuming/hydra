"""Local, expiring job proposals and the separate human approval workflow."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from hydra_common.execution_mode import TRUSTED, ExecutionMode
from scheduler.models.job_definition import ScheduleConfig

from .observability import RunID

TemplateID = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,47}$")]
JobName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")]

_PROPOSAL_LIMIT = 50
_PROPOSAL_TTL = 900
_MAX_CATALOG = 65536
_MAX_PROPOSAL = 8192


class ProposalError(Exception):
    """Safe operator/model error message with no catalog, token or upstream body."""


class ScheduleChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["cron", "interval"]
    enabled: bool
    cron: Annotated[str, Field(min_length=1, max_length=96)] | None = None
    timezone: Annotated[str, Field(min_length=1, max_length=64)] = "UTC"
    interval_seconds: Annotated[int, Field(strict=True, ge=60, le=31536000)] | None = None
    misfire_policy: Literal["skip", "run_once"] = "skip"
    overlap_policy: Literal["skip", "queue"] = "skip"

    @model_validator(mode="after")
    def validate_mode(self):
        if self.mode == "cron":
            if self.cron is None or len(self.cron.split()) != 5 or self.interval_seconds is not None:
                raise ValueError("specify an ordinary five-field cron expression, without an interval")
        elif self.cron is not None or self.interval_seconds is None or self.timezone != "UTC":
            raise ValueError("specify only the interval in seconds; timezone is not applicable")
        try:
            ScheduleConfig.model_validate(self.model_dump())
        except ValueError:
            raise ValueError("invalid Lite schedule or timezone") from None
        return self


class JobReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: RunID
    name: Annotated[str, Field(max_length=256)]
    revision: Annotated[int, Field(ge=1)]
    schedule: ScheduleConfig
    execution_mode: ExecutionMode = TRUSTED
    used_by_pipeline: bool
    run_history: Annotated[int, Field(ge=0)]
    active_work: Annotated[int, Field(ge=0)]
    dependent_jobs: Annotated[int, Field(ge=0)]


class CreatePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["create"] = "create"
    template_id: TemplateID
    template_revision: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    name: JobName
    executor: Literal["shell", "python", "batch", "powershell", "external", "http", "sql", "sensor"]
    execution_mode: ExecutionMode = TRUSTED
    schedule: ScheduleConfig


class RemovePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["remove"] = "remove"
    target: JobReview


class ReschedulePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["reschedule"] = "reschedule"
    target: JobReview
    schedule: ScheduleChange


Plan = Annotated[CreatePlan | RemovePlan | ReschedulePlan, Field(discriminator="operation")]


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: RunID
    expires_at: int
    endpoint: str
    plan: Plan


class ApplyResult(BaseModel):
    model_config = ConfigDict(extra="ignore")
    job_id: RunID = Field(validation_alias=AliasChoices("job_id", "_id"))


class Proposals:
    """Small operator-owned SQLite ledger; claim a proposal once before applying."""

    def __init__(self, data_dir: Path):
        self.path = data_dir / "mcp-proposals.sqlite3"

    def _db(self) -> sqlite3.Connection:
        connection = None
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        except OSError:
            raise ProposalError("configuration_error: cannot open the local proposal ledger") from None
        else:
            os.close(fd)
        try:
            connection = sqlite3.connect(self.path, timeout=3)
            connection.execute(
                "CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, expires INTEGER NOT NULL,"
                " document TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0)"
            )
            return connection
        except sqlite3.Error:
            if connection is not None:
                connection.close()
            raise ProposalError("proposal_error: cannot open the local proposal ledger") from None

    def issue(self, endpoint: str, plan: Plan) -> Proposal:
        now = int(time.time())
        proposal = Proposal(proposal_id=secrets.token_hex(16), expires_at=now + _PROPOSAL_TTL, endpoint=endpoint, plan=plan)
        document = proposal.model_dump_json()
        if len(document.encode("utf-8")) > _MAX_PROPOSAL:
            raise ProposalError("proposal_error: review is too large")
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM proposals WHERE expires<=? OR used=1", (now,))
            if db.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] >= _PROPOSAL_LIMIT:
                raise ProposalError("proposal_limit: too many pending proposals; wait for them to expire")
            db.execute(
                "INSERT INTO proposals(id,expires,document) VALUES (?,?,?)",
                (proposal.proposal_id, proposal.expires_at, document),
            )
        return proposal

    def load(self, proposal_id: str) -> Proposal:
        if len(proposal_id) != 32 or any(c not in "0123456789abcdef" for c in proposal_id):
            raise ProposalError("invalid_input: invalid proposal ID")
        with closing(self._db()) as db:
            row = db.execute(
                "SELECT document FROM proposals WHERE id=? AND expires>? AND used=0 AND length(document)<=?",
                (proposal_id, int(time.time()), _MAX_PROPOSAL),
            ).fetchone()
        if row is None:
            raise ProposalError("proposal_unavailable: not found, expired, or already used")
        try:
            p = Proposal.model_validate_json(row[0])
        except ValueError:
            raise ProposalError("proposal_error: stored proposal could not be validated") from None
        if p.proposal_id != proposal_id or p.expires_at <= int(time.time()):
            raise ProposalError("proposal_unavailable: stored proposal is inconsistent or expired")
        return p

    def claim(self, proposal: Proposal) -> None:
        with closing(self._db()) as db, db:
            claimed = db.execute(
                "UPDATE proposals SET used=1 WHERE id=? AND expires>? AND used=0 AND document=?",
                (proposal.proposal_id, int(time.time()), proposal.model_dump_json()),
            ).rowcount
            if claimed != 1:
                raise ProposalError("proposal_unavailable: expired, replaced, or already used")


class Templates:
    def __init__(self, path: Path):
        self.path = path

    def get(self, template_id: str, name: str) -> tuple[CreatePlan, dict]:
        try:
            with self.path.open("rb") as file:
                blob = file.read(_MAX_CATALOG + 1)
            if len(blob) > _MAX_CATALOG:
                raise ValueError
            document = json.loads(blob)
            spec = document[template_id]
            if not isinstance(spec, dict):
                raise ValueError
            schedule = dict(spec["schedule"])
            if schedule.get("mode") not in ("cron", "interval"):
                raise ValueError
            schedule.update(enabled=False, next_run_at=None)
            cfg = ScheduleConfig.model_validate(schedule)
            payload = {**spec, "name": name, "schedule": cfg.model_dump(mode="json")}
            # Fingerprint the exact request, including code, that the operator's template produces.
            revision = hashlib.sha256(
                json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
            ).hexdigest()
            plan = CreatePlan(
                template_id=template_id, template_revision=revision, name=name, executor=spec["executor"]["type"],
                execution_mode=spec.get("execution_mode", TRUSTED), schedule=cfg
            )
            return plan, payload
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            raise ProposalError("template_error: use a valid operator-owned cron or interval template") from None


class JobManagement:
    def __init__(self, reader, config, templates_file: Path | None = None):
        self.reader = reader
        self.proposals = Proposals(config.data_dir)
        self.templates = Templates(templates_file or config.data_dir / "mcp-templates.json")
        self.endpoint = reader.endpoint

    def prepare_create(self, template_id: TemplateID, name: JobName) -> Proposal:
        self.reader.health()
        plan, _ = self.templates.get(template_id, name)
        return self.proposals.issue(self.endpoint, plan)

    def _job_review(self, job_id: RunID) -> JobReview:
        if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            raise ProposalError("invalid_input: job ID must be 32 lowercase hexadecimal characters")
        self.reader.health()
        return self.reader._read(f"/jobs/{job_id}/review", JobReview)

    @staticmethod
    def _removal_allowed(job: JobReview) -> None:
        if job.active_work or job.dependent_jobs or job.used_by_pipeline:
            raise ProposalError("removal_blocked: job still has active work or is referenced by other jobs or pipelines")

    def prepare_remove(self, job_id: RunID) -> Proposal:
        job = self._job_review(job_id)
        self._removal_allowed(job)
        return self.proposals.issue(self.endpoint, RemovePlan(target=job))

    def prepare_reschedule(self, job_id: RunID, schedule: ScheduleChange) -> Proposal:
        job = self._job_review(job_id)
        return self.proposals.issue(self.endpoint, ReschedulePlan(target=job, schedule=schedule))

    def preview(self, proposal: Proposal) -> None:
        if proposal.endpoint != self.endpoint:
            raise ProposalError("proposal_mismatch: use the same Lite endpoint as the original proposal")
        plan = proposal.plan
        if isinstance(plan, CreatePlan):
            current, _ = self.templates.get(plan.template_id, plan.name)
            if current != plan:
                raise ProposalError("proposal_stale: the trusted template changed; prepare a new proposal")
        else:
            current = self._job_review(plan.target.job_id)
            if (
                current.job_id != plan.target.job_id
                or current.name != plan.target.name
                or current.revision != plan.target.revision
                or current.schedule != plan.target.schedule
                or current.execution_mode != plan.target.execution_mode
            ):
                raise ProposalError("proposal_stale: the target job changed; prepare a new proposal")
            if isinstance(plan, RemovePlan):
                self._removal_allowed(current)

    def apply(self, proposal: Proposal) -> ApplyResult:
        # Called only by the human CLI, after review. Recheck before consuming;
        # REST's in-transaction If-Match closes the subsequent TOCTOU window.
        self.preview(proposal)
        plan = proposal.plan
        if isinstance(plan, CreatePlan):
            current, payload = self.templates.get(plan.template_id, plan.name)
            if current != plan:
                raise ProposalError("proposal_stale: the trusted template changed; prepare a new proposal")
        self.reader.health()
        self.proposals.claim(proposal)
        if isinstance(plan, CreatePlan):
            return self.reader._request("POST", "/jobs/", ApplyResult, body=payload)
        path = f"/jobs/{plan.target.job_id}"
        if isinstance(plan, RemovePlan):
            return self.reader._request("DELETE", path, ApplyResult, revision=plan.target.revision)
        return self.reader._request(
            "PUT", path, ApplyResult, body={"schedule": plan.schedule.model_dump(mode="json")}, revision=plan.target.revision
        )


def show_review(proposal: Proposal) -> None:
    print(json.dumps(proposal.model_dump(mode="json"), indent=2, ensure_ascii=True))
    if proposal.plan.operation == "create":
        print("Effect: add the operator-owned template as a disabled job. This does not launch it.")
    elif proposal.plan.operation == "remove":
        print("Effect: delete the job definition. Run history is retained subject to normal retention.")
        print("Removal is blocked while work is active or this job is referenced by a pipeline or dependent job.")
    else:
        print("Effect: replace the complete schedule shown. This may enable future runs; queued runs are unchanged.")


def approve(manager, proposal_id: str, input_stream=None, output_stream=None) -> int:
    stdin = sys.stdin if input_stream is None else input_stream
    stdout = sys.stdout if output_stream is None else output_stream
    if not stdin.isatty() or not stdout.isatty():
        raise ProposalError("approval_required: use an interactive local terminal")
    proposal = manager.proposals.load(proposal_id)
    manager.preview(proposal)
    show_review(proposal)
    challenge = f"APPLY {proposal.proposal_id}"
    print(f"Type {challenge} to approve: ", end="", flush=True)
    # A bounded line; this never waits on a client or accepts a software 'yes' flag.
    if stdin.readline(96).strip() != challenge:
        print("Not applied.")
        return 1
    result = manager.apply(proposal)
    print(f"Applied {proposal.plan.operation} proposal {proposal.proposal_id}; job {result.job_id}.")
    return 0
