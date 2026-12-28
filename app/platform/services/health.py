"""Start-up checks and the health answers (2.50.0, #110 and #112; docs/HOSTING-READINESS-SPEC.md).

- ``wait_for_database(engine)``: a short retry at start-up, so a register that starts a moment before its database
  waits for it instead of failing at once (five tries over about 15 seconds; the last failure is raised).
- ``/healthz`` answers "ok" while the process can answer at all (liveness; no database call).
- ``/readyz`` answers "ok" only when the database answers, the schema is at this build's newest migration and the
  encryption keyring decrypts the stored check value; otherwise 503 "not ready". The reasons go to the log, never into
  the answer, which carries nothing about the server. It never looks at the worker: a dead worker must not take the
  web service out of a load balancer's pool.
- ``worker_status(db)`` (#488): the newest worker heartbeat, how many running jobs have gone stale and when each schedule
  last ran, with the problems the fleet tool flags (a worker unseen for 2 minutes, a daily schedule that last ran more
  than 26 hours ago). Only ``fleet-status`` reads it.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import func, text
from sqlalchemy.exc import OperationalError

log = logging.getLogger("assizio.health")

DB_TRIES = 5
DB_FIRST_WAIT = 1.0
WORKER_UNSEEN_AFTER = timedelta(minutes=2)
SCHEDULE_LATE_AFTER = timedelta(hours=26)


def wait_for_database(engine, tries: int = DB_TRIES, first_wait: float = DB_FIRST_WAIT, sleep=time.sleep) -> None:
    """Return once ``SELECT 1`` works; retry a refused connection a few times with a growing pause."""
    wait = first_wait
    for attempt in range(1, tries + 1):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except OperationalError:
            if attempt == tries:
                log.error("the database did not answer after %d tries; giving up", tries)
                raise
            log.warning("the database did not answer (try %d of %d); trying again in %.0f s", attempt, tries, wait)
            sleep(wait)
            wait = min(wait * 2, 8.0)


def readiness(app) -> list[str]:
    """Why the register is not ready (empty when it is). Reasons are for the log only."""
    from app import migrate
    from app.platform.services import keyring

    reasons: list[str] = []
    engine = app.state.engine
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 - any failure means not ready
        return ["database unavailable"]
    try:
        if migrate.current_revision(engine) != migrate._head():
            reasons.append("schema not at this build's newest migration")
    except Exception:  # noqa: BLE001
        reasons.append("schema revision unreadable")
    for spec in app.state.extensions.migrations():
        try:
            head = migrate.package_head(spec.migrations_dir)
            if head is not None and migrate.package_revision(engine, spec.version_table) != head:
                reasons.append(f"{spec.package} schema not at this build's newest migration")
        except Exception:  # noqa: BLE001 - unreadable or ambiguous histories fail closed
            reasons.append(f"{spec.package} schema revision unreadable")
    key = app.state.settings.encryption_key
    if key:
        try:
            with app.state.session_factory() as db:
                problems = keyring.check(db, key, write=False)
        except Exception:  # noqa: BLE001
            problems = ["keyring check failed"]
        if problems:
            reasons.append("encryption key does not decrypt the stored check value")
    elif app.state.settings.hosted:
        reasons.append("no encryption key")
    return reasons


def _iso(moment: datetime | None) -> str | None:
    return moment.replace(microsecond=0).isoformat() + "Z" if moment is not None else None


def worker_status(db, now: datetime) -> dict:
    """What the worker looks like from the database (#488): ``last_seen_at`` of the newest worker heartbeat and the
    ``version`` that worker runs (#726, for the fleet tool to compare with the release it rolled out), the count of
    ``stale_running_jobs`` (running with no heartbeat for ten minutes), each schedule's last start, and ``problems``.

    A schedule that has never run is a problem only once a worker row older than 26 hours exists (a new install has
    not had its first slot yet). Only schedules that run every day or more often are flagged; the weekly one is listed."""
    from app.models import Job, JobWorker
    from app.platform.services import entitlements, job_schedule, jobs

    newest, version = (db.query(JobWorker.last_seen_at, JobWorker.version).order_by(JobWorker.last_seen_at.desc()).first()
                       or (None, None))
    oldest = db.query(func.min(JobWorker.started_at)).scalar()
    stale = jobs.stale_running_count(db, now)
    name = func.split_part(Job.slot_key, "@", 1)
    last_run = {key: moment for key, moment in
                db.query(name, func.max(Job.started_at)).filter(Job.kind == "cli", Job.slot_key.isnot(None)).group_by(name)}
    active_state = entitlements.active()
    all_items = [
        item for item in job_schedule.all_schedules()
        if active_state is None or entitlements.command_allowed(active_state, item.argv, write=True)
    ]
    schedules = {item.name: _iso(last_run.get(item.name)) for item in all_items}
    problems: list[str] = []
    if newest is None:
        problems.append("Worker: no heartbeat recorded.")
    elif newest < now - WORKER_UNSEEN_AFTER:
        problems.append(f"Worker: not seen for {int((now - newest).total_seconds() // 60)} minutes.")
    if stale:
        problems.append(f"Worker: {stale} running job(s) with no heartbeat for {int(jobs.STALE_AFTER.total_seconds() // 60)} minutes.")
    for item in all_items:
        if len(item.weekdays) < 7:
            continue
        moment = last_run.get(item.name)
        if moment is None:
            if oldest is not None and oldest < now - SCHEDULE_LATE_AFTER:
                problems.append(f"Schedule {item.name}: has never run.")
        elif moment < now - SCHEDULE_LATE_AFTER:
            problems.append(f"Schedule {item.name}: last ran {int((now - moment).total_seconds() // 3600)} hours ago.")
    return {"last_seen_at": _iso(newest), "version": version, "stale_running_jobs": stale, "schedules": schedules, "problems": problems}
