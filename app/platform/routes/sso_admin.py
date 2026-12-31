"""Admin page for Organisation & Microsoft sign-in settings (/admin/sign-in): Entra app registration,
organisation name, and listed Microsoft 365 sign-in tenants.

The page is a form over app/platform/services/sso.py and app/platform/services/organisation.py:
the services own validation, encryption, storage and audit. The client secret is write-only:
it is never re-filled and never shown, in a page or in an error re-render.

Admin consent: each listed tenant's admin consents once, through the address the page shows.
Microsoft sends the admin back to /admin/sso/consented with the tenant it consented for. That
value is shown (escaped, and only when it is a GUID), never used to sign anyone in or stored.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import security
from app.deps import form_fields, get_db, user_dep
from app.models import CompanyTenant, User
from app.platform.services import companies, organisation, sso
from app.platform.services.form_errors import FieldError, keyed
from app.templating import render

# Every state-changing route in this module needs the session CSRF token.
router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/sign-in"
CONSENTED = "/admin/sso/consented"
MAX_ERROR_TEXT = 500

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
          errors: list[str] | list[FieldError] | None = None, local_mfa_value: str | None = None,
          local_mfa_errors: list[str] | list[FieldError] | None = None,
          org_errors: list[FieldError] | None = None, org_values: dict[str, str] | None = None,
          template: str = "admin_sign_in.html") -> Response:
    """Render the summary or one edit page (DDR-017) from the stored settings, or from a refused submission."""
    config = sso.load(db)
    from app.platform.services import local_mfa, password_reset

    org = companies.first_company(db)
    ready = bool(config.client_id and config.redirect_base)
    consent_redirect_uri = config.redirect_base + CONSENTED if ready else ""
    all_tenants = db.query(CompanyTenant).order_by(CompanyTenant.id).all()
    org_tenants = [
        {
            "row": row,
            "url": organisation.consent_url(row.tenant_id, config.client_id, consent_redirect_uri) if ready else None,
        }
        for row in all_tenants
    ]

    return render(
        request, template, nav="sign_in",
        config=config, values=_values(config, submitted), errors=errors or [],
        break_glass_admins=sso.break_glass_admins(db),
        org=org, org_tenants=org_tenants, consent_redirect_uri=consent_redirect_uri,
        org_errors=org_errors or [], org_values=org_values or {},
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
                 user: User = Depends(user_dep("admin"))) -> Response:
    """The Organisation and Microsoft sign-in settings, filled from what is stored."""
    return _page(request, db)


@router.get("/admin/sign-in/edit")
def sign_in_edit_page(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("admin"))) -> Response:
    """DDR-017: the one form that changes the Microsoft sign-in settings."""
    return _page(request, db, template="admin_sign_in_edit.html")


@router.get("/admin/sign-in/local-mfa/edit")
def local_mfa_edit_page(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin"))) -> Response:
    """DDR-017: the one form that changes who must use an authenticator app for password sign-in."""
    return _page(request, db, template="admin_sign_in_local_mfa.html")


@router.get("/admin/sign-in/password-reset/edit")
def password_reset_edit_page(request: Request, db: Session = Depends(get_db),
                             user: User = Depends(user_dep("admin"))) -> Response:
    """DDR-017: the one form that switches password reset by email on or off (it posts to password_reset.py)."""
    return _page(request, db, template="admin_sign_in_password_reset.html")


@router.post("/admin/sign-in")
def save_sign_in(request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("admin")),
                 form: dict[str, str] = Depends(form_fields)) -> Response:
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
                   form: dict[str, str] = Depends(form_fields)) -> Response:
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


@router.post("/admin/sign-in/organisation")
def rename_organisation(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin")),
                        form: dict[str, str] = Depends(form_fields)) -> Response:
    """Rename this instance's organisation (Wave 11, Item 9)."""
    try:
        org = organisation.rename(db, form.get("name", ""), user.email)
    except companies.CompanyError as exc:
        db.rollback()
        return _page(request, db, org_errors=[FieldError(str(exc), "org-name")],
                     org_values={"org-name": form.get("name", "")})
    db.commit()
    request.session["flash"] = f"Organisation renamed to {org.name}."
    return RedirectResponse(PAGE, status_code=303)


@router.post("/admin/sign-in/tenants")
def tenant_add(request: Request, db: Session = Depends(get_db),
               user: User = Depends(user_dep("admin")),
               form: dict[str, str] = Depends(form_fields)) -> Response:
    """List a Microsoft 365 sign-in tenant for this organisation (Wave 11, Item 9)."""
    try:
        organisation.add_tenant(db, form.get("tenant_id", ""), user.email)
    except companies.CompanyError as exc:
        db.rollback()
        return _page(request, db, org_errors=[FieldError(str(exc), "org-tenant-id")],
                     org_values={"org-tenant-id": form.get("tenant_id", "")})
    db.commit()
    sso.refresh_policy(request.app, db)
    request.session["flash"] = "Microsoft 365 tenant listed. Its admin consents once with the link beside it."
    return RedirectResponse(PAGE, status_code=303)


@router.post("/admin/sign-in/tenants/{tenant_row_id}/delete")
def tenant_remove(tenant_row_id: int, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin"))) -> Response:
    """Remove a listed Microsoft 365 sign-in tenant (Wave 11, Item 9)."""
    row = db.get(CompanyTenant, tenant_row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="No such tenant")
    organisation.remove_tenant(db, row, user.email)
    db.commit()
    sso.refresh_policy(request.app, db)
    request.session["flash"] = "Tenant removed. People from it can no longer sign in."
    return RedirectResponse(PAGE, status_code=303)


@router.get(CONSENTED)
def sso_consented(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin")),
                  tenant: str = "", admin_consent: str = "", error: str = "",
                  error_description: str = "") -> Response:
    """Where Microsoft sends the admin after consent. Shows the answer; signs nobody in and stores nothing."""
    guid = sso.normalise_guid(tenant)
    who = f"tenant {guid}" if guid else "an unknown tenant"
    if error:
        detail = (error_description.strip() or error)[:MAX_ERROR_TEXT]
        message = f"Consent was not given for {who}: {detail}"
    elif admin_consent.strip().lower() == "true":
        message = f"Consent given for {who}."
    else:
        message = f"Microsoft sent no consent answer for {who}."
    return render(request, "admin_sso_consented.html", nav="sign_in", message=message)
