"""Authenticator app pages (2.18.0): the code step at sign-in, set-up, recovery codes and removal.

The rules live in app/platform/services/local_mfa.py and app/security.py (FINAL); this module reads forms, calls them,
commits and renders. Pages that show a secret or recovery codes send ``Cache-Control: no-store``.

Context the templates get:
- ``login_code.html``: ``error`` (text or None), ``email`` (the pending account's address).
- ``login_enrol.html``: ``enrolment`` (local_mfa.Enrolment: ``secret_text``, ``qr_data_uri``) while setting up,
  ``codes`` (list of recovery codes, once confirmed, else None), ``next_url`` (where Continue goes), ``error``,
  ``email``, ``apps`` (the authenticator app names to mention). Once confirmed the session is real, so the
  codes' download form posts to ``/account/mfa/codes.txt`` (field ``codes``, repeated).
- ``account_mfa.html``: ``has_app``, ``enabled_at`` (datetime or None), ``remaining`` (unused recovery codes),
  ``required`` (the admin's setting requires an app for this account), ``available`` (ENCRYPTION_KEY set),
  ``enrolment`` (when no app yet and available, else None), ``codes`` (new recovery codes to show once, else
  None), ``errors`` (list), ``apps``.
"""
from __future__ import annotations

import re
import time

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import security
from app.ids import parse_id
from app.models import User, utcnow
from app.product import DEFAULT_PRODUCT_NAME
from app.platform.services import audit, branding, local_mfa
from app.platform.services.form_errors import FieldError
from app.templating import render
from app.platform.routes.admin import _get_user_or_404, _guard_owner
from app.deps import form_values, get_db, user_dep
from app.platform.services.client_address import throttle_address

router = APIRouter(dependencies=[Depends(security.require_csrf)])

APPS = ("Microsoft Authenticator", "Google Authenticator", "Keeper", "1Password")
THROTTLE_ERROR = "Too many sign-in attempts from your network. Wait a few minutes and try again."
EXPIRED = "Your sign-in took too long. Sign in again."
_CODE_TEXT_RE = re.compile(r"^[A-Z2-7]{4}-[A-Z2-7]{5}-[A-Z2-7]{5}$")


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


def _issuer(request: Request) -> str:
    return DEFAULT_PRODUCT_NAME


def _expired(request: Request) -> Response:
    request.session["flash"] = EXPIRED
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)


def _throttled(request: Request) -> bool:
    throttle = security.throttle(request, "login_throttle")
    return not throttle.allow(throttle_address(request), time.monotonic())


def _acquire(request: Request) -> bool:
    """Count this code attempt before it is checked, unless the network has none left (one step, after 3.19.1)."""
    throttle = security.throttle(request, "login_throttle")
    return throttle.acquire(throttle_address(request), time.monotonic())


def _release(request: Request) -> None:
    security.throttle(request, "login_throttle").release(throttle_address(request), time.monotonic())


def _finish(request: Request, db: Session, user: User, how: str) -> str:
    """Start the real session after the code step: audited, marked as having passed it."""
    next_url = security.pending_next(request)
    audit.record(db, user.email, "login", "user", user.id, f"Signed in with a password and {how}")
    user.last_sign_in_at = utcnow()  # #381: recorded when the code step passes, not at the password
    db.commit()
    security.start_session(request, user, via="password")
    security.mark_mfa(request)
    return next_url


# ------------------------------------------------------------------ the code step at sign-in
@router.get("/login/code")
def code_page(request: Request) -> Response:
    user = security.pending_user(request)
    if user is None:
        return _expired(request)
    if not local_mfa.has_app(user):
        return RedirectResponse("/login/enrol", status_code=status.HTTP_303_SEE_OTHER)
    return _no_store(render(request, "login_code.html", error=None, email=user.email))


@router.post("/login/code")
def code_submit(request: Request, db: Session = Depends(get_db), code: str = Form("")) -> Response:
    if _throttled(request):
        user = security.pending_user(request)
        return _no_store(render(request, "login_code.html", status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                                error=THROTTLE_ERROR, email=user.email if user else ""))
    user = security.pending_user(request)
    if user is None:
        return _expired(request)
    if not local_mfa.has_app(user):
        return RedirectResponse("/login/enrol", status_code=status.HTTP_303_SEE_OTHER)
    if not _acquire(request):
        return _no_store(render(request, "login_code.html", status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                                error=THROTTLE_ERROR, email=user.email))
    result = local_mfa.check(db, request.app, user, code[:64])
    if result.ok:
        _release(request)  # a right code is not a failed guess
    else:
        audit.record(db, user.email, "login_failed", "user", user.id, "Wrong authenticator code")
        db.commit()
        return _no_store(render(request, "login_code.html", error=FieldError(result.message, "code"),
                                email=user.email))
    how = "an authenticator app" if result.method == "app" else "a recovery code"
    next_url = _finish(request, db, user, how)
    if result.method == "recovery":
        db.refresh(user)
        left = local_mfa.remaining_codes(db, user)
        local_mfa.notify(db, request.app.state.settings.encryption_key, user, local_mfa.EVENT_RECOVERY,
                         branding.for_request(request))
        db.commit()
        request.session["flash"] = (f"You signed in with a recovery code. {left} left. If your phone is lost, set "
                                    "up your authenticator app again under Account.")
    return RedirectResponse(next_url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/login/enrol")
def enrol_page(request: Request) -> Response:
    user = security.pending_user(request)
    if user is None:
        return _expired(request)
    if local_mfa.has_app(user):
        return RedirectResponse("/login/code", status_code=status.HTTP_303_SEE_OTHER)
    if not local_mfa.enforced_for(request.app, user):
        return _expired(request)
    enrolment = local_mfa.begin_enrolment(request, user, _issuer(request))
    return _no_store(render(request, "login_enrol.html", enrolment=enrolment, codes=None, next_url="/",
                            error=None, email=user.email, apps=APPS))


@router.post("/login/enrol")
def enrol_submit(request: Request, db: Session = Depends(get_db), code: str = Form("")) -> Response:
    if _throttled(request):
        return _no_store(render(request, "login_enrol.html", status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                                enrolment=None, codes=None, next_url="/", error=THROTTLE_ERROR, email="", apps=APPS))
    user = security.pending_user(request)
    if user is None:
        return _expired(request)
    if local_mfa.has_app(user) or not local_mfa.enforced_for(request.app, user):
        return RedirectResponse("/login/code" if local_mfa.has_app(user) else "/login",
                                status_code=status.HTTP_303_SEE_OTHER)
    if user.locked_until and user.locked_until > utcnow():  # 3.7.0 (#493): locked since the password: stays locked
        request.session.pop(security.PENDING_KEY, None)
        return _expired(request)
    if not _acquire(request):
        return _no_store(render(request, "login_enrol.html", status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                                enrolment=None, codes=None, next_url="/", error=THROTTLE_ERROR, email="", apps=APPS))
    try:
        codes = local_mfa.confirm_enrolment(db, request, user, code[:64])
    except local_mfa.MfaError as exc:
        db.rollback()
        enrolment = local_mfa.begin_enrolment(request, user, _issuer(request))
        return _no_store(render(request, "login_enrol.html", enrolment=enrolment, codes=None, next_url="/",
                                error=FieldError(str(exc), "code"), email=user.email, apps=APPS))
    _release(request)
    # 3.7.0 (#493): the password no longer clears the count; the code step does (here, as for local_mfa.check).
    user.failed_logins, user.locked_until = 0, None
    next_url = _finish(request, db, user, "a new authenticator app")
    local_mfa.notify(db, request.app.state.settings.encryption_key, user, local_mfa.EVENT_SET_UP,
                     branding.for_request(request))
    db.commit()
    return _no_store(render(request, "login_enrol.html", enrolment=None, codes=codes, next_url=next_url,
                            error=None, email=user.email, apps=APPS))


# ------------------------------------------------------------------ Account, Authenticator app
def _account_page(request: Request, db: Session, user: User, *, codes: list[str] | None = None,
                  errors: list[str] | None = None) -> Response:
    has_app = local_mfa.has_app(user)
    available = local_mfa.available(request.app)
    enrolment = local_mfa.begin_enrolment(request, user, _issuer(request)) if not has_app and available else None
    return _no_store(render(
        request, "account_mfa.html", nav="account",
        has_app=has_app, enabled_at=user.mfa_enabled_at,
        remaining=local_mfa.remaining_codes(db, user) if has_app else 0,
        required=local_mfa.required_for(local_mfa.sso.current_policy(request.app), user), available=available,
        enrolment=enrolment, codes=codes, errors=errors or [], apps=APPS,
    ))


@router.get("/account/mfa")
def account_mfa(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff"))) -> Response:
    return _account_page(request, db, user)


@router.post("/account/mfa/setup")
def account_mfa_setup(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff")),
                      code: str = Form(""), password: str = Form("")) -> Response:
    if local_mfa.has_app(user):
        return RedirectResponse("/account/mfa", status_code=status.HTTP_303_SEE_OTHER)
    if user.password_hash:  # 3.7.0 (#493, AUTH-006): a stolen session cannot enrol its own authenticator
        check = security.check_own_password(request, db, user, password[:1024])  # counted like a sign-in (#340)
        if check == "throttled":
            return _account_page(request, db, user, errors=[
                FieldError("Too many wrong passwords. Wait a few minutes and try again.", "setup-password")])
        if check != "ok":
            return _account_page(request, db, user, errors=[FieldError("Your password is not right.", "setup-password")])
    try:
        codes = local_mfa.confirm_enrolment(db, request, user, code[:64])
    except local_mfa.MfaError as exc:
        db.rollback()
        return _account_page(request, db, user, errors=[FieldError(str(exc), "setup-code")])
    db.commit()
    security.start_session(request, user)  # re-stamp this session; every other one ends with the new counter
    security.mark_mfa(request)
    local_mfa.notify(db, request.app.state.settings.encryption_key, user, local_mfa.EVENT_SET_UP,
                     branding.for_request(request))
    db.commit()
    return _account_page(request, db, user, codes=codes)


@router.post("/account/mfa/codes")
def account_mfa_codes(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff")),
                      code: str = Form("")) -> Response:
    if not local_mfa.has_app(user):
        return RedirectResponse("/account/mfa", status_code=status.HTTP_303_SEE_OTHER)
    try:
        codes = local_mfa.make_new_codes(db, request.app, user, code[:64])
    except local_mfa.MfaError as exc:
        db.rollback()
        db.refresh(user)
        return _account_page(request, db, user, errors=[FieldError(str(exc), "codes-code")])
    local_mfa.notify(db, request.app.state.settings.encryption_key, user, local_mfa.EVENT_CODES,
                     branding.for_request(request))
    db.commit()
    return _account_page(request, db, user, codes=codes)


@router.post("/account/mfa/remove")
def account_mfa_remove(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff")),
                       password: str = Form(""), code: str = Form("")) -> Response:
    if not local_mfa.has_app(user):
        return RedirectResponse("/account/mfa", status_code=status.HTTP_303_SEE_OTHER)
    if local_mfa.required_for(local_mfa.sso.current_policy(request.app), user):
        return _account_page(request, db, user, errors=[
            "Your account must use an authenticator app, so it cannot be removed. To move to a new phone, make "
            "new recovery codes or ask an administrator."])
    check = security.check_own_password(request, db, user, password[:1024])  # #340: counted like a sign-in
    if check == "throttled":
        return _account_page(request, db, user, errors=[
            FieldError("Too many wrong passwords. Wait a few minutes and try again.", "remove-password")])
    if check != "ok":
        return _account_page(request, db, user, errors=[FieldError("Your password is not right.", "remove-password")])
    result = local_mfa.check(db, request.app, user, code[:64])
    if not result.ok:
        db.refresh(user)
        return _account_page(request, db, user, errors=[FieldError(result.message, "remove-code")])
    db.refresh(user)
    local_mfa.remove(db, user, user.email, "removed by the person")
    db.commit()
    security.start_session(request, user)  # re-stamp; other sessions end
    local_mfa.notify(db, request.app.state.settings.encryption_key, user, local_mfa.removed_event(None),
                     branding.for_request(request))
    db.commit()
    request.session["flash"] = "Your authenticator app is removed."
    return RedirectResponse("/account/mfa", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/account/mfa/codes.txt")
def account_mfa_codes_download(request: Request, user: User = Depends(user_dep("staff")),
                               form: dict[str, list[str]] = Depends(form_values)) -> Response:
    """The recovery codes just shown, as a text file. They are posted back from the page (the register keeps
    only their hashes), checked for shape, and never cached."""
    codes = [c.strip().upper() for c in form.get("codes", [])][:local_mfa.RECOVERY_CODES]
    if not codes or any(not _CODE_TEXT_RE.fullmatch(c) for c in codes):
        raise HTTPException(400, "Those are not recovery codes.")
    product = _issuer(request)
    body = (f"Recovery codes for {user.email} ({product})\n"
            "Each code works once, if you cannot use your authenticator app. Keep them somewhere safe.\n\n"
            + "\n".join(codes) + "\n")
    response = PlainTextResponse(body)
    response.headers["Content-Disposition"] = 'attachment; filename="recovery-codes.txt"'
    return _no_store(response)


# ------------------------------------------------------------------ Admin, Users
@router.post("/admin/users/{user_id}/mfa/remove")
def admin_mfa_remove(request: Request, user_id: str, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("admin"))) -> Response:
    target = _get_user_or_404(db, parse_id(user_id), user)
    _guard_owner(user, target)  # #357: only an Owner removes an Owner's authenticator app
    if target.id == user.id:
        request.session["flash"] = "You cannot remove your own authenticator app here. Use Account, Authenticator app."
        return RedirectResponse(f"/admin/users/{target.id}/edit", status_code=status.HTTP_303_SEE_OTHER)
    if not local_mfa.remove(db, target, user.email, f"removed by {user.email}"):
        request.session["flash"] = f"{target.email} has no authenticator app."
        return RedirectResponse(f"/admin/users/{target.id}/edit", status_code=status.HTTP_303_SEE_OTHER)
    db.commit()
    local_mfa.notify(db, request.app.state.settings.encryption_key, target, local_mfa.removed_event(user.email),
                     branding.for_request(request))
    db.commit()
    request.session["flash"] = f"The authenticator app of {target.email} is removed."
    return RedirectResponse(f"/admin/users/{target.id}/edit", status_code=status.HTTP_303_SEE_OTHER)
