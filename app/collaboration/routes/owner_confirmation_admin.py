"""Admin, Owner confirmation (2.9.0): the organisation default, the automatic option, the categories.

Admins only. The page reads and writes through app/collaboration/services/confirmations.py (FINAL); this module
only reads the form, calls the service, commits or rolls back, flashes and renders. A refused
save re-renders the form with the service's messages, as the other admin settings pages do.
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import security
from app.models import User
from app.register.services import categories
from app.collaboration.services import confirmations
from app.templating import render
from app.deps import form_fields, get_db, user_dep

# Every state-changing route in this module needs the session CSRF token.
router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/owner-confirmation"


def _category_rows(db: Session) -> list[dict]:
    """Every category (registry order) with the frequency it confirms on and a link to its form."""
    registry = categories.registry(db)
    by_key = confirmations.category_months(db)
    default = confirmations.load(db).default_months
    return [{"key": entry.key, "label": entry.label,
             "months": f"{by_key[entry.key]} months" if by_key.get(entry.key) is not None
             else f"Default ({default} months)"}
            for entry in registry.entries.values()]


def _last_run(db: Session) -> dict | None:
    """The last scheduled run as {at: datetime, ok: bool, confirmed: int, message}, or None."""
    raw = confirmations.last_run(db)
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(str(raw.get("at")))
    except ValueError:
        at = None
    return {"at": at, "ok": raw.get("ok") is True, "confirmed": raw.get("confirmed"),
            "message": str(raw.get("message") or "")}


def _page(request: Request, db: Session, months: str = "", errors: list[str] | None = None,
          template: str | None = None, sightings: bool | None = None,
          grace_days: str | None = None) -> Response:
    """Render the summary, or the edit page (DDR-017) when asked or after a refused save.

    ``months``, ``sightings`` and ``grace_days`` are the re-shown inputs after a refused save."""
    config = confirmations.load(db)
    template = template or ("admin_owner_confirmation_edit.html" if errors else "admin_owner_confirmation.html")
    return render(
        request, template, nav="owner_confirmation", sightings=config.sightings_count if sightings is None else sightings,
        config=config, months=months or str(config.default_months),
        grace_days=str(config.initial_grace_days) if grace_days is None else grace_days,
        category_rows=_category_rows(db), last_run=_last_run(db), errors=errors or [],
    )


@router.get(PAGE)
def owner_confirmation_page(request: Request, db: Session = Depends(get_db),
                            user: User = Depends(user_dep("admin"))):
    """The organisation's owner confirmation settings and the per-category frequencies."""
    return _page(request, db)


@router.get(PAGE + "/edit")
def owner_confirmation_edit(request: Request, db: Session = Depends(get_db),
                            user: User = Depends(user_dep("admin"))):
    """DDR-017: the one form that changes the owner confirmation settings."""
    return _page(request, db, template="admin_owner_confirmation_edit.html")


@router.post(PAGE)
def save_settings(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin")),
                  form: dict[str, str] = Depends(form_fields)):
    """Save the default frequency and the automatic option; a refused save re-renders with what was typed."""
    errors = confirmations.save(db, form, user.email)
    if errors:
        db.rollback()
        return _page(request, db, months=str(form.get("default_months") or ""), errors=errors,
                     sightings=str(form.get("sightings_count") or "").strip().lower() in {"1", "on", "true", "yes"},
                     grace_days=str(form.get("initial_grace_days") or ""))
    db.commit()
    request.session["flash"] = "Owner confirmation settings saved."
    return RedirectResponse(PAGE, status_code=303)
