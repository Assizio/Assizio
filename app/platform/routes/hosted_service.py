"""Backups, telemetry notice and the support telemetry page (2.51.0, docs/HOSTED-SERVICE-SPEC.md design calls 13, 23
and 27). Pages are task Y3.

- GET /admin/backups: on a register we host, organisation admins see the latest nightly copy, month-end copy, daily server backup and
  restore test, each with when it ran and whether it worked. Nothing about where copies are kept.
  On any other register it says what to copy instead, and shows results only if its server records some (#1006).
- GET /admin/telemetry: organisation admins see what is recorded, what never is, whether it is on and how long it is
  kept. POST /admin/telemetry switches it off or back on for the organisation (3.12.0, #303; never for one person).
- GET /support/telemetry and GET /support/telemetry.csv: support operators only (the 2.36.0 support sign-in, never a
  register user).
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import hosting, security
from app.models import SupportOperator, User
from app.platform.services import backups, support_access, telemetry, telemetry_export, telemetry_views
from app.templating import render
from app.deps import form_fields, get_db, user_dep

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


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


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


def _require_telemetry_notice(request: Request) -> None:
    if not telemetry.notice_available(getattr(request.app.state, "settings", None)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")


@router.get("/admin/telemetry")
def admin_telemetry(request: Request, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin"))) -> Response:
    _require_telemetry_notice(request)
    return render(request, "admin_telemetry.html", nav="telemetry_notice", on=telemetry.recording(db),
                  server_on=telemetry.enabled(), organisation_on=telemetry.organisation_allows(db),
                  raw_days=telemetry.RAW_DAYS, daily_years=telemetry.DAILY_DAYS // 365)


@router.get("/admin/telemetry/edit")
def admin_telemetry_edit(request: Request, db: Session = Depends(get_db),
                         user: User = Depends(user_dep("admin"))) -> Response:
    """DDR-017: the one switch, as a form."""
    _require_telemetry_notice(request)
    return render(request, "admin_telemetry_edit.html", nav="telemetry_notice",
                  server_on=telemetry.enabled(), organisation_on=telemetry.organisation_allows(db))


@router.post("/admin/telemetry")
def admin_telemetry_save(request: Request, db: Session = Depends(get_db),
                         user: User = Depends(user_dep("admin")),
                         form: dict[str, str] = Depends(form_fields)) -> Response:
    _require_telemetry_notice(request)
    record = form.get("record") == "on"
    if telemetry.set_organisation_choice(db, record, user.email):
        db.commit()
        request.session["flash"] = ("Usage information is switched on for your organisation." if record
                                    else "Usage information is switched off for your organisation.")
    return RedirectResponse(url="/admin/telemetry", status_code=303)


@router.get("/support/telemetry")
def support_telemetry(request: Request, db: Session = Depends(get_db),
                      op: SupportOperator = Depends(support_access.current_operator)) -> Response:
    days = telemetry_views.days_from(request.query_params.get("days"))
    return _no_store(render(
        request, "support_telemetry.html", operator=op, days=days, periods=telemetry_views.PERIODS,
        use=telemetry_views.use_by_feature(db, days), errors=telemetry_views.errors_by_feature(db, days),
        slow=telemetry_views.slowest_actions(db), syncs=telemetry_views.sync_durations(db),
        release=telemetry_views.release_comparison(db), warnings=telemetry_views.warnings(db)))


@router.get("/support/telemetry.csv")
def support_telemetry_csv(request: Request, db: Session = Depends(get_db),
                          op: SupportOperator = Depends(support_access.current_operator)) -> Response:
    raw = (request.query_params.get("days") or "").strip()
    days = max(1, min(int(raw), 730)) if raw.isdigit() and len(raw) <= 4 else 30  # the bounds of telemetry-export
    response = Response(telemetry_export.export(db, "csv", days), media_type="text/csv")
    response.headers["Content-Disposition"] = 'attachment; filename="telemetry.csv"'
    return _no_store(response)
