"""The recurring schedules the worker owns (#411, 3.4.0): calendar and interval work.

Each schedule is a command of ``python -m app.cli`` and a cron-style time (minute, hour, weekday), in organisation time for calendar jobs.
The worker (app/worker.py) calls ``enqueue_due`` every few seconds. For each schedule it finds the latest slot that has
come and is still within the schedule's grace, and enqueues one ``cli`` job for it. The job's ``slot_key`` is
``name@slot``, unique for ever, so two workers (or one worker after a restart) enqueue each slot once. A job of the
same schedule that is still queued or running holds the schedule's ``active_key``, so a slow run is not overlapped:
the next slot waits, and runs when the first ends if its grace has not passed.

``backup-check`` is not here: the hosted servers run it from systemd timers straight after the backup (deploy/hosted).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.models import Job
from app.platform.services import jobs, organisation_time

log = logging.getLogger("assizio.job_schedule")
_WARNED: set[str] = set()  # slots already warned about, so a slot that waits through many ticks warns once


@dataclass(frozen=True)
class Schedule:
    name: str
    argv: tuple[str, ...]
    minutes: frozenset[int]
    hours: frozenset[int]
    weekdays: frozenset[int]  # Python's numbering: Monday is 0
    grace: timedelta  # how late a missed slot may still be started (after a restart or an upgrade)

    @property
    def command(self) -> str:
        return self.argv[0]

    def matches(self, when: datetime) -> bool:
        return when.minute in self.minutes and when.hour in self.hours and when.weekday() in self.weekdays


def _field(text: str, low: int, high: int) -> frozenset[int]:
    """One cron field: ``*``, ``*/n``, ``n`` or a comma list of those."""
    out: set[int] = set()
    for part in text.split(","):
        if part == "*":
            out.update(range(low, high + 1))
        elif part.startswith("*/"):
            out.update(range(low, high + 1, int(part[2:])))
        else:
            out.add(int(part))
    if not out or min(out) < low or max(out) > high:
        raise ValueError(f"bad cron field {text!r}")
    return frozenset(out)


def parse(name: str, spec: str, *argv: str, grace_minutes: int | None = None) -> Schedule:
    """``spec`` is "minute hour weekday" with cron's weekday numbers (0 or 7 is Sunday, 1 is Monday)."""
    minute, hour, dow = spec.split()
    days = {(int(d) - 1) % 7 for d in _field(dow, 0, 7)}
    minutes = _field(minute, 0, 59)
    hours = _field(hour, 0, 23)
    if grace_minutes is None:  # a frequent job may start late by one gap; a daily or weekly one by two hours
        if len(hours) == 24 and len(days) == 7:
            ordered = sorted(minutes)
            gaps = [b - a for a, b in zip(ordered, ordered[1:] + [ordered[0] + 60])]
            grace_minutes = max(gaps) if len(ordered) > 1 else 60
        else:
            grace_minutes = organisation_time.catch_up() // timedelta(minutes=1)
    return Schedule(name, tuple(argv or (name,)), minutes, hours, frozenset(days), timedelta(minutes=grace_minutes))


# Calendar jobs follow the register. Polling and sealing keep their elapsed cadence.
SCHEDULES: tuple[Schedule, ...] = (
    parse("people-import", "5 2 *", "people-import"),
    parse("licence-import", "10 2 *", "licence-import"),
    parse("sync", "15 2 *", "sync", "all"),
    parse("warranty-lookup", "30 2 *", "warranty-lookup"),
    parse("owner-confirmations", "50 2 *", "owner-confirmations"),
    parse("loan-reminders", "55 2 *", "loan-reminders"),  # 3.13.0 (#202): reminders and overdue notices for loans
    parse("notifications-housekeeping", "15 3 *", "notifications-housekeeping"),
    parse("telemetry-housekeeping", "15 4 *", "telemetry-housekeeping"),
    parse("suggestions-weekly", "30 6 1", "suggestions-weekly"),
    parse("notifications-digest", "0 7 *", "notifications-digest"),
    parse("telemetry-warnings", "30 7 *", "telemetry-warnings"),
    parse("problem-reports-send", "*/5 * *", "problem-reports-send"),
    parse("audit-seal", "*/5 * *", "audit-seal"),  # 3.13.0 (#541): the audit log's hash chain
)


def by_name(name: str) -> Schedule:
    return next(item for item in all_schedules() if item.name == name)


def latest_slot(schedule: Schedule, now: datetime) -> datetime | None:
    """Return at most one UTC slot. A repeated wall time uses its first occurrence.

    For a skipped time, fold=0 uses the pre-transition offset. Converting back to UTC
    shifts the occurrence forwards by the gap. Grace is elapsed time from that instant.
    """
    end = now.replace(second=0, microsecond=0)
    limit = end - schedule.grace
    if len(schedule.hours) == 24 and len(schedule.weekdays) == 7:
        slot = end
        while slot >= limit:
            if schedule.matches(slot):
                return slot
            slot -= timedelta(minutes=1)
        return None

    zone = organisation_time.zone()
    today = end.replace(tzinfo=UTC).astimezone(zone).date()
    candidates = (
        datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=0)
        .astimezone(UTC).replace(tzinfo=None)
        for day in (today, today - timedelta(days=1)) if day.weekday() in schedule.weekdays
        for hour in schedule.hours for minute in schedule.minutes
    )
    return max((slot for slot in candidates if limit <= slot <= end), default=None)


def slot_key(schedule: Schedule, slot: datetime) -> str:
    return f"{schedule.name}@{slot:%Y-%m-%dT%H:%M}Z"


MAIL_COMMANDS = {"email-alerts", "coverage-alerts", "notifications-digest"}


def all_schedules() -> tuple[Schedule, ...]:
    """Core schedules plus any schedules contributed by loaded extensions."""
    from app.platform import extensions

    ext = tuple(spec.schedule for spec in extensions.load().schedules())
    return (*SCHEDULES, *ext) if ext else SCHEDULES


def expired(job: Job) -> bool:
    """A job may have been waiting in the queue throughout a worker outage."""
    if not job.slot_key or not job.started_at or not (job.active_key or "").startswith("schedule:"):
        return False
    schedule = next((s for s in all_schedules() if job.active_key == f"schedule:{s.name}"), None)
    if schedule is None:
        return True
    # A delivery retry already started in time may finish its backoff on the same local day.
    if job.attempts > 1 and schedule.command in MAIL_COMMANDS:
        original = datetime.strptime(job.slot_key.split("@", 1)[1], "%Y-%m-%dT%H:%MZ")
        return organisation_time.local_date(original) != organisation_time.local_date(job.started_at)
    slot = latest_slot(schedule, job.started_at)
    return slot is None or job.slot_key != slot_key(schedule, slot)


def enqueue_due(db: Session, now: datetime | None = None, *, state=None) -> int:
    """Enqueue every schedule whose latest slot has come and has not been enqueued yet. Commits. Returns how many."""
    from app.platform.services import entitlements

    now = now or jobs.utcnow()
    all_items = all_schedules()
    schedules = (
        all_items
        if state is None
        else tuple(item for item in all_items if entitlements.command_allowed(state, item.argv, write=True))
    )
    due = [(item, slot) for item in schedules if (slot := latest_slot(item, now)) is not None]
    if not due:
        return 0
    keys = {slot_key(item, slot) for item, slot in due}
    taken = {key for (key,) in db.query(Job.slot_key).filter(Job.slot_key.in_(keys))}
    added = 0
    for item, slot in due:
        key = slot_key(item, slot)
        if key in taken:
            continue
        made = jobs.enqueue(db, "cli", {"argv": list(item.argv)}, actor="worker", slot_key=key,
                            max_attempts=3 if item.command in MAIL_COMMANDS else 1,
                            active_key=f"schedule:{item.name}")
        added += made is not None
        if made is None and key not in _WARNED and not db.query(Job.id).filter(Job.slot_key == key).first():
            # Not a duplicate slot (another worker got it): the previous run still holds the schedule's active_key.
            if len(_WARNED) > 1000:
                _WARNED.clear()
            _WARNED.add(key)
            log.warning("schedule %s: the slot %s was skipped because the previous run is still active",
                        item.name, key.split("@", 1)[1])
    db.commit()
    return added
