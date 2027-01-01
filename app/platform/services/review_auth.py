"""One-shot access reviews and scoped campaign confirmation. Both require a normal session."""

import hashlib
import hmac
import json
import secrets

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app import security
from app.ids import parse_id
from app.models import User
from app.platform.services import local_mfa, sso

PATH = sso.REVIEW_PATH
COOKIE = "assizio_review_confirmation"
NONCE = "review_nonce"
CAMPAIGN_WINDOW = "campaign_confirmation"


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


def confirm(response, request, binding, back=PATH):
    # The cross-site callback does not have the original SameSite=Lax session.
    response.set_cookie(COOKIE, _signer(request).dumps(binding), max_age=300, path=sso.review_cookie_path(back),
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


def _campaign_target(request: Request, actor: User, campaign_id: int, export: str) -> list:
    """Bind the purpose independently of the item. Routes must check every item's current assignment."""
    session = request.session
    method = session.get("via")
    stamp = security.credential_stamp(actor, request.app.state.settings.secret_key)
    if (not actor.is_active or not actor.company_id or actor.id <= 0 or session.get("uid") != actor.id
            or not session.get(security.SID_KEY) or method not in security.SIGN_IN_METHODS
            or not hmac.compare_digest(session.get("cred") or "", stamp)
            or not security.session_allowed(request, actor)):
        raise HTTPException(403, "Sign in again before continuing.")
    if not parse_id(campaign_id):
        raise HTTPException(404, "Campaign not found.")
    needs_code = (sso.current_policy(request.app).require_mfa if method == "entra"
                  else local_mfa.needs_code(request.app, actor))
    return ["campaign", actor.company_id, campaign_id, export, method, stamp, needs_code]


def _window_signer(request: Request) -> URLSafeTimedSerializer:
    # A pending work challenge must never be usable as its own callback cookie.
    return URLSafeTimedSerializer(request.app.state.settings.secret_key, salt="review-campaign-window-v1",
                                  signer_kwargs={"key_derivation": "hmac", "digest_method": hashlib.sha256})


def begin_campaign(request: Request, db: Session, actor: User, campaign_id: int, back: str, *,
                   export: str = "") -> RedirectResponse:
    """Start Entra re-authentication after the caller has checked access to the requested item."""
    target = _campaign_target(request, actor, campaign_id, export)
    try:
        valid = sso.review_cookie_path(back) == f"{sso.CAMPAIGN_PATH}/{campaign_id}"
    except sso.SsoError:
        valid = False
    if not valid:
        raise HTTPException(400, "Reopen this campaign before confirming.")
    response = begin(request, db, actor, target, back)
    # Start the clock here. A delayed callback must not buy a second five minutes.
    request.session[CAMPAIGN_WINDOW] = _window_signer(request).dumps(_binding(request, actor, target))
    return response


def campaign_context(request: Request, actor: User, campaign_id: int, *, export: str = "") -> dict:
    """A local confirmation lives in the signed session. Work accounts also need the callback cookie."""
    target = _campaign_target(request, actor, campaign_id, export)
    state = context(request, actor, target)
    try:
        binding = _window_signer(request).loads(request.session.get(CAMPAIGN_WINDOW, ""), max_age=300)
        fresh = hmac.compare_digest(binding, _binding(request, actor, target))
    except BadData:
        fresh = False
    state["checked"] = fresh and (state["checked"] if state["work"] else not export)
    return state


def recheck_campaign(request: Request, db: Session, actor: User, campaign_id: int) -> None:
    """Check the existing decision window under the item lock without repeating or committing authentication."""
    current = db.get(User, actor.id, populate_existing=True)
    if current is None or security.session_expired(db, request):
        raise HTTPException(403, "Sign in again before continuing.")
    if not campaign_context(request, current, campaign_id)["checked"]:
        raise HTTPException(403, "Confirmation expired. Reopen this review and confirm again.")


def require_campaign(request: Request, db: Session, actor: User, campaign_id: int, form: dict[str, str], *,
                     export: str = "") -> None:
    """Check before locking rows or writing. Password, MFA and one-shot export checks can commit.

    Decisions share one fixed, five-minute window. An export always requires fresh confirmation
    for its format. Retire the work-account grant on the server as well as in the browser.
    """
    state = campaign_context(request, actor, campaign_id, export=export)
    if security.session_expired(db, request):
        raise HTTPException(403, "Sign in again before continuing.")
    if state["work"] and not state["checked"]:
        raise HTTPException(403, "Confirm this campaign with your work account.")
    if state["checked"] and not export:
        db.expire_all()
        return
    target = _campaign_target(request, actor, campaign_id, export)
    binding = _binding(request, actor, target)  # require() removes the work nonce from the session
    require(request, db, actor, target, form)
    if target != _campaign_target(request, actor, campaign_id, export) or security.session_expired(db, request):
        raise HTTPException(403, "Sign in again before continuing.")
    if export and state["work"] and not security.consume_review_export(db, binding):
        raise HTTPException(403, "This confirmation has already been used. Confirm the export again.")
    if not export:
        request.session[CAMPAIGN_WINDOW] = _window_signer(request).dumps(_binding(request, actor, target))
