"""The PostgreSQL job queue (#411, 3.4.0; migration 0048; docs/DEPLOY.md, "The worker").

A web request that would take long (a Microsoft 365 import, a manual connector sync, a warranty lookup) puts a row in
``jobs`` and answers at once; the ``worker`` service (``python -m app.cli worker``, app/worker.py) claims it and does
the work. The worker also enqueues the recurring schedules (app/platform/services/job_schedule.py) in the same table.

- ``enqueue`` inserts with ON CONFLICT DO NOTHING, so a duplicate is not an error: ``slot_key`` (unique for ever)
  stops two workers enqueuing one schedule slot, and ``active_key`` (unique while the job waits or runs) keeps one
  manual import of a kind waiting at a time. It returns None for a duplicate.
- ``claim`` takes one due queued job with FOR UPDATE SKIP LOCKED in a single statement, so two workers never take the
  same one and a busy row never makes a worker wait.
- A handler that raises is retried after a growing pause until ``max_attempts``; a handler that answers "not ok" has
  failed cleanly and is not retried. A running job whose worker stopped sending heartbeats goes back to the queue
  (``reap``), or fails when its attempts are used up. Every failure is also a ``job_runs`` row, and an unexpected one
  emails the support accounts (app/platform/services/job_runs.py).

Nothing here commits for the caller except ``claim``, ``renew_claim``, ``finish``, ``retry_or_fail``, ``heartbeat``, ``reap`` and
``prune``, which are the worker's own short transactions.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.logging_setup import scrub
from app.models import Job, JobWorker, utcnow
from app.platform.services.lock_ids import JOB_HOUSEKEEPING_LOCK_ID

log = logging.getLogger("assizio.jobs")

QUEUED, RUNNING, SUCCEEDED, FAILED = "queued", "running", "succeeded", "failed"
STALE_AFTER = timedelta(minutes=10)  # a running job whose worker has not sent a heartbeat for this long is orphaned
WORKER_FRESH = timedelta(minutes=2)  # a worker seen within this long counts as running
KEEP_JOBS = timedelta(days=30)
KEEP_WORKERS = timedelta(days=2)
MAX_BACKOFF = timedelta(minutes=30)
MESSAGE_LIMIT = 500


def enqueue(db: Session, kind: str, payload: dict | None = None, *, actor: str = "", run_at: datetime | None = None,
            max_attempts: int = 3, slot_key: str | None = None, active_key: str | None = None) -> Job | None:
    """Add one queued job in the caller's transaction (the caller commits). None when a unique key already exists."""
    now = utcnow()
    values = {"kind": kind[:40], "payload": payload, "actor": actor[:254], "state": QUEUED, "attempts": 0,
              "max_attempts": max(1, max_attempts), "run_at": run_at or now, "created_at": now,
              "slot_key": slot_key, "active_key": active_key, "message": ""}
    new_id = db.execute(insert(Job).values(**values).on_conflict_do_nothing().returning(Job.id)).scalar()
    if new_id is None:
        return None
    return db.get(Job, new_id)


def claim(db: Session, worker_id: str, now: datetime | None = None) -> Job | None:
    """Take the oldest due queued job for ``worker_id`` and commit; None when nothing is due.

    One statement: the inner SELECT skips rows another worker has locked, the UPDATE marks the row it got."""
    now = now or utcnow()
    row = db.execute(text(
        "UPDATE jobs SET state = 'running', locked_by = :worker, started_at = :now, heartbeat_at = :now, "
        "attempts = attempts + 1 "
        "WHERE id = (SELECT id FROM jobs WHERE state = 'queued' AND run_at <= :now "
        "ORDER BY run_at, id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING id, attempts"
    ), {"worker": worker_id[:80], "now": now}).first()
    db.commit()
    if row is None:
        return None
    db.expire_all()
    return db.scalar(select(Job).where(Job.id == row.id, Job.attempts == row.attempts,
                                      Job.state == RUNNING, Job.locked_by == worker_id[:80]))


def renew_claim(db: Session, job_id: int, worker_id: str, attempt: int) -> bool:
    """Check ownership and refresh the heartbeat in one short transaction before dispatch."""
    result = db.execute(
        update(Job).where(Job.id == job_id, Job.state == RUNNING,
                          Job.locked_by == worker_id[:80], Job.attempts == attempt)
        .values(heartbeat_at=utcnow()).returning(Job.id)
    ).scalar_one_or_none()
    db.commit()
    return result is not None


def finish(db: Session, job_id: int, ok: bool, message: str, now: datetime | None = None,
           worker_id: str | None = None) -> bool:
    """End a job as succeeded or failed (clean failures are not retried) and commit.

    When ``worker_id`` is given, fences on ``state = 'running'`` and ``locked_by = worker_id`` (#456), so a slow
    worker whose job was already reaped cannot overwrite the re-queued or re-claimed row. Returns True when updated."""
    now = now or utcnow()
    conditions = [Job.id == job_id]
    if worker_id is not None:
        conditions.extend([Job.state == RUNNING, Job.locked_by == worker_id[:80]])
    updated = cast(CursorResult[Any], db.execute(
        update(Job).where(*conditions).values(
            state=SUCCEEDED if ok else FAILED,
            finished_at=now,
            message=scrub(message or "")[:MESSAGE_LIMIT],
            active_key=None,
            locked_by=None,
        )
    )).rowcount or 0
    db.commit()
    db.expire_all()
    return updated == 1


def backoff(attempts: int) -> timedelta:
    """The pause before the next try: one minute, then two, four, ... up to half an hour."""
    return min(timedelta(minutes=2 ** max(0, attempts - 1)), MAX_BACKOFF)


def retry_or_fail(db: Session, job_id: int, message: str, now: datetime | None = None,
                  worker_id: str | None = None) -> bool | None:
    """A handler raised (or its worker vanished): queue the job again after a pause, or fail it when its attempts are
    used up. Commits.

    Fences on ``state = 'running'`` and (when ``worker_id`` is given) ``locked_by = worker_id`` (#456). Returns True
    when queued again, False when failed for good, or None when the fence did not match."""
    now = now or utcnow()
    conditions = [Job.id == job_id, Job.state == RUNNING]
    if worker_id is not None:
        conditions.append(Job.locked_by == worker_id[:80])
    row = db.execute(select(Job.attempts, Job.max_attempts).where(*conditions)).first()
    if row is None:
        db.rollback()
        return None
    attempts, max_attempts = row
    retrying = attempts < max_attempts
    values: dict = {
        "message": scrub(message or "")[:MESSAGE_LIMIT],
        "locked_by": None,
        "state": QUEUED if retrying else FAILED,
    }
    if retrying:
        values["run_at"] = now + backoff(attempts)
    else:
        values["finished_at"] = now
        values["active_key"] = None
    updated = cast(CursorResult[Any], db.execute(update(Job).where(*conditions).values(**values))).rowcount or 0
    db.commit()
    db.expire_all()
    if updated != 1:
        return None
    return retrying


def heartbeat(db: Session, worker_id: str, version: str = "", now: datetime | None = None,
              job_ids: Iterable[int] = ()) -> None:
    """Show the worker is alive: its row, and the jobs in ``job_ids``, the ones its threads are working on right now
    (#488). A job this worker holds but no thread is working on is not touched, so it goes stale and ``reap`` queues
    it again. Commits."""
    now = now or utcnow()
    db.execute(insert(JobWorker).values(id=worker_id[:80], started_at=now, last_seen_at=now, version=version[:20])
               .on_conflict_do_update(index_elements=[JobWorker.id], set_={"last_seen_at": now, "version": version[:20]}))
    ids = list(job_ids)
    if ids:
        db.execute(update(Job).where(Job.id.in_(ids), Job.state == RUNNING, Job.locked_by == worker_id[:80])
                   .values(heartbeat_at=now))
    db.commit()


def reap(db: Session, now: datetime | None = None) -> list[Job]:
    """Running jobs whose worker stopped sending heartbeats: queue them again or fail them. Commits.

    Returns the jobs that failed for good, so the caller can alert on them."""
    now = now or utcnow()
    stale = (db.query(Job).filter(Job.state == RUNNING, func.coalesce(Job.heartbeat_at, Job.started_at) < now - STALE_AFTER)
             .order_by(Job.id).with_for_update(skip_locked=True).all())
    failed: list[Job] = []
    for job in stale:
        message = "The worker stopped while this was running."
        job.message, job.locked_by = message, None
        if job.attempts < job.max_attempts:
            job.state, job.run_at = QUEUED, now
        else:
            job.state, job.finished_at, job.active_key = FAILED, now, None
            failed.append(job)
    db.commit()
    return failed


def prune(db: Session, now: datetime | None = None) -> int:
    """Delete finished jobs after 30 days, workers not seen for 2 days, and old job_runs rows; one worker at a time. Commits."""
    from app.platform.services import job_runs

    now = now or utcnow()
    if not db.execute(text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": JOB_HOUSEKEEPING_LOCK_ID}).scalar():
        db.rollback()
        return 0
    gone = (db.query(Job).filter(Job.state.in_((SUCCEEDED, FAILED)), Job.finished_at < now - KEEP_JOBS)
            .delete(synchronize_session=False))
    db.query(JobWorker).filter(JobWorker.last_seen_at < now - KEEP_WORKERS).delete(synchronize_session=False)
    job_runs.prune(db, now)
    db.commit()
    return gone


def worker_running(db: Session, now: datetime | None = None) -> bool:
    """True when a worker has reported in during the last two minutes."""
    now = now or utcnow()
    return db.query(JobWorker.id).filter(JobWorker.last_seen_at >= now - WORKER_FRESH).first() is not None


def stale_running_count(db: Session, now: datetime | None = None) -> int:
    """Running jobs with no heartbeat for ``STALE_AFTER``: what ``reap`` would take (#488)."""
    now = now or utcnow()
    return (db.query(func.count(Job.id)).filter(Job.state == RUNNING,
            func.coalesce(Job.heartbeat_at, Job.started_at) < now - STALE_AFTER).scalar() or 0)


def request_run(db: Session, kind: str, label: str, *, actor: str, payload: dict | None = None,
                active_key: str | None = None, max_attempts: int = 3) -> str:
    """What a route does when a person asks for a long job: queue it (in the caller's transaction; the caller commits)
    and return the message to show them. ``label`` starts the sentence ("The Microsoft 365 import")."""
    job = enqueue(db, kind, payload, actor=actor, max_attempts=max_attempts, active_key=active_key or f"manual:{kind}")
    if job is None:
        return f"{label} is already waiting or running. Its result appears here when it finishes."
    text_ = f"{label} has started and runs in the background. Its result appears here when it finishes."
    if not worker_running(db):
        text_ += " No worker has reported in for the last two minutes, so it waits until one is running again."
    return text_


def latest(db: Session, kind: str | None = None, limit: int = 50) -> list[Job]:
    query = db.query(Job)
    if kind:
        query = query.filter(Job.kind == kind)
    return query.order_by(Job.id.desc()).limit(limit).all()
