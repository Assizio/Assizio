"""Microsoft Entra ID sign-in routes (2.2.0). The rules live in app/platform/services/sso.py.

- GET  /auth/entra/start     public: start a Microsoft sign-in.
- POST /auth/entra/callback  public, no CSRF token: Entra posts the result here from another site.
  State, nonce and PKCE (MSAL) plus the encrypted flow cookie protect it instead, and failures
  count towards the per-address sign-in throttle. It never writes the session on failure: the
  cross-site POST arrives without the session cookie, so a write would replace it.
- POST /auth/entra/link      signed in, CSRF: connect a Microsoft account to the own account.
- POST /account/entra/unlink signed in, CSRF: disconnect it again.
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import security
from app.models import User
from app.product import SSO_FLOW_COOKIE
from app.platform.services import audit, sso
from app.deps import form_fields, get_db, user_dep
from app.platform.services.client_address import throttle_address

log = logging.getLogger("assizio.sso")

router = APIRouter()


def _set_flow_cookie(response: Response, value: str) -> None:
    # SameSite=None so the cookie comes back with Entra's cross-site POST; that requires Secure.
    # Browsers also accept Secure cookies from http://localhost, which test machines use.
    response.set_cookie(SSO_FLOW_COOKIE, value, max_age=sso.FLOW_TTL_SECONDS, path=sso.FLOW_COOKIE_PATH,
                        secure=True, httponly=True, samesite="none")


def _clear_flow_cookie(response: Response) -> None:
    response.delete_cookie(SSO_FLOW_COOKIE, path=sso.FLOW_COOKIE_PATH, secure=True, httponly=True, samesite="none")


def _to_page_with_error(message: str, intent: str = sso.INTENT_SIGN_IN) -> Response:
    """Redirect with the error as a code in the URL; never touches the session (see sso.ERROR_CODES)."""
    page = "/account" if intent == sso.INTENT_LINK else "/login"
    response = RedirectResponse(f"{page}?sso_error={sso.error_code(message)}", status_code=status.HTTP_303_SEE_OTHER)
    _clear_flow_cookie(response)
    return response


@router.get("/auth/entra/start")
def start(request: Request, db: Session = Depends(get_db), next: str = "/") -> Response:
    """Send the browser to Microsoft to sign in."""
    if not sso.current_policy(request.app).sso_enabled:
        return _to_page_with_error(sso.MSG_DISABLED)
    try:
        started = sso.begin(db, request.app.state.settings.encryption_key, sso.INTENT_SIGN_IN, next_url=next)
    except sso.SsoError as exc:
        log.warning("Microsoft sign-in could not start: %s", exc.detail)
        return _to_page_with_error(exc.message)
    response = RedirectResponse(started.auth_uri, status_code=status.HTTP_303_SEE_OTHER)
    _set_flow_cookie(response, started.cookie)
    return response


@router.post("/auth/entra/callback")
def callback(request: Request, db: Session = Depends(get_db), form: dict[str, str] = Depends(form_fields)) -> Response:
    """Finish a Microsoft sign-in or account link, then start the session."""
    throttle = security.throttle(request, "login_throttle")
    client_ip = throttle_address(request)
    now = time.monotonic()
    # Counted before the check, in one step with the test (after 3.19.1); only a refused sign-in keeps the count.
    if not throttle.acquire(client_ip, now):
        return _to_page_with_error(sso.MSG_THROTTLED)
    settings = request.app.state.settings
    refused = False
    try:
        done = sso.complete(
            db, settings.encryption_key, request.cookies.get(SSO_FLOW_COOKIE), form,
            stamp_of=lambda user: security.credential_stamp(user, settings.secret_key),
        )
    except sso.SsoError as exc:
        refused = True
        db.rollback()
        log.warning("Microsoft sign-in refused: %s (%s)", exc.message, exc.detail)
        audit.record(db, "microsoft-sign-in", "login_failed", "user", exc.user_id,
                     f"Microsoft sign-in refused: {exc.message}"[:500])
        db.commit()
        return _to_page_with_error(exc.message, exc.intent)
    finally:
        if not refused:
            throttle.release(client_ip, now)

    if done.intent == sso.INTENT_REVIEW:
        from app.platform.services import review_auth

        response = RedirectResponse(done.next_url, status_code=303)
        _clear_flow_cookie(response)
        review_auth.confirm(response, request, done.confirmation, done.next_url)
        return response

    user = done.user
    audit.record(db, user.email, "login", "user", user.id, "Signed in with Microsoft")
    db.commit()
    security.start_session(request, user, via="entra")
    if done.intent == sso.INTENT_LINK:
        request.session["flash"] = "Your Microsoft account is connected. You can now sign in with it."
    elif done.created:
        request.session["flash"] = "Welcome. Your account was created with access to your own items only; an administrator can give you more."
    response = RedirectResponse(done.next_url, status_code=status.HTTP_303_SEE_OTHER)
    _clear_flow_cookie(response)
    return response


@router.post("/auth/entra/link", dependencies=[Depends(security.require_csrf)])
def link(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer")),
         form: dict[str, str] = Depends(form_fields)) -> Response:
    """Start connecting a Microsoft account to the signed-in account.

    3.7.0 (#493, AUTH-006): an account with a password must give it first, so a stolen session cannot link the
    thief's Microsoft account. A wrong password counts like one at sign-in. An account with no password (it signs
    in with Microsoft only) has none to give and is not asked."""
    if not sso.current_policy(request.app).sso_enabled:
        request.session["flash"] = sso.MSG_DISABLED
        return RedirectResponse("/account", status_code=status.HTTP_303_SEE_OTHER)
    if user.password_hash:
        check = security.check_own_password(request, db, user, str(form.get("password", ""))[:1024])
        if check != "ok":
            request.session["flash"] = ("Too many wrong passwords. Wait a few minutes and try again."
                                        if check == "throttled" else "Your password is not right.")
            return RedirectResponse("/account", status_code=status.HTTP_303_SEE_OTHER)
    try:
        started = sso.begin(db, request.app.state.settings.encryption_key, sso.INTENT_LINK,
                            next_url="/account", user=user, stamp=str(request.session.get("cred") or ""))
    except sso.SsoError as exc:
        log.warning("Microsoft account link could not start: %s", exc.detail)
        request.session["flash"] = exc.message
        return RedirectResponse("/account", status_code=status.HTTP_303_SEE_OTHER)
    response = RedirectResponse(started.auth_uri, status_code=status.HTTP_303_SEE_OTHER)
    _set_flow_cookie(response, started.cookie)
    return response


@router.post("/account/entra/unlink", dependencies=[Depends(security.require_csrf)])
def unlink(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))) -> Response:
    """Disconnect the signed-in account's Microsoft account."""
    problem = sso.unlink_problem(db, user, sso.current_policy(request.app))
    if problem:
        request.session["flash"] = problem
        return RedirectResponse("/account", status_code=status.HTTP_303_SEE_OTHER)
    sso.unlink(db, user, user.email)
    db.commit()
    from app.platform.services import local_mfa

    had_code = bool(request.session.get(security.MFA_MARK))
    security.start_session(request, user, via="password")  # the stamp changed; this session carries on
    message = "Your Microsoft account is disconnected. Sign in with your password from now on."
    if had_code:
        security.mark_mfa(request)  # #381: a session that passed the code step keeps that mark
    elif local_mfa.needs_code(request.app, user):
        # A Microsoft session never passed a code step, so it cannot continue as a password session (#381).
        # End it here and say why on the sign-in page, instead of losing the message to a silent sign-out.
        security.end_session(db, request)
        request.session.clear()
        request.session["flash"] = message + " Your account uses an authenticator app, so sign in again with your password and code."
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    request.session["flash"] = message
    return RedirectResponse("/account", status_code=status.HTTP_303_SEE_OTHER)
