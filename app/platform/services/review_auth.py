"""Fresh confirmation for a single review action. The normal session remains mandatory."""

import hashlib
import json
import secrets

from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from itsdangerous import BadData, URLSafeTimedSerializer

from app import security
from app.platform.services import local_mfa, sso

PATH = "/admin/access-reviews"
COOKIE = "assizio_review_confirmation"
NONCE = "review_nonce"


def _signer(request):
    return URLSafeTimedSerializer(request.app.state.settings.secret_key, salt="review-confirmation-v1")


def _binding(request, actor, target):
    session = request.session
    data = [actor.id, session.get(security.SID_KEY), session.get(NONCE), target]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def begin(request, db, actor, target, back):
    from app.platform.routes.sso import _set_flow_cookie

    if request.session.get("via") != "entra" or not request.session.get(security.SID_KEY):
        raise HTTPException(403, "Sign in with your linked work account first.")
    settings = request.app.state.settings
    request.session[NONCE] = secrets.token_urlsafe(18)
    try:
        started = sso.begin(db, settings.encryption_key, sso.INTENT_REVIEW, back, actor,
                            security.credential_stamp(actor, settings.secret_key),
                            confirmation=_binding(request, actor, target))
    except sso.SsoError:
        raise HTTPException(403, "Work account confirmation is unavailable.") from None
    response = RedirectResponse(started.auth_uri, status_code=303)
    _set_flow_cookie(response, started.cookie)
    return response


def confirm(response, request, binding):
    # The cross-site callback does not have the original SameSite=Lax session.
    response.set_cookie(COOKIE, _signer(request).dumps(binding), max_age=300, path=PATH,
                        secure=True, httponly=True, samesite="lax")


def context(request, actor, target):
    work = request.session.get("via") == "entra"
    checked = False
    if work and request.session.get(NONCE) and request.session.get(security.SID_KEY):
        try:
            checked = _signer(request).loads(request.cookies.get(COOKIE, ""), max_age=300) == _binding(
                request, actor, target)
        except BadData:
            pass
    return dict(work=work, checked=checked, code_required=not work and local_mfa.needs_code(request.app, actor))


def require(request, db, actor, target, form):
    if not security.session_allowed(request, actor):
        raise HTTPException(403, "Sign in again before continuing.")
    state = context(request, actor, target)
    if state["work"]:
        request.session.pop(NONCE, None)
        if not state["checked"]:
            raise HTTPException(403, "Confirm this action with your work account.")
    else:
        result = security.check_own_password(request, db, actor, form.get("password", ""))
        if result != "ok":
            raise HTTPException(429 if result == "throttled" else 403, "Password confirmation failed.")
        if state["code_required"] and not local_mfa.check(db, request.app, actor, form.get("code", "")).ok:
            raise HTTPException(403, "Authenticator confirmation failed.")
    db.expire_all()
