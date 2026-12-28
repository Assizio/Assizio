"""Scheduled job results (2.50.0, #110; docs/HOSTING-READINESS-SPEC.md, design calls 24 and 25).

Every scheduled ``python -m app.cli`` command (the ``JOBS`` below) records one ``job_runs`` row: when it started and
finished, whether it worked, its exit code, how long it took and its own short summary (scrubbed like a log line).
A failed or crashed run also writes an error log line and emails the support accounts (``support_operators``,
2.36.0), never the organisation's own people: a failing job is ours to fix. The email goes through the register's
own mail settings; when those are not set up, the log line is the alert (the server's journal is watched).
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import timedelta

from sqlalchemy.orm import Session

from app.db import timeout_reason
from app.logging_setup import JOB, scrub
from app.models import JobRun, SupportOperator, utcnow

log = logging.getLogger("assizio.jobs")

JOBS = frozenset({
    "sync", "owner-confirmations", "people-import", "licence-import",
    "warranty-lookup", "problem-reports-send",
    "backup-check", "telemetry-housekeeping", "telemetry-warnings",  # 2.51.0
    "notifications-housekeeping", "notifications-digest",  # A4
    "suggestions-weekly",  # A5
    "audit-seal",  # 3.13.0 (#541)
    "loan-reminders",  # 3.13.0 (#202)
})


def all_jobs() -> frozenset[str]:
    """Core scheduled job commands plus any scheduled commands registered by loaded extensions."""
    from app.platform import extensions

    ext = {spec.name for spec in extensions.load().cli_commands() if spec.scheduled}
    return JOBS | ext if ext else JOBS


KEEP_DAYS = 400
QUIET_ON_OK = frozenset({"quick-answers", "audit-seal"})  # 1-minute polling job: avoid 576k no-op rows and per-minute DELETEs (#475)
TEMPLATE_KEY = "job_failed"  # a built-in email (app/platform/services/mail.py BUILT_INS)


_last = threading.local()  # the reason the latest run on this thread stopped with an unexpected error, for the queue


def last_failure() -> str:
    """Why the latest ``run`` on this thread stopped with an unexpected error (blank when it did not): the queue shows it
    as the job's message instead of an exit code (#491)."""
    return getattr(_last, "message", "")


def prune(db: Session, now=None) -> int:
    """Delete job_runs rows older than KEEP_DAYS. Flushes."""
    now = now or utcnow()
    return db.query(JobRun).filter(JobRun.started_at < now - timedelta(days=KEEP_DAYS)).delete() or 0


def run(session_factory, job: str, body: Callable[[], int], settings=None, alert_clean_failure: bool = True,
        reraise_unexpected: bool = False) -> int:
    """Run ``body`` (returns an exit code), record the result and alert support when it fails. Returns the code.

    ``alert_clean_failure=False`` (a person's own "Import now", run by the worker, #411) records a failure the job
    reported itself, such as "the tenant is not set up", without emailing support: the person sees it on the page.
    When ``reraise_unexpected=True`` (#455), an unexpected error is still recorded on ``job_runs`` and re-raised so
    ``worker.process()`` can retry it; support alerting is deferred to ``worker.process()`` on final failure (except
    for worker DB timeouts, which are not retried and alert once here).
    """
    token = JOB.set(job)
    started = utcnow()
    clock = time.perf_counter()
    code, message, unexpected = 1, "", False
    is_timeout = False
    caught: Exception | None = None
    _last.message = ""
    try:
        code = int(body() or 0)
        message = "finished" if code == 0 else f"finished with exit code {code}"
    except Exception as exc:  # noqa: BLE001 - recorded, logged and alerted, then the exit code says it failed
        log.error("job %s failed with %s", job, type(exc).__name__, exc_info=True)
        # 3.7.0 (#491): a session the worker's database timeouts ended is told in words, not as an exception name
        reason = timeout_reason(exc)
        is_timeout = reason is not None
        message = reason or f"stopped with an unexpected error ({type(exc).__name__})"
        code, unexpected = 1, True
        _last.message = message
        if reraise_unexpected:
            caught = exc
    finally:
        duration = int((time.perf_counter() - clock) * 1000)
        if code == 0 and not unexpected and job in QUIET_ON_OK:
            log.info("job %s finished in %d ms", job, duration, extra={"outcome": "ok", "duration_ms": duration})
        else:
            notify = alert_clean_failure or (unexpected and (not reraise_unexpected or is_timeout))
            try:
                with session_factory() as db:
                    record(db, job, started, code, duration, message, settings, notify=notify)
                    db.commit()
            except Exception:  # noqa: BLE001 - the job's own outcome stands even if recording it fails
                log.error("job %s: its result could not be recorded", job, exc_info=True)
        JOB.reset(token)
    if caught is not None:
        raise caught
    return code


def record(db: Session, job: str, started, code: int, duration_ms: int, message: str, settings=None,
           notify: bool = True) -> JobRun:
    """Store one run's result; alert support when it failed (unless ``notify`` is off). Flushes."""
    now = utcnow()
    row = JobRun(job=job[:40], started_at=started, finished_at=now, ok=code == 0, exit_code=code,
                 duration_ms=max(0, duration_ms), message=scrub(message)[:500])
    db.add(row)
    if job not in QUIET_ON_OK:
        prune(db, now)
    db.flush()
    if code == 0:
        log.info("job %s finished in %d ms", job, duration_ms, extra={"outcome": "ok", "duration_ms": duration_ms})
        return row
    log.error("job %s failed (exit code %d): %s", job, code, row.message,
              extra={"outcome": "failed", "duration_ms": duration_ms})
    if notify:
        row.notified = notify_support(db, row, settings)
    db.flush()
    return row


def notify_support(db: Session, row: JobRun, settings=None) -> bool:
    """Email every active support account about a failed run. True when at least one email went."""
    from app.platform.services import branding as branding_service, mail

    mail_key = getattr(settings, "encryption_key", "") or ""

    operators = db.query(SupportOperator).filter(SupportOperator.is_active.is_(True)).order_by(SupportOperator.id).all()
    if not operators or not mail_key or not mail.load(db).ready:
        log.error("job %s failed and no support email could be sent (no support account or email not set up)", row.job)
        return False
    values = {"job": row.job, "when": row.started_at.strftime("%d %b %Y %H:%M UTC"), "exit_code": str(row.exit_code),
              "summary": row.message}
    sent = False
    branding = branding_service.load(db, settings)
    for op in operators:
        outcome = mail.send(db, mail_key, TEMPLATE_KEY, op.email, values, branding, "job monitor")
        sent = sent or outcome.ok
    return sent


def latest(db: Session, limit: int = 50) -> list[JobRun]:
    return db.query(JobRun).order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(limit).all()
