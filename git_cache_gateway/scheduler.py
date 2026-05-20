from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from .config import Config
from .metrics import (
    MIRROR_JOB_DURATION_SECONDS,
    MIRROR_JOBS_ACTIVE,
    MIRROR_JOBS_DEDUPLICATED_TOTAL,
    MIRROR_JOBS_REJECTED_TOTAL,
    MIRROR_JOBS_TOTAL,
    MIRROR_QUEUE_PENDING,
    RecentJobRecord,
)
from .mirror import MirrorManager
from .state import GatewayState, NoOpGatewayState
from .urlmap import RepoMapping, map_remote_url

LOG = logging.getLogger("git-cache-gateway.scheduler")


@dataclass(frozen=True)
class ActiveJobRecord:
    key: str
    remote: str
    reason: str
    submitted_at: float
    started_at: float | None = None
    job_id: int | None = None

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        return {
            "key": self.key,
            "remote": self.remote,
            "reason": self.reason,
            "submitted_at": self.submitted_at,
            "started_at": self.started_at,
            "queue_wait_seconds": None if self.started_at is None else max(0.0, self.started_at - self.submitted_at),
            "running_seconds": None if self.started_at is None else max(0.0, now - self.started_at),
            "job_id": self.job_id,
        }


@dataclass(frozen=True)
class MirrorJobSnapshot:
    active: int
    queued_or_running: int
    submitted_total: int
    completed_total: int
    failed_total: int
    rejected_total: int
    deduplicated_total: int
    active_jobs: list[dict[str, Any]]
    recent_completed: list[dict[str, Any]]
    recent_failed: list[dict[str, Any]]


class MirrorScheduler:
    """Deduplicated bounded background mirror scheduler."""

    def __init__(self, cfg: Config, mirrors: MirrorManager, state: GatewayState | None = None):
        self.cfg = cfg
        self.mirrors = mirrors
        self.state = state or NoOpGatewayState()
        self._executor = ThreadPoolExecutor(
            max_workers=cfg.background.mirror_workers,
            thread_name_prefix="mirror-worker",
        )
        self._lock = threading.Lock()
        self._pending: dict[str, Future[str]] = {}
        self._active_jobs: dict[str, ActiveJobRecord] = {}
        self._capacity = threading.BoundedSemaphore(cfg.background.max_pending_jobs)
        self._submitted_total = 0
        self._completed_total = 0
        self._failed_total = 0
        self._rejected_total = 0
        self._deduplicated_total = 0
        self._recent_completed: list[RecentJobRecord] = []
        self._recent_failed: list[RecentJobRecord] = []
        self._recent_limit = 25
        self._update_gauges_locked()

    def _state_call(self, action: str, func, *args, default=None, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:
            LOG.exception("state_%s_failed", action)
            return default

    def submit(self, mapping: RepoMapping, *, reason: str) -> bool:
        if not self.cfg.background.enabled:
            LOG.debug("mirror_job_skip disabled remote=%s reason=%s", mapping.remote_url, reason)
            return False

        key = mapping.cache_key
        submitted_at = time.time()
        with self._lock:
            existing = self._pending.get(key)
            if existing is not None and not existing.done():
                self._deduplicated_total += 1
                MIRROR_JOBS_DEDUPLICATED_TOTAL.labels(reason=reason).inc()
                LOG.debug("mirror_job_dedup remote=%s reason=%s", mapping.remote_url, reason)
                return True

            if not self._capacity.acquire(blocking=False):
                self._rejected_total += 1
                MIRROR_JOBS_REJECTED_TOTAL.labels(reason=reason).inc()
                MIRROR_JOBS_TOTAL.labels(result="rejected", reason=reason).inc()
                self._update_gauges_locked()
                LOG.warning(
                    "mirror_job_rejected queue_full remote=%s reason=%s max_pending=%s",
                    mapping.remote_url,
                    reason,
                    self.cfg.background.max_pending_jobs,
                )
                return False

            self._submitted_total += 1
            job_id = self._state_call(
                "record_job_submitted",
                self.state.record_job_submitted,
                mapping,
                reason=reason,
                submitted_at=submitted_at,
            )
            self._active_jobs[key] = ActiveJobRecord(
                key=key,
                remote=mapping.remote_url,
                reason=reason,
                submitted_at=submitted_at,
                job_id=job_id,
            )
            future = self._executor.submit(self._run_job, mapping, reason, submitted_at, job_id)
            self._pending[key] = future
            future.add_done_callback(lambda f, cache_key=key: self._done(cache_key, f))
            self._update_gauges_locked()
            LOG.info("mirror_job_submitted remote=%s reason=%s", mapping.remote_url, reason)
            return True

    def _run_job(self, mapping: RepoMapping, reason: str, submitted_at: float, job_id: int | None) -> str:
        started = time.time()
        self._state_call("record_job_started", self.state.record_job_started, job_id, started_at=started)
        key = mapping.cache_key
        with self._lock:
            self._active_jobs[key] = ActiveJobRecord(
                key=key,
                remote=mapping.remote_url,
                reason=reason,
                submitted_at=submitted_at,
                started_at=started,
                job_id=job_id,
            )
            self._update_gauges_locked()
        LOG.info(
            "mirror_job_running remote=%s reason=%s queue_wait_ms=%.1f",
            mapping.remote_url,
            reason,
            (started - submitted_at) * 1000,
        )
        result = self.mirrors.mirror_once(mapping, reason=reason)
        elapsed = time.time() - started
        LOG.info(
            "mirror_job_success remote=%s reason=%s elapsed_ms=%.1f",
            mapping.remote_url,
            reason,
            elapsed * 1000,
        )
        return result

    def _done(self, key: str, future: Future[str]) -> None:
        finished = time.time()
        error: Exception | None = None
        job_result: str | None = None
        try:
            job_result = future.result()
        except Exception as e:  # keep outside lock while formatting/logging
            error = e

        with self._lock:
            job = self._active_jobs.pop(key, None)
            self._pending.pop(key, None)
            self._capacity.release()
            if error is None:
                self._completed_total += 1
                result = "success"
            else:
                self._failed_total += 1
                result = "failed"

            reason = job.reason if job else "unknown"
            started_at = job.started_at if job else None
            elapsed = None if started_at is None else max(0.0, finished - started_at)
            record = RecentJobRecord(
                key=key,
                remote=job.remote if job else key,
                reason=reason,
                result=result,
                submitted_at=job.submitted_at if job else finished,
                started_at=started_at,
                finished_at=finished,
                elapsed_seconds=elapsed,
                error=repr(error) if error is not None else None,
            )
            job_id = job.job_id if job else None
            if error is None:
                self._state_call(
                    "record_job_completed",
                    self.state.record_job_completed,
                    job_id,
                    finished_at=finished,
                    elapsed_seconds=elapsed,
                    gitlab_url=job_result,
                )
            else:
                self._state_call(
                    "record_job_failed",
                    self.state.record_job_failed,
                    job_id,
                    finished_at=finished,
                    elapsed_seconds=elapsed,
                    error=repr(error),
                )

            if error is None:
                self._recent_completed.append(record)
                self._recent_completed = self._recent_completed[-self._recent_limit :]
            else:
                self._recent_failed.append(record)
                self._recent_failed = self._recent_failed[-self._recent_limit :]

            MIRROR_JOBS_TOTAL.labels(result=result, reason=reason).inc()
            if elapsed is not None:
                MIRROR_JOB_DURATION_SECONDS.labels(result=result, reason=reason).observe(elapsed)
            self._update_gauges_locked()

        if error is not None:
            LOG.exception("mirror_job_failed key=%s error=%r", key, error)

    def _update_gauges_locked(self) -> None:
        active = sum(1 for job in self._active_jobs.values() if job.started_at is not None)
        MIRROR_QUEUE_PENDING.set(len(self._pending))
        MIRROR_JOBS_ACTIVE.set(active)

    def snapshot(self) -> MirrorJobSnapshot:
        now = time.time()
        with self._lock:
            active_count = sum(1 for job in self._active_jobs.values() if job.started_at is not None)
            queued_or_running = len(self._pending)
            submitted_total = self._submitted_total
            completed_total = self._completed_total
            failed_total = self._failed_total
            rejected_total = self._rejected_total
            deduplicated_total = self._deduplicated_total
            active_jobs = [job.to_dict(now) for job in self._active_jobs.values()]

        return MirrorJobSnapshot(
            active=active_count,
            queued_or_running=queued_or_running,
            submitted_total=submitted_total,
            completed_total=completed_total,
            failed_total=failed_total,
            rejected_total=rejected_total,
            deduplicated_total=deduplicated_total,
            active_jobs=active_jobs,
            recent_completed=self.completed_jobs(limit=self._recent_limit),
            recent_failed=self.failed_jobs(limit=self._recent_limit),
        )

    def completed_jobs(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Return recent completed mirror jobs, newest first."""
        now = time.time()
        limit_value = limit or self._recent_limit
        if self.state.enabled:
            jobs = self._state_call("list_completed_jobs", self.state.list_completed_jobs, limit=limit_value, default=None)
            if jobs is not None:
                return [job.to_dict(now) for job in jobs]
        with self._lock:
            jobs = list(reversed(self._recent_completed))
            if limit is not None and limit > 0:
                jobs = jobs[:limit]
            return [job.to_dict(now) for job in jobs]

    def failed_jobs(
        self,
        *,
        limit: int | None = None,
        url: str | None = None,
        key: str | None = None,
        provider: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent failed mirror jobs, newest first."""
        now = time.time()
        limit_value = limit or self._recent_limit
        if self.state.enabled:
            jobs = self._state_call(
                "list_failed_jobs",
                self.state.list_failed_jobs,
                limit=limit_value,
                url=url,
                key=key,
                provider=provider,
                default=None,
            )
            if jobs is not None:
                return [job.to_dict(now) for job in jobs]
        with self._lock:
            jobs = list(reversed(self._recent_failed))
            if url:
                jobs = [job for job in jobs if job.remote == url]
            if key:
                jobs = [job for job in jobs if job.key == key]
            if provider:
                prefix = provider.lower() + "/"
                jobs = [job for job in jobs if job.key.lower().startswith(prefix)]
            if limit is not None and limit > 0:
                jobs = jobs[:limit]
            return [job.to_dict(now) for job in jobs]

    def retry_failed(
        self,
        *,
        url: str | None = None,
        key: str | None = None,
        provider: str | None = None,
        limit: int | None = None,
        reason: str = "manual-retry",
    ) -> dict[str, Any]:
        """Resubmit recent failed jobs that match optional filters.

        The scheduler keeps only recent in-memory failures. This operation is
        intended for the running gateway process via the admin HTTP endpoint.
        For retrying after a container restart, call `git-cache-gateway ensure`
        with the desired URL or use a later persistent state backend.
        """
        provider = provider.lower() if provider else None
        if self.state.enabled:
            candidates = self._state_call(
                "list_failed_jobs",
                self.state.list_failed_jobs,
                limit=limit or 100,
                url=url,
                key=key,
                provider=provider,
                default=None,
            )
            if candidates is None:
                candidates = []
        else:
            with self._lock:
                candidates = list(reversed(self._recent_failed))

        selected: list[RecentJobRecord] = []
        seen_remotes: set[str] = set()
        for job in candidates:
            if url and job.remote != url:
                continue
            if key and job.key != key:
                continue
            if provider and not job.key.lower().startswith(provider + "/"):
                continue
            if job.remote in seen_remotes:
                continue
            selected.append(job)
            seen_remotes.add(job.remote)
            if limit is not None and limit > 0 and len(selected) >= limit:
                break

        submitted = 0
        not_submitted = 0
        errors: list[str] = []
        submitted_jobs: list[dict[str, Any]] = []
        for job in selected:
            try:
                mapping = map_remote_url(
                    job.remote,
                    self.cfg.providers.hosts,
                    self.cfg.gitlab.base_url,
                    self.cfg.gitlab.root_group,
                    self.cfg.providers.default_scheme,
                )
                ok = self.submit(mapping, reason=reason)
                if ok:
                    submitted += 1
                    submitted_jobs.append({"key": job.key, "remote": job.remote, "reason": reason})
                else:
                    not_submitted += 1
            except Exception as e:
                not_submitted += 1
                errors.append(f"{job.remote}: {e!r}")

        return {
            "matched": len(selected),
            "submitted": submitted,
            "not_submitted": not_submitted,
            "errors": errors,
            "jobs": submitted_jobs,
        }

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=False)
