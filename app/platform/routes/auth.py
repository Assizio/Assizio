"""Sign in and out, the account page and own-password changes."""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import security
from app.models import User, utcnow
from app.platform.services import audit, local_mfa, security_events, sso
from app.platform.services.form_errors import FieldError
from app.templating import render
from app.deps import get_db, user_dep
from app.platform.services.client_address import throttle_address

# One message for every failure so the form never reveals which accounts exist.
LOGIN_ERROR = "Incorrect email or password."

# Shown when the per-IP sign-in throttle is engaged; reveals nothing about the account.
THROTTLE_ERROR = "Too many sign-in attempts from your network. Wait a few minutes and try again."

# Shown when the current-password check is refused because of the lockout or the throttle (#340).
OWN_PASSWORD_THROTTLED = "Too many wrong passwords. Wait a few minutes and try again."

# Every state-changing route in this module needs the session CSRF token.
router = APIRouter(dependencies=[Depends(security.require_csrf)])


def safe_next(next_url: str | None) -> str:
    """Only a same-site absolute path: a single leading slash, never // or /\\, capped in length."""
    return sso.safe_next(next_url)


@router.get("/login")
def login_page(request: Request, next: str | None = None) -> Response:
    """The sign-in form; only a session that still checks out goes straight to the dashboard."""
    try:
        security.current_user(request)  # clears a stale session as a side effect
    except HTTPException:
        # A failed Microsoft sign-in (app/platform/routes/sso.py) arrives with a fixed error code in the URL.
        error = sso.error_message(request.query_params.get("sso_error"))
        return render(request, "login.html", next=safe_next(next) if next else "", error=error)
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/login")
def login(
    request: Request,
    db: Session = Depends(get_db),
    email: str = Form(""),
    password: str = Form(""),
    next: str = Form(""),
) -> Response:
    """Verify the credentials; on success start a fresh session and redirect."""
    throttle = security.throttle(request, "login_throttle")
    client_ip = throttle_address(request)
    now = time.monotonic()
    # 3.6.1 (#485): the attempt is counted before the password hash runs, so a flood is stopped before it reaches
    # scrypt; a right password gives the count back below. Testing and counting are one step (after 3.19.1).
    if not throttle.acquire(client_ip, now):
        # Skip authenticate entirely and write no audit event for a throttled attempt: a log line only, so a
        # stranger cannot fill the audit table (#492).
        security_events.record(None, "signin_throttled", family=security_events.SIGN_IN, reason="too many failures")
        return render(
            request,
            "login.html",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error=THROTTLE_ERROR,
            email=email.strip(),
            next=safe_next(next),
        )
    try:
        user = security.authenticate(
            db, email, password,
            code_follows=lambda person: local_mfa.needs_code(request.app, person))  # 3.7.0 (#493): the code clears
    except security.HashBusy:
        return render(request, "login.html", status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                      error=security.HashBusy().detail, email=email.strip(), next=safe_next(next))
    if user is not None and not sso.password_allowed(sso.current_policy(request.app), user):
        # Password sign-in is off and this is not a break-glass admin: the same answer as a wrong
        # password, so the form does not reveal which accounts may still use one.
        audit.record(db, user.email, "login_failed", "user", user.id, "Password sign-in refused: switched off for this account")
        db.commit()
        user = None
        return render(request, "login.html", error=LOGIN_ERROR, email=email.strip(), next=safe_next(next))
    if user is None:
        audit.record(db, security_events.typed_actor(email, db), "login_failed", "user", None, "Failed sign-in attempt")
        db.commit()
        return render(request, "login.html", error=LOGIN_ERROR, email=email.strip(), next=safe_next(next))
    throttle.release(client_ip, now)  # the password was right: not a failed guess
    if local_mfa.needs_code(request.app, user):
        # 2.18.0: the password was right, but the account has an authenticator app or must set one up. The
        # session holds only the pending account (never uid) until the code step passes (app/platform/routes/mfa.py).
        security.start_pending(request, user, safe_next(next))
        target = "/login/code" if local_mfa.has_app(user) else "/login/enrol"
        return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    audit.record(db, user.email, "login", "user", user.id, "Signed in")
    user.last_sign_in_at = utcnow()  # #381: only once the sign-in is complete
    db.commit()
    security.start_session(request, user, via="password")
    return RedirectResponse(safe_next(next), status_code=status.HTTP_303_SEE_OTHER)


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)) -> Response:
    """Audit the sign-out while the session still holds a valid user, then clear it."""
    try:
        user = security.current_user(request)  # active user with a matching credential stamp
    except HTTPException:
        user = None
    if user is not None:
        audit.record(db, user.email, "logout", "user", user.id, "Signed out")
        db.commit()  # commit before clearing: the audit row survives whatever follows
    security.end_session(db, request)  # #341: a copy of this session's cookie stops working too
    request.session.clear()
    request.session["flash"] = "Signed out."
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/account")
def account_page(
    request: Request,
    user: User = Depends(user_dep("staff")),  # 2.20.0: staff manage their own account
) -> Response:
    """Profile details and the change-password form."""
    sso_error = sso.error_message(request.query_params.get("sso_error"))  # a failed account link (2.2.0)
    return render(
        request,
        "account.html",
        nav="account",
        min_password_length=request.app.state.settings.min_password_length,
        sso_error=sso_error,
    )


@router.post("/account/password")
def change_password(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("staff")),  # 2.20.0: staff manage their own account
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
) -> Response:
    """Change the signed-in user's own password after verifying the current one."""
    settings = request.app.state.settings
    errors: list[str] = []
    # #340: a wrong current password counts towards the account lockout and the per-network throttle.
    check = security.check_own_password(request, db, user, current_password)
    if check == "throttled":
        errors.append(FieldError(OWN_PASSWORD_THROTTLED, "current_password"))
    elif check != "ok":
        errors.append(FieldError("Your current password is incorrect.", "current_password"))
    if new_password != confirm_password:
        errors.append(FieldError("The new passwords do not match.", "confirm_password"))
    errors.extend(FieldError(p, "new_password")
                  for p in security.password_problems(new_password, settings.min_password_length))
    if errors:
        return render(
            request,
            "account.html",
            nav="account",
            errors=errors,
            min_password_length=settings.min_password_length,
        )
    user.password_hash = security.hash_password(new_password)
    from app.platform.services import password_reset

    password_reset.cancel_open(db, user)  # 2.19.0: any other password change cancels open reset links
    user.failed_logins = 0
    user.locked_until = None
    audit.record(db, user.email, "password_change", "user", user.id, "Changed own password")
    db.commit()
    security.start_session(request, user)  # keep this session; every other session for the account ends
    request.session["flash"] = "Your password has been changed."
    return RedirectResponse("/account", status_code=status.HTTP_303_SEE_OTHER)
