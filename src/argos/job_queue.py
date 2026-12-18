"""Postgres-backed persistent job queue for split HTTP, Browser, and AI workers."""

from __future__ import annotations

import logging
import os
import socket
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from argos.models import JobQueue, utcnow

logger = logging.getLogger(__name__)

BROWSER_PROVIDERS = frozenset({"facebook_browser", "bestbuy_browser", "costco_browser", "walmart_browser", "target_browser"})


def default_worker_id(role: str) -> str:
    """Return a readable worker identifier for job locking."""
    host = socket.gethostname() or "argos"
    return f"{role}:{host}:{os.getpid()}"[:128]


def queue_for_provider(provider_name: str) -> str:
    """Route browser-backed providers to 'browser' queue and all others to 'http'."""
    return "browser" if provider_name in BROWSER_PROVIDERS else "http"


def enqueue_job(
    session: Session,
    *,
    queue: str,
    job_type: str,
    watch_item_id: Optional[int] = None,
    provider: str = "",
    payload: Optional[Dict[str, Any]] = None,
    priority: int = 10,
    deduplicate: bool = True,
) -> JobQueue:
    """Insert a job into JobQueue, optionally deduplicating active pending/running jobs."""
    if deduplicate:
        stmt = select(JobQueue).where(
            JobQueue.queue == queue,
            JobQueue.job_type == job_type,
            JobQueue.provider == provider,
            JobQueue.status.in_(("pending", "running")),
        )
        if watch_item_id is None:
            stmt = stmt.where(JobQueue.watch_item_id.is_(None))
        else:
            stmt = stmt.where(JobQueue.watch_item_id == watch_item_id)
        existing = session.scalar(stmt.limit(1))
        if existing is not None:
            if priority < existing.priority and existing.status == "pending":
                existing.priority = priority
            return existing

    job = JobQueue(
        queue=queue,
        job_type=job_type,
        watch_item_id=watch_item_id,
        provider=provider,
        payload=dict(payload or {}),
        status="pending",
        priority=priority,
        run_after=utcnow(),
    )
    session.add(job)
    session.flush()
    return job


def claim_next_job(
    session: Session,
    queues: Sequence[str],
    worker_id: str,
) -> Optional[JobQueue]:
    """Atomically claim the highest-priority due job for the given queue(s)."""
    now = utcnow()
    stmt = (
        select(JobQueue)
        .where(
            JobQueue.queue.in_(list(queues)),
            JobQueue.status == "pending",
            JobQueue.run_after <= now,
        )
        .order_by(JobQueue.priority.asc(), JobQueue.id.asc())
        .limit(1)
    )
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)

    job = session.scalar(stmt)
    if job is None:
        return None
    job.status = "running"
    job.worker_id = worker_id[:128]
    job.locked_at = now
    job.attempts = int(job.attempts or 0) + 1
    session.flush()
    return job


def complete_job(session: Session, job_id: int) -> None:
    """Mark a claimed job as completed."""
    job = session.get(JobQueue, job_id)
    if job is None:
        return
    job.status = "done"
    job.finished_at = utcnow()
    job.last_error = ""
    session.flush()


def fail_job(
    session: Session,
    job_id: int,
    error: str,
    retry_delay_seconds: int = 60,
) -> None:
    """Retry a failed job with backoff, or mark permanently failed if attempts exhausted."""
    job = session.get(JobQueue, job_id)
    if job is None:
        return
    now = utcnow()
    job.last_error = (error or "")[:1000]
    if int(job.attempts or 0) < int(job.max_attempts or 3):
        job.status = "pending"
        job.locked_at = None
        job.worker_id = ""
        job.run_after = now + timedelta(seconds=retry_delay_seconds)
    else:
        job.status = "failed"
        job.finished_at = now
    session.flush()


def reclaim_stale_jobs(session: Session, stale_minutes: int = 15) -> int:
    """Reset jobs stuck in 'running' past stale_minutes back to pending or failed."""
    cutoff = utcnow() - timedelta(minutes=stale_minutes)
    stale = session.scalars(
        select(JobQueue).where(
            JobQueue.status == "running",
            JobQueue.locked_at.is_not(None),
            JobQueue.locked_at < cutoff,
        )
    ).all()
    count = 0
    now = utcnow()
    for job in stale:
        count += 1
        if int(job.attempts or 0) < int(job.max_attempts or 3):
            job.status = "pending"
            job.locked_at = None
            job.worker_id = ""
            job.run_after = now
            job.last_error = "reclaimed_stale_lock"
        else:
            job.status = "failed"
            job.finished_at = now
            job.last_error = "stale_lock_max_attempts"
    if count:
        session.flush()
    return count


def get_queue_stats(session: Session) -> Dict[str, Dict[str, int]]:
    """Return pending/running/failed counts grouped by queue."""
    rows = session.execute(
        select(JobQueue.queue, JobQueue.status, func.count(JobQueue.id))
        .where(JobQueue.status.in_(("pending", "running", "failed")))
        .group_by(JobQueue.queue, JobQueue.status)
    ).all()
    stats: Dict[str, Dict[str, int]] = {
        "http": {"pending": 0, "running": 0, "failed": 0},
        "browser": {"pending": 0, "running": 0, "failed": 0},
        "ai": {"pending": 0, "running": 0, "failed": 0},
    }
    for queue, status, cnt in rows:
        bucket = stats.setdefault(str(queue), {"pending": 0, "running": 0, "failed": 0})
        bucket[str(status)] = int(cnt)
    return stats
