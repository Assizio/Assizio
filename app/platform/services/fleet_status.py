"""One tenant's health in one JSON document, for the fleet operator (#413; docs/HOSTED-SERVICE-SPEC.md call 32).

``python -m app.cli fleet-status`` prints it. deploy/hosted/fleet/fleet.py runs that command on each tenant (over SSH
or ``az vm run-command``, the same way it runs upgrades) and puts the answers side by side. Running a command on the
server is the access control: there is no new web endpoint and no token.

The worker's newest heartbeat, its stale running jobs and each schedule's last start come from the job tables (#488);
``worker_problems`` lists a worker unseen for 2 minutes and a daily schedule that last ran over 26 hours ago.

Only what the register already shows its own admins: whether it is ready, the latest result of each backup kind (when
and whether it worked, no message, no storage detail), what ``backup-check`` would report, and worker health.
"""
from __future__ import annotations

import json

from sqlalchemy.orm import Session

from app import __version__
from app.platform.services import backups, health
from app.models import utcnow

FORMAT = 1


def _iso(moment) -> str | None:
    return moment.replace(microsecond=0).isoformat() + "Z" if moment is not None else None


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
        "worker": {key: worker[key] for key in ("last_seen_at", "version", "stale_running_jobs", "schedules")},
        "worker_problems": worker["problems"],
    }


def render(app, db: Session) -> str:
    return json.dumps(collect(app, db), sort_keys=True)
