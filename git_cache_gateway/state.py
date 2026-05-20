from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config
from .metrics import RecentJobRecord
from .urlmap import RepoMapping

LOG = logging.getLogger("git-cache-gateway.state")


@dataclass(frozen=True)
class MirrorStatusRecord:
    cache_key: str
    remote: str
    provider: str
    gitlab_url: str | None
    healthy: bool
    last_reason: str | None
    last_success_at: float | None
    last_failure_at: float | None
    last_error: str | None
    last_duration_seconds: float | None
    updated_at: float

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        return {
            "key": self.cache_key,
            "remote": self.remote,
            "provider": self.provider,
            "gitlab_url": self.gitlab_url,
            "healthy": self.healthy,
            "last_reason": self.last_reason,
            "last_success_at": self.last_success_at,
            "last_failure_at": self.last_failure_at,
            "last_error": self.last_error,
            "last_duration_seconds": self.last_duration_seconds,
            "updated_at": self.updated_at,
            "updated_age_seconds": max(0.0, now - self.updated_at),
        }


class GatewayState:
    """Small persistence boundary for operational gateway state.

    Implementations must never be required for the Git data path to function.
    Scheduler callers catch/log state errors so a broken state DB does not break
    clone/proxy/mirror behavior.
    """

    enabled = False

    def record_job_submitted(self, mapping: RepoMapping, *, reason: str, submitted_at: float) -> int | None:
        return None

    def record_job_started(self, job_id: int | None, *, started_at: float) -> None:
        return None

    def record_job_completed(
        self,
        job_id: int | None,
        *,
        finished_at: float,
        elapsed_seconds: float | None,
        gitlab_url: str | None,
    ) -> None:
        return None

    def record_job_failed(
        self,
        job_id: int | None,
        *,
        finished_at: float,
        elapsed_seconds: float | None,
        error: str,
    ) -> None:
        return None

    def list_failed_jobs(
        self,
        *,
        limit: int = 25,
        url: str | None = None,
        key: str | None = None,
        provider: str | None = None,
    ) -> list[RecentJobRecord]:
        return []

    def list_completed_jobs(self, *, limit: int = 25) -> list[RecentJobRecord]:
        return []

    def list_mirror_status(
        self,
        *,
        limit: int | None = 25,
        unhealthy_only: bool = False,
        healthy_only: bool = False,
        provider: str | None = None,
        stale_seconds: float | None = None,
        search: str | None = None,
    ) -> list[MirrorStatusRecord]:
        return []

    def upsert_mirror_discovered(
        self,
        mapping: RepoMapping,
        *,
        healthy: bool | None,
        error: str | None,
        reason: str = "sync-state",
        updated_at: float | None = None,
    ) -> str:
        return "disabled"

    def close(self) -> None:
        return None


class NoOpGatewayState(GatewayState):
    enabled = False


class SQLiteGatewayState(GatewayState):
    enabled = True

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mirror_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cache_key TEXT NOT NULL,
                    remote_url TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL,
                    submitted_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    elapsed_seconds REAL,
                    gitlab_url TEXT,
                    error TEXT
                )
                """
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_mirror_jobs_status_finished ON mirror_jobs(status, finished_at)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_mirror_jobs_key ON mirror_jobs(cache_key)")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mirror_status (
                    cache_key TEXT PRIMARY KEY,
                    remote_url TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    gitlab_url TEXT,
                    last_reason TEXT,
                    last_success_at REAL,
                    last_failure_at REAL,
                    last_error TEXT,
                    last_duration_seconds REAL,
                    healthy INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                )
                """
            )

    def record_job_submitted(self, mapping: RepoMapping, *, reason: str, submitted_at: float) -> int | None:
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO mirror_jobs(cache_key, remote_url, provider, reason, status, submitted_at, gitlab_url)
                VALUES (?, ?, ?, ?, 'submitted', ?, ?)
                """,
                (mapping.cache_key, mapping.remote_url, mapping.provider, reason, submitted_at, mapping.gitlab_http_url),
            )
            self._upsert_status(
                cache_key=mapping.cache_key,
                remote_url=mapping.remote_url,
                provider=mapping.provider,
                gitlab_url=mapping.gitlab_http_url,
                last_reason=reason,
                healthy=None,
                updated_at=submitted_at,
            )
            return int(cur.lastrowid)

    def record_job_started(self, job_id: int | None, *, started_at: float) -> None:
        if job_id is None:
            return
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE mirror_jobs SET status='running', started_at=? WHERE id=?",
                (started_at, job_id),
            )

    def record_job_completed(
        self,
        job_id: int | None,
        *,
        finished_at: float,
        elapsed_seconds: float | None,
        gitlab_url: str | None,
    ) -> None:
        if job_id is None:
            return
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE mirror_jobs
                SET status='success', finished_at=?, elapsed_seconds=?, gitlab_url=?, error=NULL
                WHERE id=?
                """,
                (finished_at, elapsed_seconds, gitlab_url, job_id),
            )
            row = self._conn.execute("SELECT * FROM mirror_jobs WHERE id=?", (job_id,)).fetchone()
            if row:
                self._upsert_status(
                    cache_key=row["cache_key"],
                    remote_url=row["remote_url"],
                    provider=row["provider"],
                    gitlab_url=gitlab_url or row["gitlab_url"],
                    last_reason=row["reason"],
                    last_success_at=finished_at,
                    last_error="",
                    last_duration_seconds=elapsed_seconds,
                    healthy=True,
                    updated_at=finished_at,
                )

    def record_job_failed(
        self,
        job_id: int | None,
        *,
        finished_at: float,
        elapsed_seconds: float | None,
        error: str,
    ) -> None:
        if job_id is None:
            return
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE mirror_jobs
                SET status='failed', finished_at=?, elapsed_seconds=?, error=?
                WHERE id=?
                """,
                (finished_at, elapsed_seconds, error, job_id),
            )
            row = self._conn.execute("SELECT * FROM mirror_jobs WHERE id=?", (job_id,)).fetchone()
            if row:
                self._upsert_status(
                    cache_key=row["cache_key"],
                    remote_url=row["remote_url"],
                    provider=row["provider"],
                    gitlab_url=row["gitlab_url"],
                    last_reason=row["reason"],
                    last_failure_at=finished_at,
                    last_error=error,
                    last_duration_seconds=elapsed_seconds,
                    healthy=False,
                    updated_at=finished_at,
                )

    def _upsert_status(
        self,
        *,
        cache_key: str,
        remote_url: str,
        provider: str,
        gitlab_url: str | None,
        last_reason: str | None = None,
        last_success_at: float | None = None,
        last_failure_at: float | None = None,
        last_error: str | None = None,
        last_duration_seconds: float | None = None,
        healthy: bool | None = None,
        updated_at: float,
    ) -> None:
        current = self._conn.execute("SELECT * FROM mirror_status WHERE cache_key=?", (cache_key,)).fetchone()
        if current is None:
            self._conn.execute(
                """
                INSERT INTO mirror_status(
                    cache_key, remote_url, provider, gitlab_url, last_reason,
                    last_success_at, last_failure_at, last_error, last_duration_seconds,
                    healthy, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cache_key,
                    remote_url,
                    provider,
                    gitlab_url,
                    last_reason,
                    last_success_at,
                    last_failure_at,
                    last_error,
                    last_duration_seconds,
                    1 if healthy else 0,
                    updated_at,
                ),
            )
            return

        self._conn.execute(
            """
            UPDATE mirror_status
            SET remote_url=?, provider=?, gitlab_url=COALESCE(?, gitlab_url),
                last_reason=COALESCE(?, last_reason),
                last_success_at=COALESCE(?, last_success_at),
                last_failure_at=COALESCE(?, last_failure_at),
                last_error=CASE WHEN ? IS NULL THEN last_error ELSE ? END,
                last_duration_seconds=COALESCE(?, last_duration_seconds),
                healthy=COALESCE(?, healthy),
                updated_at=?
            WHERE cache_key=?
            """,
            (
                remote_url,
                provider,
                gitlab_url,
                last_reason,
                last_success_at,
                last_failure_at,
                last_error,
                last_error,
                last_duration_seconds,
                None if healthy is None else (1 if healthy else 0),
                updated_at,
                cache_key,
            ),
        )

    def list_failed_jobs(
        self,
        *,
        limit: int = 25,
        url: str | None = None,
        key: str | None = None,
        provider: str | None = None,
    ) -> list[RecentJobRecord]:
        clauses = ["status='failed'"]
        params: list[Any] = []
        if url:
            clauses.append("remote_url=?")
            params.append(url)
        if key:
            clauses.append("cache_key=?")
            params.append(key)
        if provider:
            clauses.append("provider=?")
            params.append(provider.lower())
        params.append(max(1, int(limit)))
        sql = (
            "SELECT * FROM mirror_jobs WHERE "
            + " AND ".join(clauses)
            + " ORDER BY finished_at DESC, id DESC LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._job_from_row(row, result="failed") for row in rows]

    def list_completed_jobs(self, *, limit: int = 25) -> list[RecentJobRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM mirror_jobs WHERE status='success' ORDER BY finished_at DESC, id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._job_from_row(row, result="success") for row in rows]

    def list_mirror_status(
        self,
        *,
        limit: int | None = 25,
        unhealthy_only: bool = False,
        healthy_only: bool = False,
        provider: str | None = None,
        stale_seconds: float | None = None,
        search: str | None = None,
    ) -> list[MirrorStatusRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if unhealthy_only and healthy_only:
            raise ValueError("unhealthy_only and healthy_only cannot both be true")
        if unhealthy_only:
            clauses.append("healthy=0")
        if healthy_only:
            clauses.append("healthy=1")
        if provider:
            clauses.append("provider=?")
            params.append(provider.lower())
        if stale_seconds is not None and stale_seconds > 0:
            clauses.append("updated_at <= ?")
            params.append(time.time() - float(stale_seconds))
        if search:
            pattern = f"%{search.lower()}%"
            clauses.append("(LOWER(cache_key) LIKE ? OR LOWER(remote_url) LIKE ? OR LOWER(COALESCE(gitlab_url, '')) LIKE ?)")
            params.extend([pattern, pattern, pattern])

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = "SELECT * FROM mirror_status" + where + " ORDER BY provider ASC, remote_url ASC"
        if limit is not None and int(limit) > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._status_from_row(row) for row in rows]

    def upsert_mirror_discovered(
        self,
        mapping: RepoMapping,
        *,
        healthy: bool | None,
        error: str | None,
        reason: str = "sync-state",
        updated_at: float | None = None,
    ) -> str:
        """Insert/update mirror_status from GitLab-discovered mirrors.

        This is used to rebuild SQLite state after state.db is deleted while
        the GitLab mirror registry still exists. It deliberately does not
        create a mirror_jobs row because no mirror operation happened.
        """
        now = time.time() if updated_at is None else updated_at
        with self._lock, self._conn:
            current = self._conn.execute(
                "SELECT cache_key FROM mirror_status WHERE cache_key=?",
                (mapping.cache_key,),
            ).fetchone()
            self._upsert_status(
                cache_key=mapping.cache_key,
                remote_url=mapping.remote_url,
                provider=mapping.provider,
                gitlab_url=mapping.gitlab_http_url,
                last_reason=reason,
                last_error=error if error is not None else "",
                healthy=healthy,
                updated_at=now,
            )
            return "inserted" if current is None else "updated"

    @staticmethod
    def _job_from_row(row: sqlite3.Row, *, result: str) -> RecentJobRecord:
        return RecentJobRecord(
            key=str(row["cache_key"]),
            remote=str(row["remote_url"]),
            reason=str(row["reason"]),
            result=result,
            submitted_at=float(row["submitted_at"]),
            started_at=float(row["started_at"]) if row["started_at"] is not None else None,
            finished_at=float(row["finished_at"]) if row["finished_at"] is not None else float(row["submitted_at"]),
            elapsed_seconds=float(row["elapsed_seconds"]) if row["elapsed_seconds"] is not None else None,
            error=str(row["error"]) if row["error"] else None,
        )

    @staticmethod
    def _status_from_row(row: sqlite3.Row) -> MirrorStatusRecord:
        return MirrorStatusRecord(
            cache_key=str(row["cache_key"]),
            remote=str(row["remote_url"]),
            provider=str(row["provider"]),
            gitlab_url=str(row["gitlab_url"]) if row["gitlab_url"] else None,
            healthy=bool(row["healthy"]),
            last_reason=str(row["last_reason"]) if row["last_reason"] else None,
            last_success_at=float(row["last_success_at"]) if row["last_success_at"] is not None else None,
            last_failure_at=float(row["last_failure_at"]) if row["last_failure_at"] is not None else None,
            last_error=str(row["last_error"]) if row["last_error"] else None,
            last_duration_seconds=float(row["last_duration_seconds"]) if row["last_duration_seconds"] is not None else None,
            updated_at=float(row["updated_at"]),
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def build_state(cfg: Config) -> GatewayState:
    backend = cfg.state.backend.lower().strip()
    if backend in {"", "none", "disabled"}:
        return NoOpGatewayState()
    if backend == "sqlite":
        return SQLiteGatewayState(cfg.state.sqlite_path)
    raise ValueError(f"Unsupported [state].backend: {cfg.state.backend!r}")
