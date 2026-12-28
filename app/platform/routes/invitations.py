"""Invitation emails (2.16.0, FINAL because it handles sign-in secrets).

Public: GET and POST /invite/{token}, where an invited person sets their password. Every refusal gets the
same answer (services/invitations.INVALID) and the token is never logged. Admins: POST
/admin/users/{id}/invite sends a new invitation to an active account with no password.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import security
from app.ids import parse_id
from app.models import User
from app.security import require_csrf
from app.platform.services import branding as branding_service
from app.platform.services import invitations, site, sso
from app.platform.services.client_address import throttle_address
from app.platform.services.form_errors import PASSWORD_OPENINGS, keyed
from app.templating import render
from app.platform.routes.admin import _get_user_or_404, _guard_owner
from app.deps import form_fields, get_db, user_dep

router = APIRouter()
PRIVATE_HEADERS = {"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
THROTTLE_ERROR = "Too many requests from your network. Wait a few minutes and try again."


def _acquire(request: Request) -> bool:
    """#1009: count this request before the link is judged, unless the network has none left (one step, as the password
    reset pages do)."""
    return security.throttle(request, "invite_throttle").acquire(throttle_address(request), time.monotonic())


def _release(request: Request) -> None:
    security.throttle(request, "invite_throttle").release(throttle_address(request), time.monotonic())


def _page(request: Request, token: str, user: User | None, errors: list[str] | None = None, *,
          throttled: bool = False) -> Response:
    status_code = 429 if throttled else 200 if user is not None else 404
    response = render(request, "invite.html", status_code=status_code, invited=user, token=token, errors=errors or [],
                      invalid_message=THROTTLE_ERROR if throttled else invitations.INVALID,
                      min_password_length=request.app.state.settings.min_password_length)
    response.headers.update(PRIVATE_HEADERS)
    return response


@router.get("/invite/{token}")
def invitation_page(request: Request, token: str, db: Session = Depends(get_db)) -> Response:
    if not _acquire(request):
        return _page(request, token, None, throttled=True)
    guessed = False
    try:
        found = invitations.find(db, token, policy=sso.current_policy(request.app))
        guessed = found is None  # guessing links costs the network its allowance
    finally:
        if not guessed:
            _release(request)
    return _page(request, token, found[1] if found else None)


@router.post("/invite/{token}")
def accept_invitation(request: Request, token: str, db: Session = Depends(get_db),
                      _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    if not _acquire(request):
        return _page(request, token, None, throttled=True)
    refused = False
    try:
        invitations.accept(db, token, form.get("password") or "", form.get("confirm_password") or "",
                           request.app.state.settings.min_password_length,
                           policy=sso.current_policy(request.app))
    except invitations.InvitationError as exc:
        refused = True
        db.rollback()
        found = invitations.find(db, token, policy=sso.current_policy(request.app))
        return _page(request, token, found[1] if found else None,
                     [keyed(str(exc), PASSWORD_OPENINGS)] if found else [])
    finally:
        if not refused:
            _release(request)
    db.commit()
    request.session.clear()  # #1009: the link never signs in, and no earlier session survives in this browser
    request.session["flash"] = "Your password is set. Sign in with it now."
    response = RedirectResponse("/login", status_code=303)
    response.headers.update(PRIVATE_HEADERS)
    return response


@router.post("/admin/users/{user_id}/invite")
def send_invitation(request: Request, user_id: str, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin")), _csrf: object = Depends(require_csrf)) -> Response:
    target = _get_user_or_404(db, parse_id(user_id), user)  # #378: no register access, no password to set
    _guard_owner(user, target)  # #330: only an Owner invites (and so re-sets the password of) an Owner
    result = invitations.send(db, request.app, target, site.register_address(db), user,
                              branding_service.load(db, request.app.state.settings))
    db.commit()  # the invitation, or the cancelled one and the send log after a failed send
    request.session["flash"] = result.message
    return RedirectResponse(f"/admin/users/{target.id}/edit", status_code=303)
