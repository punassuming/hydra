"""SQLite-backed state for Hydra lite.

One connection guarded by a lock; the daemon is the only writer. Queue claims
are a single ``UPDATE ... RETURNING`` inside ``BEGIN IMMEDIATE`` so concurrent
claimers can never receive the same run.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from scheduler.models.job_run import TERMINAL_STATES

log = logging.getLogger("hydra_lite.store")

BASE_VERSION = 1  # schema.sql (frozen); later versions are migrations/NNNN_name.sql
MIN_SQLITE = (3, 35, 0)

# Run states are the full edition's (scheduler/models/job_run.py); lite adds none. How a run ended
# (killed, lost...) lives in completion_reason and the run_events type, not in a new status.
TERMINAL_STATUSES = tuple(sorted(TERMINAL_STATES))
OPEN_STATUSES = ("pending", "dispatched", "running")
_RUN_SUMMARY_COLUMNS = "id, job_id, status, queued_at, start_ts, end_ts, returncode"


def run_date_params(scheduled_ts: datetime) -> dict:
    """The params a scheduled run carries so the job knows which tick it is for (same names as the full edition)."""
    tick = scheduled_ts if scheduled_ts.tzinfo else scheduled_ts.replace(tzinfo=timezone.utc)
    tick = tick.astimezone(timezone.utc)
    return {"HYDRA_SCHEDULED_TS": tick.isoformat(), "HYDRA_EXECUTION_DATE": tick.date().isoformat()}


def _migrations() -> list[tuple[int, str, str]]:
    """(version, name, sql) for every ``migrations/NNNN_name.sql``, contiguous from 0002."""
    folder = resources.files("hydra_lite.store").joinpath("migrations")
    found = []
    if folder.is_dir():
        for entry in folder.iterdir():
            m = re.fullmatch(r"(\d{4})_([a-z0-9_]+)\.sql", entry.name)
            if m:
                found.append((int(m.group(1)), m.group(2), entry.read_text(encoding="utf-8")))
    found.sort()
    if [v for v, _, _ in found] != list(range(BASE_VERSION + 1, BASE_VERSION + 1 + len(found))):
        raise RuntimeError(
            f"schema migrations must be numbered contiguously from {BASE_VERSION + 1:04d}: {[v for v, _, _ in found]}"
        )
    return found


def latest_version() -> int:
    return BASE_VERSION + len(_migrations())


class NotFound(LookupError):
    pass


class JobRevisionConflict(ValueError):
    """The job changed since the operator saw the proposal."""


class JobRemovalBlocked(ValueError):
    """The job still has active work or other jobs depend on it."""


class JobInPipeline(ValueError):
    """Removing the job would orphan a pipeline task."""

    def __init__(self, names: list[str]):
        super().__init__(", ".join(names))
        self.names = names


class DuplicateJobName(ValueError):
    pass


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def norm_ts(value: Any) -> Optional[str]:
    """Normalise a datetime or ISO string to the store's sortable UTC format."""
    if not value:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return iso(value)


def _enabled(body: dict, default: bool = True) -> int:
    if "enabled" in body:
        return 1 if body["enabled"] else 0
    return 1 if (body.get("schedule") or {}).get("enabled", default) else 0


def _dumps(value: Any) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


class Store:
    def __init__(self, path: Path | str):
        if sqlite3.sqlite_version_info < MIN_SQLITE:
            raise RuntimeError(f"SQLite {'.'.join(map(str, MIN_SQLITE))}+ is required (found {sqlite3.sqlite_version})")
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._memory = self.path == ":memory:"
        self._local = threading.local()
        self._readers: list[sqlite3.Connection] = []
        self._readers_lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    # ------------------------------------------------------------------ infra
    def _migrate(self) -> None:
        """Create the v1 schema on a new database, then apply numbered migrations in order.

        ``schema.sql`` is FROZEN at v1: a service install means real databases exist, so every later change is a
        ``migrations/NNNN_name.sql`` file. Each runs in one transaction that also bumps ``user_version``; before the
        first one, the database is copied to ``<db>.pre-v<N>.bak`` so a bad upgrade is recoverable.
        """
        latest = latest_version()
        with self._lock:
            current = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if current > latest:
                raise RuntimeError(f"database schema v{current} is newer than this Hydra (v{latest})")
            if current < 1:
                script = resources.files("hydra_lite.store").joinpath("schema.sql").read_text(encoding="utf-8")
                self._conn.executescript("BEGIN IMMEDIATE;\n" + script + f"\nPRAGMA user_version={BASE_VERSION};\nCOMMIT;")
                current = BASE_VERSION
                backed_up = True  # a brand-new database has nothing worth saving
            else:
                backed_up = False
            for version, name, sql in (m for m in _migrations() if m[0] > current):
                if not backed_up and not self._memory:
                    backup = Path(self.path).with_name(f"{Path(self.path).name}.pre-v{current}.bak")
                    self._backup_to(backup)
                    backed_up = True
                try:
                    self._conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={version};\nCOMMIT;")
                except sqlite3.Error as exc:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                    raise RuntimeError(
                        f"schema migration {version:04d}_{name} failed ({exc}); the database was left at v{current}"
                        + ("" if self._memory else f" and a copy is in {Path(self.path).name}.pre-v{current}.bak")
                    ) from exc
                current = version

    def _backup_to(self, dest: Path) -> None:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        target = sqlite3.connect(str(dest))
        try:
            self._conn.backup(target)
        finally:
            target.close()

    def backup_to(self, dest: Path | str) -> Path:
        """Write a consistent copy (SQLite online backup; safe while the daemon is writing)."""
        dest = Path(dest)
        with self._reader() as conn:
            dest.parent.mkdir(parents=True, exist_ok=True)
            target = sqlite3.connect(str(dest))
            try:
                conn.backup(target)
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
        return dest

    @contextlib.contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        """A connection for read-only queries. WAL lets readers run alongside the single writer, so API reads never
        queue behind a claim/finish transaction. (An in-memory database has one connection, shared under the lock.)"""
        if self._memory:
            with self._lock:
                yield self._conn
            return
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA query_only=1")
            self._local.conn = conn
            with self._readers_lock:
                self._readers.append(conn)
        yield conn

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._readers_lock:
            for conn in self._readers:
                conn.close()
            self._readers.clear()
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------- jobs
    @staticmethod
    def _job_row(row: sqlite3.Row) -> dict:
        doc = json.loads(row["definition"])
        doc.update(
            {
                "_id": row["id"],
                "name": row["name"],
                "enabled": bool(row["enabled"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
        return doc

    def create_job(self, doc: dict, changed_by: Optional[str] = None) -> dict:
        job_id = doc.get("_id") or uuid.uuid4().hex
        ts = iso(now_utc())
        body = {k: v for k, v in doc.items() if k not in ("_id", "created_at", "updated_at")}
        name = body.get("name")
        if not name:
            raise ValueError("job requires a name")
        enabled = _enabled(body)
        next_run = norm_ts((body.get("schedule") or {}).get("next_run_at"))
        try:
            with self._tx() as c:
                c.execute(
                    "INSERT INTO jobs (id, name, definition, enabled, next_run_at, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (job_id, name, _dumps(body), enabled, next_run, ts, ts),
                )
                c.execute(
                    "INSERT INTO job_versions (job_id, version, definition, changed_at, changed_by) VALUES (?,?,?,?,?)",
                    (job_id, 1, _dumps(body), ts, changed_by),
                )
        except sqlite3.IntegrityError as exc:
            if "jobs.name" in str(exc):
                raise DuplicateJobName(name) from exc
            raise
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise NotFound(job_id)
        return self._job_row(row)

    @staticmethod
    def _job_revision(conn: sqlite3.Connection, job_id: str) -> int:
        return conn.execute(
            "SELECT COALESCE(MAX(version),0) FROM job_versions WHERE job_id=?", (job_id,)
        ).fetchone()[0]

    def get_job_for_review(self, job_id: str) -> tuple[dict, dict]:
        """One read snapshot of the definition revision and removal impact."""
        with self._reader() as conn:
            row = conn.execute(
                "SELECT j.*, (SELECT MAX(v.version) FROM job_versions v WHERE v.job_id=j.id) AS revision,"
                " (SELECT COUNT(*) FROM runs r WHERE r.job_id=j.id) AS run_history,"
                " (SELECT COUNT(*) FROM runs r WHERE r.job_id=j.id AND"
                " (r.status IN ('pending','dispatched','running') OR r.followups_pending>0)) AS active_work,"
                " (SELECT COUNT(*) FROM jobs d, json_each(d.definition, '$.depends_on') dep"
                " WHERE dep.value=j.id AND d.id!=j.id) AS dependent_jobs,"
                " EXISTS(SELECT 1 FROM pipelines p, json_each(p.definition, '$.tasks') t"
                " WHERE json_extract(t.value, '$.job_id')=j.id) AS used_by_pipeline"
                " FROM jobs j WHERE j.id=?", (job_id,)
            ).fetchone()
        if row is None:
            raise NotFound(job_id)
        impact = {key: row[key] for key in ("revision", "run_history", "active_work", "dependent_jobs")}
        return self._job_row(row), {**impact, "used_by_pipeline": bool(row["used_by_pipeline"])}

    def get_job_by_name(self, name: str) -> dict:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE name=?", (name,)).fetchone()
        if not row:
            raise NotFound(name)
        return self._job_row(row)

    def list_jobs(self, search: Optional[str] = None, limit: int = 100) -> list[dict]:
        sql, args = "SELECT * FROM jobs", []
        if search:
            sql += " WHERE name LIKE ?"
            args.append(f"%{search}%")
        sql += " ORDER BY name LIMIT ?"
        args.append(limit)
        with self._reader() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._job_row(r) for r in rows]

    def update_job(
        self, job_id: str, patch: dict, changed_by: Optional[str] = None, *, expected_version: int | None = None
    ) -> dict:
        """Shallow-merge ``patch`` (top-level keys replace), recording a new version."""
        ts = iso(now_utc())
        try:
            with self._tx() as c:
                row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                if not row:
                    raise NotFound(job_id)
                revision = self._job_revision(c, job_id)
                if expected_version is not None and expected_version != revision:
                    raise JobRevisionConflict(job_id)
                body = json.loads(row["definition"])
                body.update({k: v for k, v in patch.items() if k not in ("_id", "created_at", "updated_at")})
                name = body.get("name") or row["name"]
                enabled = _enabled(body, bool(row["enabled"]))
                next_run = norm_ts((body.get("schedule") or {}).get("next_run_at"))
                version = revision + 1
                c.execute(
                    "UPDATE jobs SET name=?, definition=?, enabled=?, next_run_at=?, updated_at=? WHERE id=?",
                    (name, _dumps(body), enabled, next_run, ts, job_id),
                )
                c.execute(
                    "INSERT INTO job_versions (job_id, version, definition, changed_at, changed_by) VALUES (?,?,?,?,?)",
                    (job_id, version, _dumps(body), ts, changed_by),
                )
        except sqlite3.IntegrityError as exc:
            if "jobs.name" in str(exc):
                raise DuplicateJobName(patch.get("name")) from exc
            raise
        return self.get_job(job_id)

    def delete_job(self, job_id: str, *, expected_version: int | None = None) -> None:
        with self._tx() as c:
            if not c.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
                raise NotFound(job_id)
            if expected_version is not None and expected_version != self._job_revision(c, job_id):
                raise JobRevisionConflict(job_id)
            pipelines = self._pipeline_names_using_job(c, job_id)
            if pipelines:
                raise JobInPipeline(pipelines)
            if expected_version is not None:
                active = c.execute(
                    "SELECT 1 FROM runs WHERE job_id=? AND "
                    "(status IN ('pending','dispatched','running') OR followups_pending>0) LIMIT 1", (job_id,)
                ).fetchone()
                job_dep = c.execute(
                    "SELECT 1 FROM jobs d, json_each(d.definition, '$.depends_on') dep"
                    " WHERE dep.value=? AND d.id!=? LIMIT 1", (job_id, job_id)
                ).fetchone()
                if active or job_dep:
                    raise JobRemovalBlocked(job_id)
            c.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    def list_versions(self, job_id: str) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT version, changed_at, changed_by FROM job_versions WHERE job_id=? ORDER BY version DESC", (job_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_version(self, job_id: str, version: int) -> dict:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM job_versions WHERE job_id=? AND version=?", (job_id, version)).fetchone()
        if not row:
            raise NotFound(f"{job_id}@{version}")
        return {
            "version": row["version"],
            "changed_at": row["changed_at"],
            "changed_by": row["changed_by"],
            "definition": json.loads(row["definition"]),
        }

    def due_jobs(self, now: datetime) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at<=? ORDER BY next_run_at",
                (iso(now),),
            ).fetchall()
        return [self._job_row(r) for r in rows]

    # ------------------------------------------------------------------- runs
    @classmethod
    def _run_row_from(cls, row: sqlite3.Row) -> dict:
        row = {k: row[k] for k in row.keys() if not k.startswith("_")}
        return cls._run_row(row)

    @staticmethod
    def _run_row(row: sqlite3.Row | dict) -> dict:
        run = dict(row)
        run["params"] = json.loads(run["params"] or "{}")
        run["sla_miss_alerted"] = bool(run["sla_miss_alerted"])
        run["_id"] = run["id"]
        return run

    def enqueue_run(
        self,
        job_id: str,
        trigger: str = "manual",
        params: Optional[dict] = None,
        priority: int = 5,
        scheduled_ts: Optional[datetime] = None,
        not_before: Optional[datetime] = None,
        retry_attempt: int = 0,
        exclusive: bool = False,
        run_id: Optional[str] = None,
        pipeline_id: Optional[str] = None,
        pipeline_run_id: Optional[str] = None,
        pipeline_task: Optional[str] = None,
        retry_of: Optional[str] = None,
    ) -> dict:
        """Record a pending run. A pipeline task run names its pipeline run and task; a retry names the run it retries."""
        run_id = run_id or uuid.uuid4().hex
        ts = iso(now_utc())
        with self._tx() as c:
            if not c.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
                raise NotFound(job_id)
            c.execute(
                "INSERT INTO runs (id, job_id, status, trigger, params, priority, scheduled_ts, queued_at, not_before,"
                " retry_attempt, exclusive, pipeline_id, pipeline_run_id, pipeline_task, retry_of)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    job_id,
                    "pending",
                    trigger,
                    _dumps(params or {}),
                    priority,
                    iso(scheduled_ts) if scheduled_ts else None,
                    ts,
                    iso(not_before) if not_before else None,
                    retry_attempt,
                    1 if exclusive else 0,
                    pipeline_id,
                    pipeline_run_id,
                    pipeline_task,
                    retry_of,
                ),
            )
            self._event(c, run_id, "queued", {"trigger": trigger, "retry_attempt": retry_attempt})
        return self.get_run(run_id)

    def retry_of(self, run_id: str) -> Optional[dict]:
        """The run queued as the retry of ``run_id``, if any."""
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM runs WHERE retry_of=? LIMIT 1", (run_id,)).fetchone()
        return self._run_row(row) if row else None

    def find_run(self, run_id: str) -> Optional[dict]:
        try:
            return self.get_run(run_id)
        except NotFound:
            return None

    def claim_run(
        self,
        worker_id: str,
        now: Optional[datetime] = None,
        accept: Optional[Callable[[dict, Optional[dict]], bool]] = None,
        scan: int = 50,
        max_scan: int = 2000,
    ) -> Optional[dict]:
        """Atomically hand the best eligible pending run to ``worker_id`` (or None).

        ``accept(run, job)`` lets the caller veto runs this worker may not take (affinity, capabilities). Candidates
        are read ``scan`` at a time in priority order, each page continuing after the last (priority, queued_at,
        rowid) seen, and the first accepted one is claimed. So a pile of high-priority runs that no worker can take
        doesn't hide the runs behind them; the search stops after ``max_scan`` candidates.
        ``job`` is None when the run's job was deleted (the caller decides how to fail it).
        """
        now = now or now_utc()
        ts = iso(now)
        base = (
            "SELECT r.*, r.rowid AS _rowid, j.definition AS _definition, j.name AS _job_name"
            " FROM runs r LEFT JOIN jobs j ON j.id=r.job_id"
            " WHERE r.status='pending' AND (r.not_before IS NULL OR r.not_before<=?)"
            " AND NOT (r.exclusive=1 AND EXISTS (SELECT 1 FROM runs r2 WHERE r2.job_id=r.job_id"
            " AND r2.status IN ('dispatched','running')))"
        )
        order = " ORDER BY r.priority DESC, r.queued_at, r.rowid LIMIT ?"
        with self._tx() as c:
            checked = 0
            cursor = None
            while True:
                if cursor is None:
                    rows = c.execute(base + order, (ts, scan if accept else 1)).fetchall()
                else:
                    rows = c.execute(
                        base + " AND (r.priority<? OR (r.priority=? AND (r.queued_at>? OR (r.queued_at=? AND r.rowid>?))))"
                        + order,
                        (ts, cursor[0], cursor[0], cursor[1], cursor[1], cursor[2], scan),
                    ).fetchall()
                if not rows:
                    return None
                for cand in rows:
                    checked += 1
                    if accept is not None:
                        job = None
                        if cand["_definition"] is not None:
                            job = json.loads(cand["_definition"])
                            job.update({"_id": cand["job_id"], "name": cand["_job_name"]})
                        if not accept(self._run_row_from(cand), job):
                            continue
                    row = c.execute(
                        "UPDATE runs SET status='dispatched', worker_id=?, dispatched_at=?, queue_latency_ms="
                        " CAST((julianday(?) - julianday(queued_at)) * 86400000 AS INTEGER)"
                        " WHERE id=? AND status='pending' RETURNING *",
                        (worker_id, ts, ts, cand["id"]),
                    ).fetchone()
                    if row:
                        self._event(c, row["id"], "dispatched", {"worker_id": worker_id})
                        return self._run_row(row)
                if accept is None or len(rows) < scan:
                    return None
                if checked >= max_scan:
                    log.warning(
                        "claim_run: worker %s checked %d pending runs and could take none; runs further down wait",
                        worker_id,
                        checked,
                    )
                    return None
                last = rows[-1]
                cursor = (last["priority"], last["queued_at"], last["_rowid"])

    def has_pending(self, now: Optional[datetime] = None) -> bool:
        """Cheap read-only check so idle workers polling for work never take the write lock."""
        with self._reader() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM runs WHERE status='pending' AND (not_before IS NULL OR not_before<=?) LIMIT 1",
                    (iso(now or now_utc()),),
                ).fetchone()
                is not None
            )

    def requeue_run(self, run_id: str, reason: str) -> bool:
        """Put a dispatched (never started) run back to pending, e.g. when its worker vanished."""
        with self._tx() as c:
            n = c.execute(
                "UPDATE runs SET status='pending', worker_id=NULL, dispatched_at=NULL WHERE id=? AND status='dispatched'",
                (run_id,),
            ).rowcount
            if n:
                self._event(c, run_id, "requeued", {"reason": reason})
            return bool(n)

    def start_run(self, run_id: str, log_path: Optional[str] = None) -> None:
        ts = iso(now_utc())
        with self._tx() as c:
            n = c.execute(
                "UPDATE runs SET status='running', start_ts=?, log_path=COALESCE(?, log_path) WHERE id=? AND status='dispatched'",
                (ts, log_path, run_id),
            ).rowcount
            if n == 0:
                raise NotFound(run_id)
            self._event(c, run_id, "started", {})

    def finish_run(
        self,
        run_id: str,
        status: str,
        returncode: Optional[int] = None,
        completion_reason: Optional[str] = None,
        attempt: Optional[int] = None,
        event_type: Optional[str] = None,
        timings: Optional[dict] = None,
    ) -> tuple[dict, bool]:
        """Move a run to a terminal ``status``. Returns ``(run, changed)``.

        The first terminal transition wins; later calls are no-ops with ``changed=False``, so callers
        can run post-run actions (retry, webhooks, dependents) exactly once. ``event_type`` lets the
        audit trail say *how* it ended (``killed``, ``lost``) without a new status.
        """
        if status not in TERMINAL_STATES:
            raise ValueError(f"not a terminal status: {status}")
        end = now_utc()
        with self._tx() as c:
            row = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise NotFound(run_id)
            if row["status"] in TERMINAL_STATES:
                return self._run_row(row), False
            total = None
            if row["start_ts"]:
                total = int((end - datetime.fromisoformat(row["start_ts"])).total_seconds() * 1000)
            c.execute(
                "UPDATE runs SET status=?, returncode=?, completion_reason=?, end_ts=?, total_run_ms=?, followups_pending=1,"
                " attempt=COALESCE(?, attempt), source_fetch_ms=COALESCE(?, source_fetch_ms),"
                " env_prep_ms=COALESCE(?, env_prep_ms) WHERE id=?",
                (
                    status,
                    returncode,
                    completion_reason,
                    iso(end),
                    total,
                    attempt,
                    (timings or {}).get("source_fetch_ms"),
                    (timings or {}).get("env_prep_ms"),
                    run_id,
                ),
            )
            self._event(
                c, run_id, event_type or status, {"status": status, "returncode": returncode, "reason": completion_reason}
            )
        return self.get_run(run_id), True

    FOLLOWUP_MAX_TRIES = 10

    def mark_followups_done(self, run_id: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE runs SET followups_pending=0 WHERE id=?", (run_id,))

    def mark_followups_failed(self, run_id: str) -> int:
        """Count one more failed try at a run's follow-ups (``followups_pending`` counts tries); returns the count."""
        with self._tx() as c:
            row = c.execute(
                "UPDATE runs SET followups_pending=followups_pending+1 WHERE id=? AND followups_pending>0"
                " RETURNING followups_pending",
                (run_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    def runs_with_followups_pending(self, ended_before: Optional[datetime] = None, limit: int = 100) -> list[dict]:
        """Ended runs whose follow-ups haven't all been done (oldest first), optionally only those ended before a time.

        A run whose follow-ups failed ``FOLLOWUP_MAX_TRIES`` times is left out (and logged when it gets there).
        """
        query = "SELECT * FROM runs WHERE followups_pending BETWEEN 1 AND ?"
        args: list[Any] = [self.FOLLOWUP_MAX_TRIES]
        if ended_before is not None:
            query += " AND end_ts<=?"
            args.append(iso(ended_before))
        query += " ORDER BY end_ts LIMIT ?"
        args.append(limit)
        with self._reader() as conn:
            rows = conn.execute(query, args).fetchall()
        return [self._run_row(r) for r in rows]

    def get_run(self, run_id: str) -> dict:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise NotFound(run_id)
        return self._run_row(row)

    def get_run_summary(self, run_id: str) -> dict:
        """Read one status row without deserializing job parameters."""
        with self._reader() as conn:
            row = conn.execute(f"SELECT {_RUN_SUMMARY_COLUMNS} FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(run_id)
        return dict(row)

    def recent_run_summaries(self, limit: int) -> list[dict]:
        """Get the newest metadata rows without loading full run state."""
        with self._reader() as conn:
            rows = conn.execute(
                f"SELECT {_RUN_SUMMARY_COLUMNS} FROM runs ORDER BY queued_at DESC, rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def list_runs(
        self,
        job_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        before: Optional[str] = None,
    ) -> list[dict]:
        """Newest first. ``before`` is a ``queued_at`` cursor (exclusive)."""
        clauses, args = [], []
        if job_id:
            clauses.append("job_id=?")
            args.append(job_id)
        if status:
            clauses.append("status=?")
            args.append(status)
        if before:
            clauses.append("queued_at<?")
            args.append(before)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._reader() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs{where} ORDER BY queued_at DESC, rowid DESC LIMIT ?", (*args, limit)
            ).fetchall()
        return [self._run_row(r) for r in rows]

    def trigger_schedule(
        self,
        job_id: str,
        expected_next_run_at: Optional[str],
        next_schedule: dict,
        ticks: list[dict],
        dropped: Optional[dict] = None,
        skip_if_open: bool = False,
    ) -> Optional[list[dict]]:
        """Atomically fire a job's due ticks and advance its schedule.

        Compare-and-set on ``next_run_at``: if the job was disabled, edited or already advanced since the caller
        planned (e.g. a user ``disable`` racing the trigger loop), nothing happens and ``None`` is returned, so a
        stale plan can neither re-enable a job nor fire a tick twice. Scheduler bookkeeping is *not* a job edit:
        it bumps neither ``updated_at`` nor ``job_versions``. ``ticks`` items: ``{scheduled_ts, priority, exclusive}``.
        """
        created: list[str] = []
        with self._tx() as c:
            row = c.execute("SELECT enabled, next_run_at FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row or not row["enabled"] or row["next_run_at"] != expected_next_run_at:
                return None
            nxt = norm_ts(next_schedule.get("next_run_at"))
            c.execute(
                "UPDATE jobs SET definition=json_set(definition, '$.schedule', json(?)), next_run_at=?, enabled=? WHERE id=?",
                (_dumps(next_schedule), nxt, 1 if next_schedule.get("enabled", True) else 0, job_id),
            )
            if dropped:
                c.execute(
                    "INSERT INTO schedule_events (job_id, ts, type, detail) VALUES (?,?,?,?)",
                    (job_id, iso(now_utc()), "misfire_dropped", _dumps(dropped)),
                )
            for tick in ticks:
                if (
                    skip_if_open
                    and c.execute(
                        "SELECT 1 FROM runs WHERE job_id=? AND status IN ('pending','dispatched','running') LIMIT 1", (job_id,)
                    ).fetchone()
                ):
                    c.execute(
                        "INSERT INTO schedule_events (job_id, ts, type, detail) VALUES (?,?,?,?)",
                        (job_id, iso(now_utc()), "overlap_skipped", _dumps({"tick": tick["scheduled_ts"].isoformat()})),
                    )
                    continue
                run_id = uuid.uuid4().hex
                ts = iso(now_utc())
                c.execute(
                    "INSERT INTO runs (id, job_id, status, trigger, params, priority, scheduled_ts, queued_at, exclusive)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        job_id,
                        "pending",
                        "schedule",
                        _dumps(run_date_params(tick["scheduled_ts"])),
                        tick["priority"],
                        iso(tick["scheduled_ts"]),
                        ts,
                        1 if tick.get("exclusive") else 0,
                    ),
                )
                self._event(c, run_id, "queued", {"trigger": "schedule", "retry_attempt": 0})
                created.append(run_id)
        return [self.get_run(r) for r in created]

    def count_jobs(self) -> int:
        with self._reader() as conn:
            return conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    def upcoming_jobs(self, limit: int = 50) -> list[dict]:
        """Enabled jobs with the soonest ``next_run_at`` (uses the (enabled, next_run_at) index; no JSON scan)."""
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE enabled=1 AND next_run_at IS NOT NULL ORDER BY next_run_at LIMIT ?", (limit,)
            ).fetchall()
        return [self._job_row(r) for r in rows]

    def get_jobs(self, job_ids: list[str]) -> dict[str, dict]:
        """Several jobs in one query (missing ids are simply absent)."""
        ids = list(dict.fromkeys(job_ids))
        if not ids:
            return {}
        with self._reader() as conn:
            rows = conn.execute(f"SELECT * FROM jobs WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        return {r["id"]: self._job_row(r) for r in rows}

    def count_by_status(self) -> dict[str, int]:
        with self._reader() as conn:
            return {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM runs GROUP BY status")}

    def seconds_until_next_due(self, now: Optional[datetime] = None) -> Optional[float]:
        """Seconds until the earliest enabled schedule fires (<= 0 if overdue); None if nothing is scheduled."""
        with self._reader() as conn:
            row = conn.execute(
                "SELECT MIN(t) AS t FROM (SELECT MIN(next_run_at) AS t FROM jobs WHERE enabled=1 AND next_run_at IS NOT NULL"
                " UNION ALL SELECT MIN(next_run_at) FROM pipelines WHERE next_run_at IS NOT NULL)"
            ).fetchone()
        if not row or not row["t"]:
            return None
        return (datetime.fromisoformat(row["t"]) - (now or now_utc())).total_seconds()

    def count_runs(self, status: str) -> int:
        with self._reader() as conn:
            return conn.execute("SELECT COUNT(*) FROM runs WHERE status=?", (status,)).fetchone()[0]

    def open_run_count(self, job_id: str) -> int:
        """Runs of ``job_id`` that are pending, dispatched or running."""
        with self._reader() as conn:
            return conn.execute(
                f"SELECT COUNT(*) FROM runs WHERE job_id=? AND status IN ({','.join('?' * len(OPEN_STATUSES))})",
                (job_id, *OPEN_STATUSES),
            ).fetchone()[0]

    def running_runs(self) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute("SELECT * FROM runs WHERE status='running'").fetchall()
        return [self._run_row(r) for r in rows]

    def active_run_ids(self) -> list[str]:
        """Runs a worker has taken (dispatched/running) but not finished."""
        with self._reader() as conn:
            return [r["id"] for r in conn.execute("SELECT id FROM runs WHERE status IN ('dispatched','running')")]

    def mark_sla_alerted(self, run_id: str) -> bool:
        """Set ``sla_miss_alerted`` once; True only for the caller that flipped it."""
        with self._tx() as c:
            return c.execute("UPDATE runs SET sla_miss_alerted=1 WHERE id=? AND sla_miss_alerted=0", (run_id,)).rowcount == 1

    def upsert_artifact(self, name: str, run_id: str, job_id: str, metadata: dict) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO artifacts (name, last_updated, last_run_id, last_job_id, metadata) VALUES (?,?,?,?,?)"
                " ON CONFLICT(name) DO UPDATE SET last_updated=excluded.last_updated, last_run_id=excluded.last_run_id,"
                " last_job_id=excluded.last_job_id, metadata=excluded.metadata",
                (name, iso(now_utc()), run_id, job_id, _dumps(metadata or {})),
            )

    @staticmethod
    def _artifact_row(row: sqlite3.Row) -> dict:
        a = dict(row)
        a["metadata"] = json.loads(a["metadata"] or "{}")
        return a

    def get_artifact(self, name: str) -> dict:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM artifacts WHERE name=?", (name,)).fetchone()
        if not row:
            raise NotFound(name)
        return self._artifact_row(row)

    def list_artifacts(self, limit: int = 200) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute("SELECT * FROM artifacts ORDER BY last_updated DESC LIMIT ?", (limit,)).fetchall()
        return [self._artifact_row(r) for r in rows]

    def find_artifact_subscribers(self, name: str) -> list[dict]:
        """Enabled jobs whose ``triggers_on_artifacts`` contains ``name``."""
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT j.* FROM jobs j WHERE j.enabled=1 AND EXISTS ("
                " SELECT 1 FROM json_each(j.definition, '$.triggers_on_artifacts') t WHERE t.value=?)",
                (name,),
            ).fetchall()
        return [self._job_row(r) for r in rows]

    def find_dependents(self, job_id: str) -> list[dict]:
        """Enabled jobs whose ``depends_on`` contains ``job_id``."""
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT j.* FROM jobs j WHERE j.enabled=1 AND EXISTS ("
                " SELECT 1 FROM json_each(j.definition, '$.depends_on') d WHERE d.value=?)",
                (job_id,),
            ).fetchall()
        return [self._job_row(r) for r in rows]

    def purge_runs_before(self, cutoff: datetime) -> list[str]:
        """Delete finished runs (and their events) that ended before ``cutoff``; return the run ids."""
        with self._tx() as c:
            ids = [
                r["id"]
                for r in c.execute(
                    "SELECT id FROM runs WHERE end_ts IS NOT NULL AND end_ts<?"
                    f" AND status IN ({','.join('?' * len(TERMINAL_STATES))})",
                    (iso(cutoff), *TERMINAL_STATES),
                )
            ]
            for run_id in ids:
                c.execute("DELETE FROM run_events WHERE run_id=?", (run_id,))
                c.execute("DELETE FROM runs WHERE id=?", (run_id,))
            c.execute("DELETE FROM schedule_events WHERE ts<?", (iso(cutoff),))
            c.execute(
                "DELETE FROM pipeline_runs WHERE finished_ts IS NOT NULL AND finished_ts<?"
                " AND status IN ('success','failed','cancelled')",
                (iso(cutoff),),
            )
        return ids

    # -------------------------------------------------------------- pipelines
    @staticmethod
    def _pipeline_row(row: sqlite3.Row) -> dict:
        doc = json.loads(row["definition"])
        doc.update(
            {
                "_id": row["id"],
                "name": row["name"],
                "domain": "prod",
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
        return doc

    def save_pipeline(self, doc: dict, pipeline_id: Optional[str] = None) -> tuple[dict, bool]:
        """Create the pipeline, or replace the definition of ``pipeline_id``. Returns ``(pipeline, created)``."""
        ts = iso(now_utc())
        body = {k: v for k, v in doc.items() if k not in ("_id", "id", "created_at", "updated_at", "domain")}
        name = body.get("name")
        next_run = norm_ts((body.get("schedule") or {}).get("next_run_at"))
        try:
            with self._tx() as c:
                if pipeline_id is None:
                    pipeline_id = uuid.uuid4().hex
                    c.execute(
                        "INSERT INTO pipelines (id, name, definition, next_run_at, created_at, updated_at)"
                        " VALUES (?,?,?,?,?,?)",
                        (pipeline_id, name, _dumps(body), next_run, ts, ts),
                    )
                    created = True
                else:
                    n = c.execute(
                        "UPDATE pipelines SET name=?, definition=?, next_run_at=?, updated_at=? WHERE id=?",
                        (name, _dumps(body), next_run, ts, pipeline_id),
                    ).rowcount
                    if not n:
                        raise NotFound(pipeline_id)
                    created = False
        except sqlite3.IntegrityError as exc:
            if "pipelines.name" in str(exc):
                raise DuplicateJobName(name) from exc
            raise
        return self.get_pipeline(pipeline_id), created

    def get_pipeline(self, ref: str) -> dict:
        """A pipeline by id or by name."""
        with self._reader() as conn:
            row = conn.execute(
                "SELECT * FROM pipelines WHERE id=? OR name=? ORDER BY id=? DESC LIMIT 1", (ref, ref, ref)
            ).fetchone()
        if not row:
            raise NotFound(ref)
        return self._pipeline_row(row)

    def list_pipelines(self) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute("SELECT * FROM pipelines ORDER BY name").fetchall()
        return [self._pipeline_row(r) for r in rows]

    def delete_pipeline(self, pipeline_id: str) -> None:
        with self._tx() as c:
            if c.execute("DELETE FROM pipelines WHERE id=?", (pipeline_id,)).rowcount == 0:
                raise NotFound(pipeline_id)

    @staticmethod
    def _pipeline_names_using_job(conn: sqlite3.Connection, job_id: str) -> list[str]:
        rows = conn.execute(
            "SELECT p.name FROM pipelines p WHERE EXISTS ("
            " SELECT 1 FROM json_each(p.definition, '$.tasks') t WHERE json_extract(t.value, '$.job_id')=?)"
            " ORDER BY p.name",
            (job_id,),
        ).fetchall()
        return [r["name"] for r in rows]

    def pipelines_using_job(self, job_id: str) -> list[str]:
        """Names of the pipelines with a task that runs ``job_id``."""
        with self._reader() as conn:
            return self._pipeline_names_using_job(conn, job_id)

    def due_pipelines(self, now: datetime) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT * FROM pipelines WHERE next_run_at IS NOT NULL AND next_run_at<=? ORDER BY next_run_at", (iso(now),)
            ).fetchall()
        return [self._pipeline_row(r) for r in rows]

    def advance_pipeline_schedule(self, pipeline_id: str, expected_next_run_at: Optional[str], next_schedule: dict) -> bool:
        """Compare-and-set a pipeline's schedule after its due ticks were planned (as ``trigger_schedule`` does for jobs)."""
        with self._tx() as c:
            return bool(
                c.execute(
                    "UPDATE pipelines SET definition=json_set(definition, '$.schedule', json(?)), next_run_at=?"
                    " WHERE id=? AND next_run_at IS ?",
                    (_dumps(next_schedule), norm_ts(next_schedule.get("next_run_at")), pipeline_id, expected_next_run_at),
                ).rowcount
            )

    _PIPELINE_RUN_JSON = ("params", "spec", "tasks")

    @classmethod
    def _pipeline_run_row(cls, row: sqlite3.Row) -> dict:
        doc = dict(row)
        for key in cls._PIPELINE_RUN_JSON:
            doc[key] = json.loads(doc[key] or "{}")
        doc["_id"] = doc["id"]
        doc["domain"] = "prod"
        return doc

    def insert_pipeline_run(self, doc: dict) -> None:
        cols = [
            "id", "pipeline_id", "pipeline_name", "status", "trigger", "params", "tick_ts", "execution_date",
            "created_ts", "started_ts", "finished_ts", "rerun_count", "spec", "tasks",
        ]  # fmt: skip
        values = [_dumps(doc[k]) if k in self._PIPELINE_RUN_JSON else doc.get(k) for k in cols]
        with self._tx() as c:
            c.execute(f"INSERT INTO pipeline_runs ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", values)

    def update_pipeline_run(self, pipeline_run_id: str, fields: dict) -> None:
        """Set columns of a pipeline run. Callers serialise updates through ``self.lock``."""
        names = list(fields)
        values = [_dumps(fields[k]) if k in self._PIPELINE_RUN_JSON else fields[k] for k in names]
        with self._tx() as c:
            c.execute(
                f"UPDATE pipeline_runs SET {', '.join(f'{n}=?' for n in names)} WHERE id=?", (*values, pipeline_run_id)
            )

    def get_pipeline_run(self, pipeline_run_id: str) -> dict:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM pipeline_runs WHERE id=?", (pipeline_run_id,)).fetchone()
        if not row:
            raise NotFound(pipeline_run_id)
        return self._pipeline_run_row(row)

    def list_pipeline_runs(
        self, pipeline_id: Optional[str] = None, status: Optional[str] = None, limit: int = 50, oldest_first: bool = False
    ) -> list[dict]:
        clauses, args = [], []
        if pipeline_id:
            clauses.append("pipeline_id=?")
            args.append(pipeline_id)
        if status:
            clauses.append("status=?")
            args.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        order = "ASC" if oldest_first else "DESC"
        with self._reader() as conn:
            rows = conn.execute(
                f"SELECT * FROM pipeline_runs{where} ORDER BY created_ts {order}, rowid {order} LIMIT ?", (*args, limit)
            ).fetchall()
        return [self._pipeline_run_row(r) for r in rows]

    def count_pipeline_runs(self, pipeline_id: str, status: str) -> int:
        with self._reader() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM pipeline_runs WHERE pipeline_id=? AND status=?", (pipeline_id, status)
            ).fetchone()[0]

    @property
    def lock(self) -> threading.RLock:
        """Held around a read-modify-write of a pipeline run so the daemon's threads never interleave one."""
        return self._lock

    def recover_orphans(self, reason: str = "lost: daemon restarted while the run was active") -> list[dict]:
        """Fail runs left dispatched/running with no live owner; returns the runs that were changed."""
        changed = []
        for run_id in self.active_run_ids():
            run, did = self.finish_run(run_id, "failed", completion_reason=reason, event_type="lost")
            if did:
                changed.append(run)
        return changed

    # ----------------------------------------------------------------- events
    def _event(self, c: sqlite3.Connection, run_id: str, type_: str, detail: dict) -> None:
        c.execute(
            "INSERT INTO run_events (run_id, ts, type, detail) VALUES (?,?,?,?)",
            (run_id, iso(now_utc()), type_, _dumps(detail)),
        )

    def add_event(self, run_id: str, type_: str, detail: Optional[dict] = None) -> None:
        with self._tx() as c:
            self._event(c, run_id, type_, detail or {})

    def add_schedule_event(self, job_id: str, type_: str, detail: Optional[dict] = None) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO schedule_events (job_id, ts, type, detail) VALUES (?,?,?,?)",
                (job_id, iso(now_utc()), type_, _dumps(detail or {})),
            )

    def list_schedule_events(self, job_id: str) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute("SELECT ts, type, detail FROM schedule_events WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
        return [{"ts": r["ts"], "type": r["type"], "detail": json.loads(r["detail"])} for r in rows]

    def list_events(self, run_id: str) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute("SELECT ts, type, detail FROM run_events WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        return [{"ts": r["ts"], "type": r["type"], "detail": json.loads(r["detail"])} for r in rows]

    # ---------------------------------------------------------------- workers
    def register_worker(
        self,
        worker_id: str,
        pid: Optional[int],
        max_concurrency: int = 1,
        tags: Optional[list] = None,
        capabilities: Optional[list] = None,
        meta: Optional[dict] = None,
    ) -> None:
        ts = iso(now_utc())
        with self._tx() as c:
            c.execute(
                "INSERT INTO workers (id, pid, started_at, last_heartbeat, state, max_concurrency, tags, capabilities, meta)"
                " VALUES (?,?,?,?, 'online', ?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET pid=excluded.pid, started_at=excluded.started_at,"
                " last_heartbeat=excluded.last_heartbeat, max_concurrency=excluded.max_concurrency,"
                " tags=excluded.tags, capabilities=excluded.capabilities, meta=excluded.meta,"
                " state=CASE WHEN workers.state='offline' THEN 'online' ELSE workers.state END",
                (worker_id, pid, ts, ts, max_concurrency, _dumps(tags or []), _dumps(capabilities or []), _dumps(meta or {})),
            )

    def get_worker(self, worker_id: str) -> dict:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
        if not row:
            raise NotFound(worker_id)
        return self._worker_row(row)

    @staticmethod
    def _worker_row(row: sqlite3.Row) -> dict:
        w = dict(row)
        w["tags"] = json.loads(w["tags"])
        w["capabilities"] = json.loads(w["capabilities"])
        w["meta"] = json.loads(w["meta"] or "{}")
        return w

    def stale_workers(self, cutoff: datetime) -> list[dict]:
        """Workers whose last heartbeat is older than ``cutoff`` (regardless of operator-set state)."""
        with self._reader() as conn:
            rows = conn.execute("SELECT * FROM workers WHERE last_heartbeat<?", (iso(cutoff),)).fetchall()
        return [self._worker_row(r) for r in rows]

    def delete_worker(self, worker_id: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM workers WHERE id=?", (worker_id,))

    def worker_runs(self, worker_id: str, statuses: tuple[str, ...] = ("dispatched", "running")) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs WHERE worker_id=? AND status IN ({','.join('?' * len(statuses))})", (worker_id, *statuses)
            ).fetchall()
        return [self._run_row(r) for r in rows]

    def heartbeat(self, worker_id: str) -> None:
        with self._tx() as c:
            if c.execute("UPDATE workers SET last_heartbeat=? WHERE id=?", (iso(now_utc()), worker_id)).rowcount == 0:
                raise NotFound(worker_id)

    def set_worker_state(self, worker_id: str, state: str) -> None:
        with self._tx() as c:
            if c.execute("UPDATE workers SET state=? WHERE id=?", (state, worker_id)).rowcount == 0:
                raise NotFound(worker_id)

    def list_workers(self) -> list[dict]:
        with self._reader() as conn:
            rows = conn.execute("SELECT * FROM workers ORDER BY id").fetchall()
        return [self._worker_row(r) for r in rows]
