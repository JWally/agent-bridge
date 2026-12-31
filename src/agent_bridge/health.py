from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Escalating cooldown ladder for repeated circuit-breaker trips:
# 1st trip: 1 min, 2nd trip: 5 min, 3rd+ trip: 30 min.
BACKOFF_SECONDS = (60, 300, 1800)
DEFAULT_SOFT_TRIP_AFTER = 3

# Failure classifiers separating temporary RPM/TPM throttling from hard quota/auth errors.
_TRANSIENT_RATE_LIMIT_RE = re.compile(
    r"(rate[\s_-]*limit|too many requests|requests per (minute|second)|"
    r"tokens per minute|tpm quota|rpm quota|model_cooldown|cooling down|"
    r"GenerateRequestsPerMinute)",
    re.IGNORECASE,
)

_HARD_QUOTA_RE = re.compile(
    r"(insufficient_quota|exceeded your current quota|billing_not_active|"
    r"billing_hard_limit_reached|credit balance is too low|insufficient funds|"
    r"daily usage quota|weekly limit|five[- ]hour limit|5[- ]hour limit|"
    r"usage limit reached|out of credits|quota has been exhausted|"
    r"payment required|\bstatus\s*402\b|\bhttp\s*402\b)",
    re.IGNORECASE,
)

_HARD_AUTH_RE = re.compile(
    r"(invalid api key|invalid_api_key|authentication failed|unauthorized|"
    r"not logged in|login required|\bstatus\s*401\b|\bhttp\s*401\b)",
    re.IGNORECASE,
)

_SOFT_TRANSIENT_RE = re.compile(
    r"(\bstatus\s*(429|500|502|503|504)\b|\bhttp\s*(429|500|502|503|504)\b|"
    r"service unavailable|bad gateway|gateway timeout|overloaded|"
    r"connection reset|timed out|econnreset|etimedout)",
    re.IGNORECASE,
)


def classify_failure(
    stderr: str, stdout: str = "", exit_code: int | None = None
) -> tuple[str, str]:
    """Classify a worker failure into ('hard' | 'soft' | 'none', reason).

    - 'hard': true quota/billing exhaustion or broken auth (trips breaker immediately)
    - 'soft': temporary rate-limit, 5xx, or transport error (trips after 3 in a row)
    - 'none': normal task failure (e.g. test failure or bad prompt), does not trip breaker
    """
    if exit_code == 0:
        return ("none", "")

    combined = f"{stderr}\n{stdout}".strip()
    if not combined:
        return ("none", "")

    # Check auth first.
    if _HARD_AUTH_RE.search(combined):
        return ("hard", "authentication/credentials failure")

    # Distinguish true quota exhaustion from temporary RPM/TPM rate limits.
    is_transient_rl = bool(_TRANSIENT_RATE_LIMIT_RE.search(combined))
    if _HARD_QUOTA_RE.search(combined) and not is_transient_rl:
        return ("hard", "quota or credit limit exhausted")

    # RESOURCE_EXHAUSTED is hard quota unless accompanied by rate-limit/RPM/TPM text.
    if "RESOURCE_EXHAUSTED" in combined:
        if is_transient_rl:
            return ("soft", "temporary rate limit (RESOURCE_EXHAUSTED)")
        return ("hard", "RESOURCE_EXHAUSTED (quota)")

    if is_transient_rl or _SOFT_TRANSIENT_RE.search(combined):
        return ("soft", "transient rate-limit or upstream error")

    return ("none", "")


@dataclass
class HealthState:
    backend: str
    fails: int = 0
    trips: int = 0
    open_until: float = 0.0  # unix epoch seconds
    last_error: str = ""
    last_at: str = ""

    def is_open(self, now: float | None = None) -> bool:
        now_ts = time.time() if now is None else now
        return now_ts < self.open_until

    def to_public_dict(self, now: float | None = None) -> dict[str, Any]:
        now_ts = time.time() if now is None else now
        is_open = self.is_open(now_ts)
        open_until_iso = (
            datetime.fromtimestamp(self.open_until, tz=UTC).isoformat(
                timespec="seconds"
            )
            if self.open_until > 0
            else ""
        )
        return {
            "backend": self.backend,
            "status": "cooling_down" if is_open else "healthy",
            "fails": self.fails,
            "trips": self.trips,
            "open_until": open_until_iso if is_open else "",
            "cooldown_remaining_seconds": max(0, int(self.open_until - now_ts)) if is_open else 0,
            "last_error": self.last_error,
            "last_at": self.last_at,
        }


class HealthRegistry:
    """SQLite-persisted circuit-breaker registry shared across orchestrator sessions."""

    def __init__(
        self,
        db_path: Path,
        *,
        soft_trip_after: int = DEFAULT_SOFT_TRIP_AFTER,
        backoff_seconds: tuple[int, ...] = BACKOFF_SECONDS,
    ) -> None:
        self.db_path = db_path
        self.soft_trip_after = soft_trip_after
        self.backoff_seconds = backoff_seconds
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
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS backend_health (
                    backend TEXT PRIMARY KEY,
                    fails INTEGER NOT NULL DEFAULT 0,
                    trips INTEGER NOT NULL DEFAULT 0,
                    open_until REAL NOT NULL DEFAULT 0.0,
                    last_error TEXT NOT NULL DEFAULT '',
                    last_at TEXT NOT NULL DEFAULT ''
                )
                """
            )

    def get(self, backend: str) -> HealthState:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM backend_health WHERE backend = ?", (backend,)
            ).fetchone()
        if row is None:
            return HealthState(backend=backend)
        return HealthState(**dict(row))

    def is_open(self, backend: str, now: float | None = None) -> bool:
        return self.get(backend).is_open(now=now)

    def record_success(self, backend: str) -> None:
        with self._session() as conn:
            conn.execute("DELETE FROM backend_health WHERE backend = ?", (backend,))

    def reset(self, backend: str) -> None:
        self.record_success(backend)

    def record_failure(
        self,
        backend: str,
        error_msg: str,
        *,
        hard: bool,
        now: float | None = None,
    ) -> tuple[bool, HealthState]:
        now_ts = time.time() if now is None else now
        now_iso = datetime.fromtimestamp(now_ts, tz=UTC).isoformat(
            timespec="seconds"
        )
        st = self.get(backend)
        st.fails += 1
        st.last_error = error_msg[:400]
        st.last_at = now_iso

        tripped = False
        if hard or (self.soft_trip_after > 0 and st.fails >= self.soft_trip_after):
            st.trips += 1
            idx = min(st.trips - 1, len(self.backoff_seconds) - 1)
            st.open_until = now_ts + self.backoff_seconds[idx]
            st.fails = 0
            tripped = True

        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO backend_health (backend, fails, trips, open_until, last_error, last_at)
                VALUES (:backend, :fails, :trips, :open_until, :last_error, :last_at)
                ON CONFLICT(backend) DO UPDATE SET
                    fails = excluded.fails,
                    trips = excluded.trips,
                    open_until = excluded.open_until,
                    last_error = excluded.last_error,
                    last_at = excluded.last_at
                """,
                asdict(st),
            )
        return tripped, st

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM backend_health").fetchall()
        now_ts = time.time()
        return {
            row["backend"]: HealthState(**dict(row)).to_public_dict(now=now_ts)
            for row in rows
        }
