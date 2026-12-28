"""One tenant's health in one JSON document, for the fleet operator (#413; docs/HOSTED-SERVICE-SPEC.md call 32).

``python -m app.cli fleet-status`` prints it. deploy/hosted/fleet/fleet.py runs that command on each tenant (over SSH
or ``az vm run-command``, the same way it runs upgrades) and puts the answers side by side, so nobody signs into each
tenant's /support. Running a command on the server is the access control: there is no new web endpoint and no token.

The worker's newest heartbeat, its stale running jobs and each schedule's last start come from the job tables (#488);
``worker_problems`` lists a worker unseen for 2 minutes and a daily schedule that last ran over 26 hours ago.

Only what the register already shows its own admins and our support team: whether it is ready, the latest result of each
backup kind (when and whether it worked, no message, no storage detail), what ``backup-check`` would report, and
yesterday's anonymised telemetry totals (counts only; person codes never leave, only how many people).
"""
from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy.orm import Session

from app import __version__
from app.platform.services import backups, health, telemetry, telemetry_export
from app.models import utcnow

FORMAT = 1


def _iso(moment) -> str | None:
    return moment.replace(microsecond=0).isoformat() + "Z" if moment is not None else None


def telemetry_summary(db: Session, today=None) -> dict:
    """Yesterday's (UTC) totals; ``enabled`` says whether telemetry is on at all."""
    today = today or utcnow().date()
    day = (today - timedelta(days=1)).isoformat()
    requests = denied = errors = people = 0
    versions: set[str] = set()
    for row in telemetry_export.rows(db, 2):
        if row["day"] != day:
            continue
        requests += row["count"]
        if row["outcome"] == "denied":
            denied += row["count"]
        elif row["outcome"] == "error":
            errors += row["count"]
        people = max(people, row["people"])  # a lower bound: per-row counts cannot be added without double counting
        versions.add(row["version"])
    return {"enabled": telemetry.enabled(), "day": day, "requests": requests, "denied": denied, "errors": errors,
            "people": people, "versions": sorted(versions)}


def collect(app, db: Session) -> dict:
    now = utcnow()
    reasons = health.readiness(app)
    worker = health.worker_status(db, now)
    return {
        "fleet_status": FORMAT,
        "version": __version__,
        "generated_at": _iso(now),
        "ready": not reasons,
        "backups": {item.kind: {"state": item.state,
                                "finished_at": _iso(item.row.finished_at) if item.row is not None else None}
                    for item in backups.latest(db)},
        "backup_problems": backups.problems(db, now),
        "telemetry": telemetry_summary(db, now.date()),
        "worker": {key: worker[key] for key in ("last_seen_at", "version", "stale_running_jobs", "schedules")},
        "worker_problems": worker["problems"],
    }


def render(app, db: Session) -> str:
    return json.dumps(collect(app, db), sort_keys=True)
