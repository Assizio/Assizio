"""Settings, Connectors, Warranty lookups (2.46.0, FINAL; docs/CONNECTORS-FIXES-2.46.0-SPEC.md, design calls 11 to 19).

FINAL because it handles the maker's key: the key is write-only (never put back into a page), stored encrypted by
services/warranty.save_settings, and failures show only what the maker answered, never the key. Admins only (connector
settings stay Admin). The template (admin_warranty.html) is built on this context.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.connectors import warranty as makers
from app.models import User
from app.security import require_csrf
from app.platform.services import jobs
from app.register.services import warranty
from app.templating import render
from app.deps import form_fields, get_db, user_dep
from app.m365.services.listing_guard import last_import_view

router = APIRouter()
PAGE = "/admin/warranty"


def _page(request: Request, db: Session, errors: list | None = None, values: dict | None = None,
          status_code: int = 200, template: str = "admin_warranty.html") -> Response:
    cfg = warranty.config(db)
    return render(
        request, template, status_code=status_code, nav="warranty", title="Warranty lookups",
        config=cfg, values=values or {"lenovo_enabled": cfg.lenovo_enabled, "replace_typed": cfg.replace_typed},
        errors=errors or [], last_run=last_import_view(warranty.last_run(db)),
        encryption_ready=bool(request.app.state.settings.encryption_key), recheck_days=warranty.RECHECK_DAYS,
        batch=makers.BATCH, makers_not_built=("Dell", "HP"),
    )


@router.get(PAGE)
def warranty_page(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin"))) -> Response:
    return _page(request, db)


@router.get(PAGE + "/edit")
def warranty_edit_page(request: Request, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("admin"))) -> Response:
    return _page(request, db, template="admin_warranty_edit.html")


@router.post(PAGE)
def save_warranty_settings(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                           _csrf: object = Depends(require_csrf),
                           form: dict[str, str] = Depends(form_fields)) -> Response:
    errors = warranty.save_settings(db, request.app.state.settings.encryption_key, form, user.email)
    if errors:
        db.rollback()
        return _page(request, db, errors, {"lenovo_enabled": warranty.form_bool(form.get("lenovo_enabled")),
                                           "replace_typed": warranty.form_bool(form.get("replace_typed"))},
                     template="admin_warranty_edit.html")
    db.commit()
    request.session["flash"] = "Warranty lookup settings saved."
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/test")
def test_warranty(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                  _csrf: object = Depends(require_csrf)) -> Response:
    factory = getattr(request.app.state, "warranty_client_factory", None)
    kwargs = {"client_factory": factory} if factory else {}
    ok, message = warranty.test_connection(db, request.app.state.settings.encryption_key, "lenovo", **kwargs)
    request.session["flash"] = message if ok else f"The test failed: {message}"
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/run")
def run_warranty(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                 _csrf: object = Depends(require_csrf)) -> Response:
    request.session["flash"] = jobs.request_run(db, "lookup.warranty", "The warranty lookup", actor=user.email)
    db.commit()
    return RedirectResponse(PAGE, status_code=303)
