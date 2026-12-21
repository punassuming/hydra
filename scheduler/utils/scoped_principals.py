"""Optional least-privilege credentials for the full scheduler's /ops API.

The administrator provisions high-entropy bearer tokens out of band, stores only
their digests in the scheduler configuration, and delivers credentials to their
respective callers. This module does not mint or return tokens.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

_KEY = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_HASH = re.compile(r"[a-f0-9]{64}")
_MAX_FILE_BYTES = 256 * 1024


@dataclass(frozen=True)
class Principal:
    name: str
    domain: str
    role: str
    job_ids: frozenset[str]
    expires_at: datetime


class PrincipalEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    domain: str
    role: str
    job_ids: list[str] = Field(default_factory=list, max_length=100)
    token_sha256: str
    expires_at: datetime

    @field_validator("expires_at")
    @classmethod
    def _aware_expiry(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("expiry requires an explicit UTC offset")
        return value.astimezone(timezone.utc)


class PrincipalFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    principals: list[PrincipalEntry] = Field(max_length=256)


_principals: dict[str, Principal] = {}


def load_scoped_principals() -> None:
    """Initialize once at scheduler startup. Missing/invalid configured files fail closed."""
    global _principals
    path = os.getenv("HYDRA_SCOPED_PRINCIPALS_FILE")
    if not path:
        _principals = {}
        return
    try:
        with Path(path).open("rb") as handle:  # portable-ok: read bounded JSON bytes
            raw = handle.read(_MAX_FILE_BYTES + 1)
        if len(raw) > _MAX_FILE_BYTES:
            raise ValueError("principal configuration is too large")
        config = PrincipalFile.model_validate_json(raw)
        names: set[tuple[str, str]] = set()
        candidates: dict[str, Principal] = {}
        for entry in config.principals:
            identity = (entry.domain, entry.name)
            if not all(_KEY.fullmatch(s) for s in (entry.name, entry.domain, *entry.job_ids)):
                raise ValueError("invalid principal identifier")
            if not _HASH.fullmatch(entry.token_sha256) or entry.token_sha256 in candidates or identity in names:
                raise ValueError("invalid or duplicate principal identity")
            if entry.role not in {"observer", "trigger"} or bool(entry.job_ids) != (entry.role == "trigger"):
                raise ValueError("invalid role or job allowlist")
            names.add(identity)
            candidates[entry.token_sha256] = Principal(
                entry.name, entry.domain, entry.role, frozenset(entry.job_ids), entry.expires_at,
            )
    except (OSError, ValidationError, ValueError):
        # Configuration mistakes must not dump digest or file contents into service logs.
        raise RuntimeError("invalid HYDRA_SCOPED_PRINCIPALS_FILE") from None
    _principals = candidates


def identify_scoped_principal(token: str) -> Principal | None:
    if not _principals:
        return None
    return _principals.get(hashlib.sha256(token.encode()).hexdigest())


def authorize(principal: Principal, method: str, path: str, domain: str | None) -> bool:
    if domain != principal.domain or principal.expires_at <= datetime.now(timezone.utc):
        return False
    if principal.role == "observer" and method == "GET":
        return path in {"/ops/queue", "/ops/runs"} or bool(re.fullmatch(r"/ops/runs/[A-Za-z0-9_.-]{1,128}", path))
    if principal.role == "trigger" and method == "POST":
        match = re.fullmatch(r"/ops/jobs/([A-Za-z0-9_.-]{1,128})/run", path)
        return match is not None and match.group(1) in principal.job_ids
    return False
