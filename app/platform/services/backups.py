"""Backup results in the register (2.51.0, #88; docs/HOSTED-SERVICE-SPEC.md, design calls 12 to 14).

The server's backup scripts (deploy/hosted/) record each result with ``python -m app.cli backup-record``. The register
keeps only the kind, the times, whether it worked, the size and a short scrubbed message: never the storage account,
container, file name or key. Organisation admins see the latest result of each kind on Settings, Backups.

``python -m app.cli backup-check`` runs each morning (cron, after the nightly copy and the server backup): it fails
when the latest nightly copy or server backup is missing (none finished in the last 26 hours) or failed, so the job
result emails our support accounts that morning (app/platform/services/job_runs.py). It never emails the organisation.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.logging_setup import scrub
from app.models import BackupRun, utcnow

KINDS = ("nightly", "monthly", "server", "restore_test")
KIND_LABELS = {
    "nightly": "Nightly copy",
    "monthly": "Month-end copy",
    "server": "Daily server backup",
    "restore_test": "Restore test",
}
CHECKED = ("nightly", "server")
FRESH_HOURS = 26
KEEP_DAYS = 400


class BackupError(Exception):
    """A result that cannot be recorded; the message is safe to print."""


def record(db: Session, kind: str, ok: bool, started_at: datetime | None = None, size_bytes: int | None = None,
           message: str = "") -> BackupRun:
    """Store one result. Flushes; the caller commits."""
    if kind not in KINDS:
        raise BackupError(f"Unknown backup kind {kind!r}; use one of {', '.join(KINDS)}.")
    if size_bytes is not None and size_bytes < 0:
        raise BackupError("The size cannot be negative.")
    now = utcnow()
    row = BackupRun(kind=kind, started_at=started_at or now, finished_at=now, ok=bool(ok), size_bytes=size_bytes,
                    message=scrub(message or "")[:300])
    db.add(row)
    db.query(BackupRun).filter(BackupRun.finished_at < now - timedelta(days=KEEP_DAYS)).delete()
    db.flush()
    return row


@dataclass(frozen=True)
class Latest:
    kind: str
    label: str
    row: BackupRun | None

    @property
    def state(self) -> str:
        """ok, failed or never."""
        if self.row is None:
            return "never"
        return "ok" if self.row.ok else "failed"


def latest(db: Session) -> list[Latest]:
    """The latest result of each kind, in KINDS order (one query per kind; four rows at most)."""
    out = []
    for kind in KINDS:
        row = (db.query(BackupRun).filter(BackupRun.kind == kind)
               .order_by(BackupRun.finished_at.desc(), BackupRun.id.desc()).first())
        out.append(Latest(kind, KIND_LABELS[kind], row))
    return out


def problems(db: Session, now: datetime | None = None) -> list[str]:
    """What backup-check reports: a nightly copy or server backup missing for 26 hours, or failed."""
    now = now or utcnow()
    found = []
    for item in latest(db):
        if item.kind not in CHECKED:
            continue
        if item.row is None or item.row.finished_at < now - timedelta(hours=FRESH_HOURS):
            found.append(f"{item.label}: none finished in the last {FRESH_HOURS} hours.")
        elif not item.row.ok:
            found.append(f"{item.label}: the latest one failed.")
    return found
