"""Bounded, metadata-only views shared by Lite REST and the optional MCP sidecar."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from scheduler.models.job_run import RunStatus

RunID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
RecentRunLimit = Annotated[int, Field(strict=True, ge=1, le=50)]
Count = Annotated[int, Field(strict=True, ge=0)]


class RunSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: RunID
    job_id: RunID
    status: RunStatus
    queued_at: datetime
    start_ts: datetime | None
    end_ts: datetime | None
    returncode: int | None

    @classmethod
    def from_store(cls, run: dict) -> "RunSummary":
        return cls(
            run_id=run["id"],
            job_id=run["job_id"],
            status=run["status"],
            queued_at=run["queued_at"],
            start_ts=run.get("start_ts"),
            end_ts=run.get("end_ts"),
            returncode=run.get("returncode"),
        )


class RecentRuns(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runs: Annotated[list[RunSummary], Field(max_length=50)]


class QueueSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pending: Count
    running: Count
    capacity: Count
    online_workers: Count


class HealthSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    edition: Literal["lite"]
    status: Literal["ok"]
    workers: Count
    pending_jobs: Count
