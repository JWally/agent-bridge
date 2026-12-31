from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_UPDATABLE_COLUMNS = frozenset(
    {
        "backend",
        "harness",
        "tier",
        "model",
        "prompt",
        "cwd",
        "repo_root",
        "worktree_path",
        "branch",
        "session_id",
        "status",
        "exit_code",
        "summary",
        "error",
        "stdout_log",
        "stderr_log",
        "turns",
        "updated_at",
    }
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def default_data_dir() -> Path:
    env_dir = os.environ.get("AGENT_BRIDGE_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg).expanduser() / "agent-bridge"
    return Path.home() / ".local" / "share" / "agent-bridge"


@dataclass
class JobRecord:
    job_id: str
    backend: str
    harness: str
    tier: str
    model: str
    prompt: str
    cwd: str
    repo_root: str = ""
    worktree_path: str = ""
    branch: str = ""
    session_id: str = ""
    status: str = "queued"  # queued | running | completed | failed | timed_out
    exit_code: int | None = None
    summary: str = ""
    error: str = ""
    stdout_log: str = ""
    stderr_log: str = ""
    turns: int = 1
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class JobStore:
    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            env_db = os.environ.get("AGENT_BRIDGE_DB")
            if env_db:
                self.db_path = Path(env_db).expanduser()
            else:
                self.db_path = default_data_dir() / "state.db"
        else:
            self.db_path = Path(db_path).expanduser()

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.logs_dir = self.db_path.parent / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._session() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    backend TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    repo_root TEXT NOT NULL DEFAULT '',
                    worktree_path TEXT NOT NULL DEFAULT '',
                    branch TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    exit_code INTEGER,
                    summary TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    stdout_log TEXT NOT NULL DEFAULT '',
                    stderr_log TEXT NOT NULL DEFAULT '',
                    turns INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_updated_at ON jobs(updated_at DESC)"
            )

    def create_job(self, job: JobRecord) -> JobRecord:
        now = utc_now_iso()
        job.created_at = job.created_at or now
        job.updated_at = job.updated_at or now
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, backend, harness, tier, model, prompt, cwd,
                    repo_root, worktree_path, branch, session_id, status,
                    exit_code, summary, error, stdout_log, stderr_log,
                    turns, created_at, updated_at
                ) VALUES (
                    :job_id, :backend, :harness, :tier, :model, :prompt, :cwd,
                    :repo_root, :worktree_path, :branch, :session_id, :status,
                    :exit_code, :summary, :error, :stdout_log, :stderr_log,
                    :turns, :created_at, :updated_at
                )
                """,
                job.to_dict(),
            )
        return job

    def update_job(self, job_id: str, **fields: Any) -> JobRecord:
        if not fields:
            job = self.get_job(job_id)
            if job is None:
                raise KeyError(f"Job '{job_id}' not found")
            return job

        invalid = set(fields) - _UPDATABLE_COLUMNS
        if invalid:
            raise ValueError(f"Unsupported job column(s): {sorted(invalid)}")

        fields["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{col} = :{col}" for col in fields)
        params = dict(fields)
        params["job_id"] = job_id

        with self._session() as conn:
            cur = conn.execute(
                f"UPDATE jobs SET {assignments} WHERE job_id = :job_id",
                params,
            )
            if cur.rowcount == 0:
                raise KeyError(f"Job '{job_id}' not found")
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(f"Job '{job_id}' not found after update")
        return job

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None:
            return None
        return JobRecord(**dict(row))

    def list_jobs(
        self, *, status: str | None = None, limit: int = 20
    ) -> list[JobRecord]:
        limit = max(1, min(int(limit), 200))
        with self._session() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [JobRecord(**dict(r)) for r in rows]
