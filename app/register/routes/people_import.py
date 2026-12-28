"""Admin, People and teams import (2.9.0): Entra settings and import, and the CSV import.

FINAL because it handles the Entra client secret: the secret is write-only (never
put back into a page), stored encrypted by services/teams.save_directory, and import failures show
only the step and Microsoft Graph's error code. Admins only. The template (admin_people_import.html)
is built on this context; see docs/OWNER-CONFIRMATION-SPEC.md.
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.models import User
from app.security import require_csrf
from app.platform.services import jobs
from app.register.services import teams
from app.templating import render
from app.deps import form_fields, form_files, get_db, user_dep

router = APIRouter()
PAGE = "/admin/people-import"


def _when(record: dict | None) -> dict | None:
    if not record:
        return None
    try:
        at = datetime.fromisoformat(str(record.get("at")))
    except ValueError:
        at = None
    return {"at": at, "ok": record.get("ok") is True, "message": str(record.get("message") or "")}


def _page(request: Request, db: Session, errors: list[str] | None = None, values: dict | None = None,
          csv_result: teams.ImportResult | None = None, status_code: int = 200) -> Response:
    config = teams.directory_config(db)
    return render(
        request, "admin_people_import.html", status_code=status_code, nav="people_import",
        config=config, values=values or {"tenant_id": config.tenant_id, "client_id": config.client_id},
        errors=errors or [], last_import=_when(teams.last_import(db)), csv_result=csv_result,
        csv_columns=teams.CSV_COLUMNS, encryption_ready=bool(request.app.state.settings.encryption_key),
    )


@router.get(PAGE)
def people_import_page(request: Request, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("admin"))) -> Response:
    return _page(request, db)


@router.post(PAGE + "/entra")
def save_entra_settings(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                        _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    errors = teams.save_directory(db, request.app.state.settings.encryption_key, form, user.email)
    if errors:
        db.rollback()
        return _page(request, db, errors,
                     {"tenant_id": str(form.get("tenant_id") or ""), "client_id": str(form.get("client_id") or "")})
    db.commit()
    request.session["flash"] = "Entra import settings saved."
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/entra/run")
def run_entra_import(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                     _csrf: object = Depends(require_csrf)) -> Response:
    request.session["flash"] = jobs.request_run(db, "import.entra", "The Entra import", actor=user.email)
    db.commit()
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/csv")
def csv_import(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
               _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields),
               files: dict[str, bytes] = Depends(form_files)) -> Response:
    """Check the file (preview), or import it when ``confirm`` is set. All or nothing."""
    data = files.get("file")
    if not data:
        return _page(request, db, ["Choose a CSV file."])
    apply = str(form.get("confirm") or "") == "yes"
    result = teams.import_csv(db, data, user.email, apply=apply, actor_user=user)
    if result.errors or not apply:
        db.rollback()
        return _page(request, db, csv_result=result)
    db.commit()
    request.session["flash"] = (f"Imported {result.rows} rows: {result.people_created} people added, "
                                f"{result.teams_created} teams created, {result.members_added} memberships added.")
    return RedirectResponse(PAGE, status_code=303)
