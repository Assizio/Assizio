"""Self-service password reset pages (2.19.0, FINAL because they handle sign-in secrets).

Public: GET and POST /password/forgot (the request form) and GET and POST /password/reset/{token} (the emailed
link). Every request answers the same whether or not an account exists, and every refused link gets
services/password_reset.INVALID. The link never signs anyone in; the token is masked in the access log
(main.MaskInvitationLinks). Admins: POST /admin/sign-in/password-reset switches the feature on or off.

Context the templates get:
- ``password_forgot.html``: ``sent`` (True after a request: show the answer), ``answer`` (the fixed text),
  ``email`` (what was typed, on a throttled answer only), ``error`` (the throttle text or None).
- ``password_reset.html``: ``account`` (the User the link is for, or None for an invalid link: then show
  ``invalid_message`` only, with status 404), ``needs_code`` (ask for an authenticator or recovery code),
  ``errors`` (list), ``min_password_length``, ``token`` (for the form's action).
"""
from __future__ import annotations

import time

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import security
from app.models import User
from app.platform.services import password_reset as pr
from app.platform.services import local_mfa, sso
from app.platform.services.form_errors import PASSWORD_OPENINGS, keyed
from app.templating import render
from app.deps import form_fields, get_db, user_dep
from app.platform.services.client_address import throttle_address

router = APIRouter(dependencies=[Depends(security.require_csrf)])
PRIVATE_HEADERS = {"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
THROTTLE_ERROR = "Too many requests from your network. Wait a few minutes and try again."


def _private(response: Response) -> Response:
    response.headers.update(PRIVATE_HEADERS)
    return response


def _client(request: Request) -> str:
    return throttle_address(request)


def _acquire(request: Request) -> bool:
    """Count this request before it is judged, unless the network has none left (one step, after 3.19.1)."""
    return security.throttle(request, "reset_throttle").acquire(_client(request), time.monotonic())


def _release(request: Request) -> None:
    security.throttle(request, "reset_throttle").release(_client(request), time.monotonic())


@router.get("/password/forgot")
def forgot_page(request: Request, db: Session = Depends(get_db)) -> Response:
    if not pr.setting_on(db):
        raise HTTPException(404, "Not found")
    return _private(render(request, "password_forgot.html", sent=False, answer=pr.REQUEST_ANSWER, email="",
                           error=None))


@router.post("/password/forgot")
def forgot_submit(request: Request, background: BackgroundTasks, db: Session = Depends(get_db),
                  form: dict[str, str] = Depends(form_fields)) -> Response:
    if not pr.setting_on(db):
        raise HTTPException(404, "Not found")
    if not _acquire(request):  # every request counts, so one network cannot flood mailboxes
        return _private(render(request, "password_forgot.html", status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                               sent=False, answer=pr.REQUEST_ANSWER, email="", error=THROTTLE_ERROR))
    made = pr.request(db, request.app, form.get("email") or "")
    if made is not None:
        background.add_task(pr.send_later, request.app, made[0], made[1])
    return _private(render(request, "password_forgot.html", sent=True, answer=pr.REQUEST_ANSWER, email="",
                           error=None))


def _reset_page(request: Request, token: str, account: User | None, errors: list[str] | None = None,
                status_code: int | None = None) -> Response:
    return _private(render(request, "password_reset.html",
                           status_code=status_code or (200 if account is not None else 404),
                           account=account, needs_code=bool(account and pr.needs_code(account)),
                           errors=errors or [], invalid_message=pr.INVALID, token=token,
                           min_password_length=request.app.state.settings.min_password_length))


@router.get("/password/reset/{token}")
def reset_page(request: Request, token: str, db: Session = Depends(get_db)) -> Response:
    if not _acquire(request):
        return _reset_page(request, token, None, status_code=status.HTTP_429_TOO_MANY_REQUESTS)
    guessed = False
    try:
        found = pr.find(db, request.app, token)
        guessed = found is None  # guessing links costs the network its budget
    finally:
        if not guessed:
            _release(request)
    if found is None:
        return _reset_page(request, token, None)
    return _reset_page(request, token, found[1])


@router.post("/password/reset/{token}")
def reset_submit(request: Request, token: str, background: BackgroundTasks, db: Session = Depends(get_db),
                 form: dict[str, str] = Depends(form_fields)) -> Response:
    if not _acquire(request):
        return _reset_page(request, token, None, status_code=status.HTTP_429_TOO_MANY_REQUESTS)
    refused = False
    try:
        user = pr.complete(db, request.app, token, form.get("password") or "", form.get("confirm_password") or "",
                           form.get("code") or "")
    except pr.ResetError as exc:
        refused = True
        found = pr.find(db, request.app, token)
        errors = [keyed(str(exc), PASSWORD_OPENINGS + ((local_mfa.INVALID, "code"), (local_mfa.LOCKED, "code")))]
        return _reset_page(request, token, found[1] if found else None, errors if found else [])
    finally:
        if not refused:
            _release(request)
    background.add_task(pr.notify_changed, request.app, user.id)
    request.session.clear()  # the link never signs in, and no earlier session survives in this browser
    request.session["flash"] = "Your password is changed. Sign in with it now."
    return _private(RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER))


@router.post("/admin/sign-in/password-reset")
def save_password_reset(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                        form: dict[str, str] = Depends(form_fields)) -> Response:
    on = (form.get("password_reset") or "").strip().lower() in {"1", "on", "true", "yes"}
    errors = pr.save_enabled(db, request.app, on, user.email)
    if errors:
        db.rollback()
        request.session["flash"] = errors[0]
        return RedirectResponse("/admin/sign-in", status_code=status.HTTP_303_SEE_OTHER)
    db.commit()
    sso.refresh_policy(request.app, db)
    request.session["flash"] = "Password reset by email is " + ("on." if on else "off.")
    return RedirectResponse("/admin/sign-in", status_code=status.HTTP_303_SEE_OTHER)
