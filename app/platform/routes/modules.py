"""Settings, Modules and modes (3.10.0, issue #520 Slice 1A): turn the optional modules on and off.

Admins only. The rules are app/platform/services/modules.py: this module reads the form, saves every module's choice
(audited), commits and redirects. Turning a module off deletes nothing.

Commercial licence management routes live in ``ee/licensing/routes.py`` when installed.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.deps import form_fields, get_db, user_dep
from app.models import User
from app.platform import extensions
from app.platform.services import entitlements, modules
from app.security import require_csrf
from app.templating import render

router = APIRouter()

PAGE = "/admin/modules"
LICENCE_PAGE = "/admin/modules/licence"
SOURCE_TEXT = {
    modules.SOURCE_ADMIN: "Set by an admin.",
    modules.SOURCE_RECORDS: "On because it already holds records.",
    modules.SOURCE_CONNECTOR: "Off because {connector} runs this work.",
    modules.SOURCE_DEFAULT: "The standard setting.",
}


def _rows(db: Session, state: entitlements.EntitlementState | None = None) -> list[dict]:
    states = modules.states(db)
    rows = []
    for key, module in modules.MODULES.items():
        if state is not None and module.entitlement and not state.can_read(module.entitlement):
            continue
        mod_state = states[key]
        rows.append({
            "key": key, "label": module.label, "purpose": module.purpose, "advice": module.advice,
            "enabled": mod_state.enabled, "managed_by": mod_state.managed_by,
            "why": SOURCE_TEXT[mod_state.source].format(connector=mod_state.managed_by or "a connector"),
        })
    return rows


@router.get(PAGE)
def modules_page(request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("admin"))) -> Response:
    """DDR-017: the saved choices, read-only."""
    state = entitlements.current(request)
    edition_rows, can_manage = extensions.load().edition_summary(request)
    return render(
        request,
        "admin_modules.html",
        nav="modules",
        rows=_rows(db, state),
        edition_rows=edition_rows,
        can_manage_licence=can_manage,
        licence_page=LICENCE_PAGE,
    )


@router.get(PAGE + "/edit")
def modules_edit(request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("admin"))) -> Response:
    """The switches as one form."""
    state = entitlements.current(request)
    rows = [row for row in _rows(db, state) if state.can_write(modules.MODULES[row["key"]].entitlement)]
    return render(request, "admin_modules_edit.html", nav="modules", rows=rows)


@router.post(PAGE)
def save_modules(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                 _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    state = entitlements.current(request)
    chosen = {
        key: form.get(key) == "on" if state.can_write(module.entitlement) else modules.enabled(db, key)
        for key, module in modules.MODULES.items()
    }
    modules.save(db, chosen, user.email)
    db.commit()
    request.session["flash"] = "Modules and modes saved."
    return RedirectResponse(PAGE, status_code=303)
