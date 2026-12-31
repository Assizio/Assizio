"""Backups status page (2.51.0, docs/HOSTED-SERVICE-SPEC.md design call 13).

- GET /admin/backups: on a register we host, organisation admins see the latest nightly copy, month-end copy, daily server backup and
  restore test, each with when it ran and whether it worked. Nothing about where copies are kept.
  On any other register it says what to copy instead, and shows results only if its server records some (#1006).
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import hosting, security
from app.models import User
from app.platform.services import backups
from app.templating import render
from app.deps import get_db, user_dep

router = APIRouter(dependencies=[Depends(security.require_csrf)])

# Only the messages our own scripts record are shown (#407): the step names of deploy/hosted/backup.sh ("<step>
# failed"), the server backup check's sentences and the restore test's result. Anything else, whatever words it holds,
# is replaced with a plain sentence, because a stored message can hold a path, a host name or a provider error that the
# register's own scrub (logging_setup.scrub) does not remove.
_STEPS = ("start", "check the settings", "check the public key", "check the keys", "sign in",
          "make the temporary folder", "open the database snapshot", "database dump", "files copy", "row counts",
          "checksums", "upload to the nightly container", "upload to the month-end container", "record the result")
ALLOWED_MESSAGES = re.compile(
    "|".join([
        "(?:" + "|".join(re.escape(step) for step in _STEPS) + ") failed",
        "server backup [A-Za-z]{1,40}",
        "no server backup in the last day",
        "the server backup check is not configured",
        "could not sign in to read the server backup",
        "could not read the server backup jobs",
        "restore test (?:passed|failed)",
    ]))
FAILED_TEXT = "This copy did not finish. Ask our support team if you need the details."
SELF_HOSTED_FAILED_TEXT = "This copy did not finish. The person who looks after this register's server has the details."  # #1006
STATE_LABELS = {"ok": "Worked", "failed": "Failed", "never": "Not run yet"}
STATE_TONES = {"ok": "ok", "failed": "bad", "never": "muted"}


def _shown_message(message: str) -> str:
    text = message or ""
    if not ALLOWED_MESSAGES.fullmatch(text.strip()):
        return FAILED_TEXT if hosting.hosted() else SELF_HOSTED_FAILED_TEXT
    return text


def _backup_rows(db: Session) -> list[dict]:
    rows = []
    for item in backups.latest(db):
        finished = item.row.finished_at if item.row is not None else None
        message = _shown_message(item.row.message) if item.row is not None and item.state == "failed" else ""
        rows.append({"label": item.label, "state": STATE_LABELS[item.state], "tone": STATE_TONES[item.state],
                     "finished": finished, "message": message})
    return rows


@router.get("/admin/backups")
def admin_backups(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin"))) -> Response:
    rows = _backup_rows(db)
    return render(request, "admin_backups.html", nav="backups", rows=rows,
                  recorded=any(row["finished"] for row in rows))
