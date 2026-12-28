"""Admin page for Microsoft sign-in settings (/admin/sign-in): the Entra app registration.

The page is a form over app/platform/services/sso.py and nothing else: the service owns validation,
encryption, storage and audit. This module reads the form, calls the service, commits or
rolls back, refreshes the cached sign-in policy and renders. The client secret is
write-only: it is never re-filled and never shown, in a page or in an error re-render.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import security
from app.models import User
from app.platform.services import sso
from app.platform.services.form_errors import keyed
from app.templating import render
from app.deps import form_fields, get_db, user_dep

# Every state-changing route in this module needs the session CSRF token.
router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/sign-in"

# The text fields the form edits; the client secret is deliberately absent (write-only).
TEXT_FIELDS = ("tenant_id", "client_id", "redirect_base")

# The checkboxes, read exactly as sso.save reads them (the form sends _checkboxes=1).
CHECKBOXES = ("enabled", "require_mfa", "auto_create", "password_sign_in")


SIGN_IN_ERROR_FIELDS = (
    ("The directory (tenant)", "tenant_id"), ("The application (client)", "client_id"),
    ("The client secret", "client_secret"), ("The register's address", "redirect_base"),
    ("The port in the register's address", "redirect_base"),
    ("Password sign-in can only", "password_sign_in"), ("Mark at least one", "password_sign_in"),
)


def _ticked(form: dict[str, str], name: str, current: bool) -> bool:
    """A checkbox exactly as sso.save reads it: a missing box is off when the form sent _checkboxes=1."""
    if name not in form:
        return False if form.get("_checkboxes") == "1" else current
    return (form.get(name) or "").strip().lower() in {"1", "on", "true", "yes"}


def _values(config: sso.SsoConfig, submitted: dict[str, str] | None = None) -> dict[str, object]:
    """The values the form shows: the stored settings, or a rejected submission's text and boxes."""
    values: dict[str, object] = {
        "tenant_id": config.tenant_id,
        "client_id": config.client_id,
        "redirect_base": config.redirect_base,
        "enabled": config.enabled,
        "require_mfa": config.require_mfa,
        "auto_create": config.auto_create,
        "password_sign_in": config.password_sign_in,
    }
    if submitted is None:
        return values
    for key in TEXT_FIELDS:
        if key in submitted:
            values[key] = submitted[key]
    for key in CHECKBOXES:
        values[key] = _ticked(submitted, key, bool(values[key]))
    return values


def _page(request: Request, db: Session, *, submitted: dict[str, str] | None = None,
          errors: list[str] | None = None, local_mfa_value: str | None = None,
          local_mfa_errors: list[str] | None = None, template: str = "admin_sign_in.html"):
    """Render the summary or one edit page (DDR-017) from the stored settings, or from a refused submission."""
    config = sso.load(db)
    from app.platform.services import local_mfa, password_reset

    return render(
        request, template, nav="sign_in",
        config=config, values=_values(config, submitted), errors=errors or [],
        break_glass_admins=sso.break_glass_admins(db),
        # 2.18.0: who must use an authenticator app for password sign-in.
        local_mfa_mode=local_mfa_value if local_mfa_value is not None else config.local_mfa,
        local_mfa_modes=local_mfa.MODES, local_mfa_labels=local_mfa.MODE_LABELS,
        local_mfa_errors=local_mfa_errors or [], local_mfa_available=local_mfa.available(request.app),
        admin_has_app=local_mfa.has_app(request.state.user) if request.state.user is not None else False,
        # 2.19.0: self-service password reset by email: the switch and why it cannot be on yet (None when it can).
        password_reset_on=config.password_reset, password_reset_problem=password_reset.why_not_ready(db, request.app),
    )


@router.get("/admin/sign-in")
def sign_in_page(request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("admin"))):
    """The Microsoft sign-in settings, filled from what is stored."""
    return _page(request, db)


@router.get("/admin/sign-in/edit")
def sign_in_edit_page(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("admin"))):
    """DDR-017: the one form that changes the Microsoft sign-in settings."""
    return _page(request, db, template="admin_sign_in_edit.html")


@router.get("/admin/sign-in/local-mfa/edit")
def local_mfa_edit_page(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin"))):
    """DDR-017: the one form that changes who must use an authenticator app for password sign-in."""
    return _page(request, db, template="admin_sign_in_local_mfa.html")


@router.get("/admin/sign-in/password-reset/edit")
def password_reset_edit_page(request: Request, db: Session = Depends(get_db),
                             user: User = Depends(user_dep("admin"))):
    """DDR-017: the one form that switches password reset by email on or off (it posts to password_reset.py)."""
    return _page(request, db, template="admin_sign_in_password_reset.html")


@router.post("/admin/sign-in")
def save_sign_in(request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("admin")),
                 form: dict[str, str] = Depends(form_fields)):
    """Apply the form through the sign-in service: commit and redirect, or roll back and
    re-render with the service's messages and the submitted values (never the secret)."""
    errors = sso.save(db, request.app.state.settings.encryption_key, form, user.email)
    if errors:
        db.rollback()
        return _page(request, db, submitted=form, errors=[keyed(e, SIGN_IN_ERROR_FIELDS) for e in errors],
                     template="admin_sign_in_edit.html")
    db.commit()
    sso.refresh_policy(request.app, db)
    request.session["flash"] = "Sign-in settings saved."
    return RedirectResponse(PAGE, status_code=303)


@router.post("/admin/sign-in/local-mfa")
def save_local_mfa(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                   form: dict[str, str] = Depends(form_fields)):
    """Who must use an authenticator app for password sign-in (2.18.0, services/local_mfa.save_mode)."""
    from app.platform.services import local_mfa

    mode = (form.get("local_mfa") or "").strip()
    errors = local_mfa.save_mode(db, request.app, mode, user)
    if errors:
        db.rollback()
        return _page(request, db, local_mfa_value=mode if mode in local_mfa.MODES else None, local_mfa_errors=[
                         keyed(e, (("Choose who must", "local_mfa"),)) for e in errors],
                     template="admin_sign_in_local_mfa.html")
    db.commit()
    sso.refresh_policy(request.app, db)
    request.session["flash"] = f"Authenticator app for password sign-in: {local_mfa.MODE_LABELS[mode]}."
    return RedirectResponse(PAGE, status_code=303)
