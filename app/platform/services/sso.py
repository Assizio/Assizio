"""Microsoft Entra ID single sign-on (2.2.0): settings, the sign-in policy and the OIDC flow.

Rules (26 Nov 2026):
- Settings are entered on an admin page. The client secret is encrypted with ENCRYPTION_KEY and
  never shown again; it is stored apart from the other settings so its audit entry has no value.
- A first Microsoft sign-in by someone without an account creates one as a viewer (when
  ``auto_create`` is on, the default). Admins in the register set access levels; Entra roles and
  groups are not read.
- The register refuses a Microsoft sign-in that did not use multi-factor authentication: the ID
  token's ``amr`` claim must contain "mfa" (Entra emits it only after MFA). ``require_mfa`` is on by
  default; an admin can turn it off. ``amr`` is an optional claim the app registration must add.
- Password sign-in stays on unless an admin turns it off. Then only active admins marked
  break-glass may use a password, and existing password sessions of everyone else end.

The flow is the OAuth 2.0 authorization code flow with PKCE through MSAL Python, with the response
posted back (``form_post``). MSAL generates state, nonce and the PKCE verifier and checks the state
and the nonce. The token comes straight from the token endpoint over TLS, which OIDC Core 3.1.3.7
accepts in place of a signature check. MSAL 1.38 and later no longer check the rest of the ID token,
so this module checks the tenant, the issuer, the audience, the expiry (2.47.0), the object id and
MFA itself.

More than one tenant (2.47.0, docs/TENANTS-ROLES-SPEC.md design call 7): the tenants listed for the
organisation's companies may sign in too. With only the sign-in tenant nothing changes; with more,
the authority becomes "organizations" and check_claims refuses any tenant not listed, before any
account is found, created or linked.

Because Entra posts the response from another site, the session cookie (SameSite=Lax) is not sent
with it. The flow therefore travels in its own cookie (SSO_FLOW_COOKIE): Fernet-encrypted with
ENCRYPTION_KEY, valid for ten minutes, HttpOnly, Secure, SameSite=None and limited to /auth/entra.

People are matched on the Entra tenant and object id, never on email alone. A first sign-in may link
an existing account with the same email address, except an admin account: admins link from their
Account page while signed in, so an Entra admin who renames a user cannot take over a register admin.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from cryptography.fernet import InvalidToken, MultiFernet
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import constants
from app.ids import parse_id
from app.models import AppSetting, SignInAccount, User, utcnow
from app.platform.services import app_settings, audit
from app.platform.services import keyring

log = logging.getLogger("assizio.sso")

SETTINGS_KEY = "sso"
SECRET_KEY = "sso.client_secret"  # value: Fernet token of the client secret
AUTHORITY_HOST = "https://login.microsoftonline.com"
CALLBACK_PATH = "/auth/entra/callback"
FLOW_COOKIE_PATH = "/auth/entra"
FLOW_TTL_SECONDS = 600
HTTP_TIMEOUT_SECONDS = 15
MAX_SECRET_LENGTH = 512
MAX_NEXT_LENGTH = 2000

INTENT_SIGN_IN = "sign_in"
INTENT_LINK = "link"
INTENT_REVIEW = "review"
INTENTS = (INTENT_SIGN_IN, INTENT_LINK, INTENT_REVIEW)
REVIEW_PATH = "/admin/access-reviews"
CAMPAIGN_PATH = "/reports/certifications"
_CAMPAIGN_RETURN = re.compile(r"/reports/certifications/([1-9][0-9]{0,9})(?:/items/([1-9][0-9]{0,9}))?")

_GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Who must use an authenticator app for password sign-in (2.18.0, app/platform/services/local_mfa.py): off, admins, everyone.
LOCAL_MFA_MODES = ("off", "admins", "everyone")

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "tenant_id": "",
    "client_id": "",
    "redirect_base": "",
    "require_mfa": True,
    "auto_create": True,
    "password_sign_in": True,
    "local_mfa": "admins",
    "password_reset": False,  # self-service password reset by email (2.19.0, app/platform/services/password_reset.py)
}

# What the person sees. Details (Entra error descriptions) go to the log only.
MSG_RETRY = "Microsoft sign-in did not complete. Start again from the sign-in page."
MSG_EXPIRED = "Microsoft sign-in took too long or was started in another browser. Try again."
MSG_DISABLED = "Microsoft sign-in is not switched on."
MSG_WRONG_TENANT = "That Microsoft account belongs to another organisation."
MSG_NO_MFA = "Sign in again with multi-factor authentication. The register only accepts Microsoft sign-ins that used it."
MSG_NO_AMR = ("Microsoft did not say how you signed in, so the register cannot check multi-factor "
              "authentication. An administrator needs to add the amr claim to the app registration.")
MSG_DEACTIVATED = "Your account in the register is deactivated. Ask an administrator."
MSG_NO_ACCOUNT = "You do not have an account in the register yet. Ask an administrator to add you."
MSG_ADMIN_LINK = ("An administrator account with your email address already exists. Sign in with its "
                  "password and connect your Microsoft account from the Account page.")
MSG_OTHER_LINK = "Your email address belongs to an account that is connected to a different Microsoft account. Ask an administrator."
MSG_TAKEN = "That Microsoft account is already connected to another account in the register."
MSG_NO_USERNAME = "Microsoft did not send a usable email address or user name for your account."
MSG_THROTTLED = "Too many sign-in attempts from your network. Wait a few minutes and try again."
MSG_GUEST = ("Guest accounts from other organisations are not given an account in the register automatically. "
             "Ask an administrator to add you.")
MSG_MULTI_TENANT_LINK = ("More than one Microsoft tenant is listed on this register, so accounts are not linked "
                         "automatically by email address. Sign in with your password and connect Microsoft from "
                         "the Account page, or ask an administrator.")
MSG_TENANT_AFFINITY_LINK = ("Your email address belongs to an account associated with a different Microsoft tenant or "
                            "company. Sign in with your password and connect Microsoft from the Account page, "
                            "or ask an administrator.")

# The callback cannot write to the session: Entra's cross-site POST arrives without the session
# cookie, so a write would replace it and sign the person out. Failures travel as one of these
# codes in the redirect URL instead, and only a known code is turned back into text.
ERROR_CODES: dict[str, str] = {
    "retry": MSG_RETRY, "expired": MSG_EXPIRED, "disabled": MSG_DISABLED, "tenant": MSG_WRONG_TENANT,
    "mfa": MSG_NO_MFA, "amr": MSG_NO_AMR, "deactivated": MSG_DEACTIVATED, "no-account": MSG_NO_ACCOUNT,
    "admin-link": MSG_ADMIN_LINK, "other-link": MSG_OTHER_LINK, "taken": MSG_TAKEN,
    "no-username": MSG_NO_USERNAME, "throttled": MSG_THROTTLED, "guest": MSG_GUEST,
    "multi-tenant-link": MSG_MULTI_TENANT_LINK, "tenant-affinity-link": MSG_TENANT_AFFINITY_LINK,
}
_CODE_FOR = {message: code for code, message in ERROR_CODES.items()}


def error_code(message: str) -> str:
    """The URL code for one of this module's messages ("retry" for anything else)."""
    return _CODE_FOR.get(message, "retry")


def error_message(code: str | None) -> str | None:
    """The message for a code from the URL, or None for anything unknown (never echoes the input)."""
    return ERROR_CODES.get(code or "")


class SsoError(Exception):
    """A sign-in that must not go ahead; ``message`` is safe to show, ``detail`` is for the log."""

    def __init__(self, message: str, detail: str = "", intent: str = INTENT_SIGN_IN,
                 user_id: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        # For the log only, on one line: Microsoft's error text could otherwise start a forged log entry.
        self.detail = "".join(ch if ch.isprintable() else " " for ch in str(detail))
        self.intent = intent  # where to send the person: the sign-in page or their Account page
        self.user_id = user_id


# --------------------------------------------------------------------------- settings
@dataclass(frozen=True)
class SsoConfig:
    """The stored settings, with defaults filled in. ``has_secret`` says whether a secret is stored."""

    enabled: bool = False
    tenant_id: str = ""
    client_id: str = ""
    redirect_base: str = ""
    require_mfa: bool = True
    auto_create: bool = True
    password_sign_in: bool = True
    local_mfa: str = "admins"
    password_reset: bool = False
    has_secret: bool = False
    # 2.47.0 (docs/TENANTS-ROLES-SPEC.md design call 7): the tenants people may sign in from: the sign-in tenant and
    # every tenant listed for a company (app/platform/services/companies.py), lower case, the sign-in tenant first.
    allowed_tenants: tuple[str, ...] = ()

    @property
    def authority(self) -> str:
        """The tenant's own authority while it is the only tenant, so nothing changes for a single organisation;
        "organizations" once another tenant is listed (Microsoft Learn, "Convert single-tenant app to multitenant":
        for "accounts in any organizational directory"). Either way check_claims refuses any tenant not listed."""
        if len(self.tenants) > 1:
            return f"{AUTHORITY_HOST}/organizations"
        return f"{AUTHORITY_HOST}/{self.tenant_id}"

    @property
    def tenants(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(t for t in (self.tenant_id, *self.allowed_tenants) if t))

    @property
    def issuer(self) -> str:
        """The exact ``iss`` a v2.0 ID token from the sign-in tenant carries."""
        return issuer_for(self.tenant_id)

    @property
    def redirect_uri(self) -> str:
        """What the app registration must list as a Web redirect URI (empty until the address is set)."""
        return f"{self.redirect_base}{CALLBACK_PATH}" if self.redirect_base else ""

    @property
    def complete(self) -> bool:
        """Everything a sign-in needs is stored."""
        return bool(self.tenant_id and self.client_id and self.redirect_base and self.has_secret)


def issuer_for(tenant_id: str) -> str:
    """The exact ``iss`` of a v2.0 ID token from ``tenant_id`` (Microsoft Learn, "Access tokens": "the ``iss`` claim is
    of the form ``https://login.microsoftonline.com/{tid}/v2.0`` where ``{tid}`` is the exact ``tid`` claim")."""
    return f"{AUTHORITY_HOST}/{tenant_id}/v2.0"


def load(db: Session) -> SsoConfig:
    """The current settings (defaults for anything unset or malformed)."""
    raw = app_settings.get(db, SETTINGS_KEY, {}) or {}
    values = dict(DEFAULTS)
    if isinstance(raw, dict):
        for key, default in DEFAULTS.items():
            value = raw.get(key, default)
            values[key] = value if isinstance(value, type(default)) else default
    if values["local_mfa"] not in LOCAL_MFA_MODES:
        values["local_mfa"] = DEFAULTS["local_mfa"]
    row = db.get(AppSetting, SECRET_KEY)
    from app.platform.services.companies import listed_tenants  # here, not at import: companies reads the sign-in settings too

    return SsoConfig(**values, has_secret=bool(row is not None and row.value), allowed_tenants=listed_tenants(db))


def normalise_guid(value: str) -> str:
    """A GUID in lower case, or "" when the text is not one."""
    value = (value or "").strip().lower()
    return value if _GUID_RE.fullmatch(value) else ""


def normalise_redirect_base(value: str) -> tuple[str, str | None]:
    """(``scheme://host[:port]`` without a trailing slash, error). https, or http on localhost only."""
    value = (value or "").strip().rstrip("/")
    if not value:
        return "", None
    match = re.fullmatch(r"(https?)://([^/:?#@\s]+)(?::(\d{1,5}))?", value)
    if not match or not _HOST_RE.fullmatch(match.group(2)):
        return "", "The register's address must look like https://assets.example.org, with no path."
    scheme, host, port = match.group(1), match.group(2).lower(), match.group(3)
    if port is not None and not 1 <= int(port) <= 65535:
        return "", "The port in the register's address must be from 1 to 65535."
    if scheme == "http" and host not in {"localhost", "127.0.0.1"}:
        return "", "The register's address must use https (Entra accepts http only for localhost)."
    return f"{scheme}://{host}" + (f":{port}" if port else ""), None


def _checked(form: dict[str, str], name: str, default: bool) -> bool:
    """A checkbox value; a missing box is unticked only when the form says it sent the box."""
    if name not in form:
        return False if form.get("_checkboxes") == "1" else default
    return (form.get(name) or "").strip().lower() in {"1", "on", "true", "yes"}


def break_glass_admins(db: Session) -> list[User]:
    """Active admins marked break-glass that can actually sign in with a password."""
    return (
        db.query(User)
        .join(SignInAccount, SignInAccount.person_id == User.id)
        .filter(SignInAccount.role == "admin", User.is_active.is_(True), SignInAccount.is_break_glass.is_(True),
                SignInAccount.password_hash.isnot(None))
        .order_by(User.email)
        .all()
    )


def save(db: Session, encryption_key: str, form: dict[str, str], actor: str) -> list[str]:
    """Validate and store the admin page's form. Returns error messages; on none, flushes (caller commits).

    Form keys: ``tenant_id``, ``client_id``, ``redirect_base``, ``client_secret`` (blank keeps the
    stored one), checkboxes ``enabled``, ``require_mfa``, ``auto_create``, ``password_sign_in`` and
    a hidden ``_checkboxes=1`` so an unticked box reads as off.
    """
    current = load(db)
    errors: list[str] = []
    tenant_id = normalise_guid(form.get("tenant_id", ""))
    if form.get("tenant_id", "").strip() and not tenant_id:
        errors.append("The directory (tenant) ID must be a GUID, such as 00000000-0000-0000-0000-000000000000.")
    client_id = normalise_guid(form.get("client_id", ""))
    if form.get("client_id", "").strip() and not client_id:
        errors.append("The application (client) ID must be a GUID.")
    redirect_base, problem = normalise_redirect_base(form.get("redirect_base", ""))
    if problem:
        errors.append(problem)
    new_secret = (form.get("client_secret") or "").strip()
    if len(new_secret) > MAX_SECRET_LENGTH:
        errors.append(f"The client secret is longer than {MAX_SECRET_LENGTH} characters.")
    if new_secret and not encryption_key:
        errors.append("ENCRYPTION_KEY is not set, so the client secret cannot be stored.")

    values = {
        "enabled": _checked(form, "enabled", current.enabled),
        "tenant_id": tenant_id,
        "client_id": client_id,
        "redirect_base": redirect_base,
        "require_mfa": _checked(form, "require_mfa", current.require_mfa),
        "auto_create": _checked(form, "auto_create", current.auto_create),
        "password_sign_in": _checked(form, "password_sign_in", current.password_sign_in),
        "local_mfa": current.local_mfa,  # its own form (services/local_mfa.save_mode); kept as it is here
        "password_reset": current.password_reset,  # its own form (services/password_reset.save_enabled)
    }
    has_secret = bool(new_secret) or current.has_secret
    if values["enabled"]:
        if not (tenant_id and client_id and redirect_base and has_secret):
            errors.append("To switch Microsoft sign-in on, fill in the tenant ID, client ID, client secret and the register's address.")
        if not encryption_key:
            errors.append("ENCRYPTION_KEY is not set, so Microsoft sign-in cannot be switched on.")
    if not values["password_sign_in"]:
        if not values["enabled"]:
            errors.append("Password sign-in can only be switched off while Microsoft sign-in is on.")
        if not break_glass_admins(db):
            errors.append("Mark at least one active admin with a password as break-glass before switching password sign-in off.")
    if errors:
        return errors

    app_settings.set(db, SETTINGS_KEY, values, actor, "Changed Microsoft sign-in settings")
    if new_secret:
        row = db.get(AppSetting, SECRET_KEY)
        if row is None:
            row = AppSetting(key=SECRET_KEY)
            db.add(row)
        row.value = keyring.fernet(encryption_key).encrypt(new_secret.encode()).decode()
        row.updated_at = utcnow()
        row.updated_by = actor[:254]
        audit.record(db, actor, "update", "settings", None, "Changed the Microsoft sign-in client secret")
        db.flush()
    return []


def client_secret(db: Session, encryption_key: str) -> str:
    """The decrypted client secret. Raises SsoError when it is missing or cannot be decrypted."""
    row = db.get(AppSetting, SECRET_KEY)
    if row is None or not row.value or not encryption_key:
        raise SsoError(MSG_DISABLED, "client secret or ENCRYPTION_KEY missing")
    try:
        return keyring.fernet(encryption_key).decrypt(str(row.value).encode()).decode()
    except (InvalidToken, ValueError) as exc:
        raise SsoError(MSG_DISABLED, "client secret cannot be decrypted with the current ENCRYPTION_KEY") from exc


# --------------------------------------------------------------------------- policy
@dataclass(frozen=True)
class SignInPolicy:
    """What every request needs to know about sign-in, cached on app.state (one process)."""

    sso_enabled: bool = False
    password_sign_in: bool = True
    require_mfa: bool = True
    local_mfa: str = "admins"   # who must use an authenticator app for password sign-in (2.18.0)
    password_reset: bool = False  # the admin switched self-service password reset on (2.19.0)
    # 3.7.0 (#493, AUTH-009): the tenants a Microsoft session may come from: the sign-in tenant and every tenant listed
    # for a company (SsoConfig.tenants), lower case. Empty only while Microsoft sign-in is not set up, when it is off.
    tenants: tuple[str, ...] = ()


def policy_from(config: SsoConfig) -> SignInPolicy:
    """The policy these settings give. Microsoft sign-in counts as on only when it is complete."""
    sso = config.enabled and config.complete
    return SignInPolicy(sso_enabled=sso, password_sign_in=config.password_sign_in or not sso,
                        require_mfa=config.require_mfa, local_mfa=config.local_mfa,
                        password_reset=config.password_reset, tenants=config.tenants)


POLICY_TTL_SECONDS = 5.0  # how long another web worker may keep serving a policy an admin has just changed (#412)


def _store_policy(app: Any, db: Session) -> SignInPolicy:
    policy = policy_from(load(db))
    app.state.sign_in_policy = policy
    app.state.sign_in_policy_loaded = (policy, time.monotonic())
    return policy


def refresh_policy(app: Any, db: Session) -> SignInPolicy:
    """Reload the cached policy (call after any commit that changes the settings)."""
    policy = _store_policy(app, db)
    clear_msal_clients()  # a changed tenant, client or secret must never reuse the old client
    return policy


def current_policy(app: Any) -> SignInPolicy:
    """The cached policy; the permissive default before create_app has loaded it.

    Each web worker keeps its own copy, and only the worker that handled an admin's change is refreshed at once
    (refresh_policy), so a copy older than POLICY_TTL_SECONDS is read again from the database (#412). A policy put on
    the app by hand (tests) is not the one this module stored, and is left alone."""
    policy = getattr(app.state, "sign_in_policy", None)
    loaded = getattr(app.state, "sign_in_policy_loaded", None)
    factory = getattr(app.state, "session_factory", None)
    if policy is not None and loaded is not None and loaded[0] is policy and factory is not None             and time.monotonic() - loaded[1] > POLICY_TTL_SECONDS:
        try:
            with factory() as db:
                policy = _store_policy(app, db)
                db.rollback()
        except Exception:  # noqa: BLE001 - keep serving the last policy; the next request tries again
            log.warning("sign-in policy could not be reloaded", exc_info=True)
            app.state.sign_in_policy_loaded = (policy, time.monotonic())
    return policy or SignInPolicy()


def entra_session_allowed(policy: SignInPolicy, user: User) -> bool:
    """May a Microsoft sign-in (a session, or an assistant grant that came from one) still stand? (3.7.0, #493)

    Microsoft sign-in must be on, and the person's own tenant must still be one of the listed tenants, so removing a
    tenant ends what its people already hold. A person with no tenant (a local account never linked, or one unlinked
    since) cannot hold a Microsoft session, so it fails. Password sessions never come here.
    """
    tenant = (user.entra_tenant_id or "").strip().lower()
    return bool(policy.sso_enabled) and bool(tenant) and tenant in policy.tenants


def password_allowed(policy: SignInPolicy, user: User) -> bool:
    """May this user sign in, or stay signed in, with a password?"""
    return policy.password_sign_in or (user.role == "admin" and bool(user.is_break_glass) and bool(user.is_active))


# --------------------------------------------------------------------------- the flow
def msal_factory(client_id: str, authority: str, client_credential: str) -> Any:
    """Build the MSAL client (tests replace this function).

    MSAL fetches the tenant's OpenID configuration while it builds the client, so this makes a
    network call; _msal_app() keeps the client it builds instead of building one per request.
    """
    import msal

    return msal.ConfidentialClientApplication(
        client_id, authority=authority, client_credential=client_credential, timeout=HTTP_TIMEOUT_SECONDS,
    )


# One MSAL client per set of settings, reused across requests (2.12.0 review fix): every unsigned
# GET /auth/entra/start used to build a new one, a network call to Microsoft each time. MSAL
# expects its application objects to be reused. Keyed by the factory too, so tests that swap the
# factory never get another test's client; emptied whenever the sign-in settings are reloaded.
_MSAL_CLIENTS: dict[tuple, Any] = {}
_MSAL_LOCK = threading.Lock()
MAX_MSAL_CLIENTS = 4


def clear_msal_clients() -> None:
    """Forget every cached MSAL client (refresh_policy calls this after a settings change)."""
    with _MSAL_LOCK:
        _MSAL_CLIENTS.clear()


def _network_errors() -> tuple[type[BaseException], ...]:
    """The exceptions a call to Microsoft can raise for a network or discovery failure."""
    try:
        import requests

        return (requests.exceptions.RequestException, OSError)
    except ImportError:  # pragma: no cover - msal depends on requests
        return (OSError,)


def _msal_app(db: Session, config: SsoConfig, encryption_key: str) -> Any:
    """The MSAL client for these settings. Ends the read transaction before any network call, so a
    slow answer from Microsoft never holds a pooled database connection."""
    secret = client_secret(db, encryption_key)
    db.commit()  # nothing is pending here; this hands the connection back to the pool
    key = (msal_factory, config.client_id, config.authority, hashlib.sha256(secret.encode()).hexdigest())
    with _MSAL_LOCK:
        client = _MSAL_CLIENTS.get(key)
    if client is not None:
        return client
    caught: tuple[type[BaseException], ...] = (ValueError, *_network_errors())
    try:
        client = msal_factory(config.client_id, config.authority, secret)
    except caught as exc:  # discovery failed or Microsoft unreachable
        raise SsoError(MSG_RETRY, f"MSAL client could not be built: {type(exc).__name__}") from exc
    with _MSAL_LOCK:
        if len(_MSAL_CLIENTS) >= MAX_MSAL_CLIENTS:
            _MSAL_CLIENTS.clear()
        _MSAL_CLIENTS[key] = client
    return client


def _fernet(encryption_key: str) -> MultiFernet:
    if not encryption_key:
        raise SsoError(MSG_DISABLED, "ENCRYPTION_KEY missing")
    return keyring.fernet(encryption_key)


def safe_next(next_url: str | None) -> str:
    """A same-site absolute path only (as routes/auth.safe_next), capped in length."""
    if (next_url and len(next_url) <= MAX_NEXT_LENGTH and next_url.startswith("/")
            and not next_url.startswith(("//", "/\\"))
            and not any(ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in next_url)):
        return next_url
    return "/"


def review_cookie_path(next_url: str) -> str:
    """Only a review detail or list can receive a confirmation. Never broaden its cookie to the site."""
    if isinstance(next_url, str) and safe_next(next_url) == next_url and "#" not in next_url:
        # Existing access reviews carry their selected record or list filters in the query string.
        if next_url.partition("?")[0] == REVIEW_PATH:
            return REVIEW_PATH
        match = _CAMPAIGN_RETURN.fullmatch(next_url)
        if match and all(parse_id(value) for value in match.groups() if value is not None):
            return f"{CAMPAIGN_PATH}/{match[1]}"
    raise SsoError(MSG_RETRY, "Invalid review confirmation destination.")


@dataclass
class Started:
    """A flow ready to go: send the browser to ``auth_uri`` and set ``cookie`` as SSO_FLOW_COOKIE."""

    auth_uri: str
    cookie: str


def begin(db: Session, encryption_key: str, intent: str, next_url: str = "/", user: User | None = None,
          stamp: str = "", *, confirmation: str = "") -> Started:
    """Start a sign-in (``intent`` "sign_in") or the linking of ``user``'s account ("link").

    ``stamp`` is the linking user's current session credential stamp; the callback refuses the
    link if it no longer matches (password changed or account changed in between).
    """
    if intent not in INTENTS:
        raise ValueError(intent)
    if intent == INTENT_REVIEW and (not confirmation or not user or not stamp):
        raise ValueError("A review requires the signed-in person and a confirmation target.")
    if intent == INTENT_REVIEW:
        review_cookie_path(next_url)
    if intent == INTENT_LINK and user is None:
        raise ValueError("linking needs the signed-in user")
    config = load(db)
    if not (config.enabled and config.complete):
        raise SsoError(MSG_DISABLED, "sign-in started while not configured")
    flow = _msal_app(db, config, encryption_key).initiate_auth_code_flow(
        scopes=[], redirect_uri=config.redirect_uri, response_mode="form_post",
        **({"prompt": "login", "max_age": 0} if intent == INTENT_REVIEW else {}),
    )
    if "error" in flow or not flow.get("auth_uri"):
        raise SsoError(MSG_RETRY, f"initiate_auth_code_flow failed: {flow.get('error')}")
    auth_uri = flow.pop("auth_uri")
    payload = {
        "v": 1,
        "flow": flow,
        "intent": intent,
        "next": safe_next(next_url),
        "uid": user.id if user is not None else None,
        "stamp": stamp if user is not None else "",
        "nonce_id": secrets.token_urlsafe(8),  # makes every cookie unique even for identical flows
    }
    if intent == INTENT_REVIEW:
        payload.update(confirmation=confirmation, requested=int(time.time()))
    cookie = _fernet(encryption_key).encrypt(json.dumps(payload).encode()).decode()
    return Started(auth_uri=auth_uri, cookie=cookie)


@dataclass
class Completed:
    """The outcome of a callback that succeeded."""

    user: User
    intent: str
    next_url: str
    created: bool = False
    linked: bool = False
    events: list[str] = field(default_factory=list)
    confirmation: str = ""


def read_flow_cookie(encryption_key: str, cookie: str | None) -> dict:
    """Decrypt and check the flow cookie. Raises SsoError(MSG_EXPIRED) when absent, altered or old."""
    if not cookie:
        raise SsoError(MSG_EXPIRED, "flow cookie missing")
    try:
        payload = json.loads(_fernet(encryption_key).decrypt(cookie.encode(), ttl=FLOW_TTL_SECONDS))
    except (InvalidToken, ValueError) as exc:
        raise SsoError(MSG_EXPIRED, "flow cookie invalid or expired") from exc
    if not isinstance(payload, dict) or payload.get("v") != 1 or payload.get("intent") not in INTENTS \
            or not isinstance(payload.get("flow"), dict):
        raise SsoError(MSG_EXPIRED, "flow cookie has an unexpected shape")
    return payload


CLOCK_SKEW_SECONDS = 300


def check_claims(config: SsoConfig, claims: dict, now: float | None = None) -> tuple[str, str]:
    """(tenant id, object id) from the ID token, after this app's own checks, run before any account is found,
    created or linked (2.47.0, design call 7).

    The token comes straight from the token endpoint over TLS for this app's own code, and MSAL checks the state and
    the nonce. MSAL 1.38 and later no longer check the rest of the token, so this does: the tenant is one listed
    (``tid`` a GUID on config.tenants), the issuer is exactly that tenant's, the audience is this app's client ID,
    and the token has not expired.
    """
    tid = normalise_guid(str(claims.get("tid", "")))
    oid = normalise_guid(str(claims.get("oid", "")))
    if not tid or tid not in config.tenants or claims.get("iss") != issuer_for(tid):
        raise SsoError(MSG_WRONG_TENANT, f"tid {claims.get('tid')!r} iss {claims.get('iss')!r}")
    if not config.client_id or claims.get("aud") != config.client_id:
        raise SsoError(MSG_RETRY, f"aud {claims.get('aud')!r} is not this app's client ID")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or exp + CLOCK_SKEW_SECONDS < (now or time.time()):
        raise SsoError(MSG_RETRY, f"exp {exp!r} missing or passed")
    if not oid:
        raise SsoError(MSG_RETRY, "oid missing or not a GUID")
    if config.require_mfa:
        amr = claims.get("amr")
        if not isinstance(amr, list):
            raise SsoError(MSG_NO_AMR, "amr claim missing")
        if "mfa" not in amr:
            raise SsoError(MSG_NO_MFA, f"amr {amr!r}")
    return tid, oid


def _username(claims: dict) -> str:
    for key in ("preferred_username", "email", "upn"):
        value = str(claims.get(key) or "").strip().lower()
        if value and len(value) <= 254 and _EMAIL_RE.fullmatch(value):
            return value
    raise SsoError(MSG_NO_USERNAME, "no preferred_username/email/upn that looks like an address")


def _display_name(claims: dict, email: str) -> str:
    name = " ".join(str(claims.get("name") or "").split())[:200]
    return name or email.split("@")[0][:200] or "Microsoft user"


_GUID_SEARCH = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def is_guest(claims: dict, tenant_id: str) -> bool:
    """Is this a B2B guest of the tenant rather than one of its own people? (2.12.0 review fix)

    Guests invited to the tenant get ID tokens from it with its own tid, so the tenant check alone
    lets them in. Microsoft Learn, ID token and optional claims references: ``acct`` (an optional
    claim) is 1 for a guest; ``idp`` names the identity provider and differs from the issuer for
    guests (another tenant, or live.com for a personal Microsoft account). A guest's user name in
    the resource tenant carries ``#EXT#``.
    """
    if str(claims.get("acct", "")).strip() == "1":
        return True
    for key in ("upn", "preferred_username", "unique_name"):
        if "#ext#" in str(claims.get(key) or "").lower():
            return True
    idp = str(claims.get("idp") or "").strip().lower()
    if idp:
        found = _GUID_SEARCH.search(idp)
        if found is None:
            return "live.com" in idp  # a personal Microsoft account; other non-tenant values pass
        return found.group(0) != tenant_id
    return False


def person_for_identity(db: Session, tid: str, oid: str) -> User | None:
    """The person whose sign-in account holds this Microsoft identity (2.51.0, docs/PEOPLE-AREAS-SPEC.md design call
    5): matched on the account's tenant and object id only, never on a directory account linked to a person, so linking
    a directory account (even an admin one) grants nothing."""
    return (db.query(User).join(SignInAccount, SignInAccount.person_id == User.id)
            .filter(SignInAccount.entra_tenant_id == tid, SignInAccount.entra_object_id == oid).one_or_none())


def _check_email_link_tenant_affinity(db: Session, config: SsoConfig, user: User, tid: str) -> None:
    """Refuse email-based auto-linking across tenants (#1064 / RC-04).

    Never reads PersonDirectoryLink or DirectoryAccount to *grant* access (docs/PEOPLE-AREAS-SPEC.md call 5).
    Instead, fail-closed: refuse automatic email-based linking whenever multiple Microsoft 365 tenants are
    listed on the register, whenever the person belongs to another company (resolving unlisted primary
    tenants via ``tenant_company`` to the first company), or whenever the person is already associated with
    a different tenant. Users on multi-tenant instances link Microsoft explicitly from /account.
    """
    from app.models import Company, DirectoryAccount, PersonDirectoryLink
    from app.platform.services.companies import tenant_company

    if len(config.tenants) > 1:
        raise SsoError(MSG_MULTI_TENANT_LINK,
                       f"user {user.id} email auto-link refused: {len(config.tenants)} Microsoft tenants listed",
                       user_id=user.id)
    if user.company_id is not None and db.query(Company.id).first() is not None:
        resolved_company = tenant_company(db, tid)
        if user.company_id != resolved_company:
            raise SsoError(MSG_TENANT_AFFINITY_LINK,
                           f"user {user.id} email auto-link refused: company {user.company_id} != tenant company {resolved_company}",
                           user_id=user.id)
    other_dir_links = db.query(PersonDirectoryLink.tenant_id).filter(
        PersonDirectoryLink.person_id == user.id,
        PersonDirectoryLink.tenant_id != tid,
    ).first()
    other_dir_accounts = db.query(DirectoryAccount.tenant_id).filter(
        DirectoryAccount.user_id == user.id,
        DirectoryAccount.tenant_id != tid,
    ).first()
    if other_dir_links is not None or other_dir_accounts is not None:
        raise SsoError(MSG_TENANT_AFFINITY_LINK,
                       f"user {user.id} email auto-link refused: associated with another Microsoft tenant",
                       user_id=user.id)


def resolve_sign_in(db: Session, config: SsoConfig, claims: dict) -> Completed:
    """Find, link or create the account for a checked sign-in. Flushes; the caller commits."""
    tid, oid = check_claims(config, claims)
    user = person_for_identity(db, tid, oid)
    if user is not None:
        if not user.is_active:
            raise SsoError(MSG_DEACTIVATED, f"user {user.id} deactivated")
        return Completed(user=user, intent=INTENT_SIGN_IN, next_url="/")

    email = _username(claims)
    user = db.query(User).filter(User.email == email).one_or_none()
    if user is not None and user.account is None:
        # A person with no sign-in (2.51.0): treated as no account, so only the automatic-account rule below may give
        # them one, at the Staff level, exactly as for someone the register has never seen.
        if not config.auto_create:
            raise SsoError(MSG_NO_ACCOUNT, f"person {user.id} has no sign-in and automatic accounts are off")
        if is_guest(claims, tid):
            raise SsoError(MSG_GUEST, f"guest of the tenant (acct {claims.get('acct')!r}, idp {claims.get('idp')!r})")
        if not user.is_active:
            raise SsoError(MSG_DEACTIVATED, f"person {user.id} deactivated")
        _check_email_link_tenant_affinity(db, config, user, tid)
        user.account = SignInAccount(role=constants.DEFAULT_NEW_ROLE, password_hash=None, entra_tenant_id=tid,
                                     entra_object_id=oid)
        audit.record(db, user.email, "create", "user", user.id,
                     "Sign-in account created on first Microsoft sign-in (staff)",
                     {"role": [None, constants.DEFAULT_NEW_ROLE]})
        db.flush()
        return Completed(user=user, intent=INTENT_SIGN_IN, next_url="/", created=True)
    if user is not None:
        if user.entra_object_id is not None:
            raise SsoError(MSG_OTHER_LINK, f"user {user.id} linked to another object id")
        if is_guest(claims, tid):
            # #106: refuse automatic email-based linking for external B2B guests; a guest added by hand
            # signs in with a password and connects Microsoft explicitly from the Account page.
            raise SsoError(MSG_GUEST, f"guest of the tenant (acct {claims.get('acct')!r}, idp {claims.get('idp')!r})")
        if user.role == "admin":
            raise SsoError(MSG_ADMIN_LINK, f"user {user.id} is an admin; automatic linking refused")
        if not user.is_active:
            raise SsoError(MSG_DEACTIVATED, f"user {user.id} deactivated")
        _check_email_link_tenant_affinity(db, config, user, tid)
        user.entra_tenant_id, user.entra_object_id = tid, oid
        audit.record(db, user.email, "entra_link", "user", user.id,
                     "Connected a Microsoft account on first Microsoft sign-in (matched by email address)")
        db.flush()
        return Completed(user=user, intent=INTENT_SIGN_IN, next_url="/", linked=True)

    if not config.auto_create:
        raise SsoError(MSG_NO_ACCOUNT, "no account and automatic accounts are off")
    if db.query(User.id).first() is None:
        # 2.50.0 (#112): on an empty register the first admin's invitation is the only way in.
        raise SsoError(MSG_NO_ACCOUNT, "the register has no accounts yet; the first admin comes by invitation")
    if is_guest(claims, tid):
        # An admin can still add a guest by hand; only the automatic account is refused.
        raise SsoError(MSG_GUEST, f"guest of the tenant (acct {claims.get('acct')!r}, idp {claims.get('idp')!r})")
    from app.platform.services.companies import company_for_tenant

    user = User(email=email, display_name=_display_name(claims, email), password_hash=None, role=constants.DEFAULT_NEW_ROLE,
                is_active=True, entra_tenant_id=tid, entra_object_id=oid,
                company_id=company_for_tenant(db, tid))  # 2.47.0: the company the tenant is listed for
    try:
        with db.begin_nested():  # two callbacks for one new person can race (2.12.0 review fix)
            db.add(user)
            db.flush()
    except IntegrityError:
        other = person_for_identity(db, tid, oid)
        if other is not None and other.is_active:
            return Completed(user=other, intent=INTENT_SIGN_IN, next_url="/")
        raise SsoError(MSG_RETRY, "account created by a parallel sign-in or email already taken") from None
    audit.record(db, email, "create", "user", user.id, "Account created on first Microsoft sign-in (staff)",
                 {"email": [None, email], "role": [None, constants.DEFAULT_NEW_ROLE]})
    db.flush()
    return Completed(user=user, intent=INTENT_SIGN_IN, next_url="/", created=True)


def resolve_link(db: Session, config: SsoConfig, claims: dict, user_id: Any, stamp: str,
                 stamp_of: Any) -> Completed:
    """Connect the Microsoft account in ``claims`` to the account that started the link.

    ``stamp_of(user)`` computes the user's current credential stamp; a mismatch means the
    session that started the link is no longer valid.
    """
    tid, oid = check_claims(config, claims)
    user = db.get(User, user_id) if isinstance(user_id, int) else None
    current = stamp_of(user) if user is not None else ""
    if user is None or not user.is_active or not stamp or not stamp.isascii() \
            or not hmac.compare_digest(stamp, current):
        raise SsoError(MSG_EXPIRED, "linking user gone, deactivated or re-stamped")
    other = person_for_identity(db, tid, oid)
    if other is not None and other.id != user.id:
        raise SsoError(MSG_TAKEN, f"object id already on user {other.id}")
    if user.entra_object_id is not None and (user.entra_tenant_id, user.entra_object_id) != (tid, oid):
        raise SsoError(MSG_OTHER_LINK, f"user {user.id} already linked to another object id")
    linked = user.entra_object_id is None
    user.entra_tenant_id, user.entra_object_id = tid, oid
    if linked:
        audit.record(db, user.email, "entra_link", "user", user.id, "Connected a Microsoft account from the Account page")
    db.flush()
    return Completed(user=user, intent=INTENT_LINK, next_url="/account", linked=linked)


def complete(db: Session, encryption_key: str, cookie: str | None, response: dict[str, str],
             stamp_of: Any) -> Completed:
    """Finish the flow from the posted ``response``. Raises SsoError; flushes, the caller commits."""
    payload = read_flow_cookie(encryption_key, cookie)
    try:
        return _complete(db, encryption_key, payload, response, stamp_of)
    except SsoError as exc:
        exc.intent = payload["intent"]
        raise


def _complete(db: Session, encryption_key: str, payload: dict, response: dict[str, str], stamp_of: Any) -> Completed:
    if payload["intent"] == INTENT_REVIEW:
        review_cookie_path(payload.get("next", ""))
    config = load(db)
    if not (config.enabled and config.complete):
        raise SsoError(MSG_DISABLED, "callback while not configured")
    if response.get("error"):
        raise SsoError(MSG_RETRY, f"Entra returned {response.get('error')}: {str(response.get('error_description', ''))[:300]}")
    try:
        result = _msal_app(db, config, encryption_key).acquire_token_by_auth_code_flow(payload["flow"], dict(response))
    except ValueError as exc:  # state mismatch
        raise SsoError(MSG_RETRY, f"MSAL refused the response: {str(exc)[:300]}") from exc
    except RuntimeError as exc:  # #274: MSAL raises RuntimeError for a nonce or max_age mismatch (and IdTokenError)
        raise SsoError(MSG_RETRY, f"MSAL refused the ID token: {str(exc)[:300]}") from exc
    except _network_errors() as exc:  # the token endpoint could not be reached (2.12.0 review fix)
        raise SsoError(MSG_RETRY, f"token request failed: {type(exc).__name__}") from exc
    if not isinstance(result, dict) or "error" in result:
        detail = (result or {}).get("error_description", "") if isinstance(result, dict) else ""
        raise SsoError(MSG_RETRY, f"token request failed: {(result or {}).get('error') if isinstance(result, dict) else result}: {str(detail)[:300]}")
    claims = result.get("id_token_claims")
    if not isinstance(claims, dict):
        raise SsoError(MSG_RETRY, "no id_token_claims in the token response")
    if payload["intent"] == INTENT_REVIEW:
        # No linking, provisioning or sign-in session on this callback.
        person = person_for_identity(db, *check_claims(config, claims))
        when = claims.get("auth_time")
        if (person is None or not person.is_active or person.id != payload["uid"]
                or not hmac.compare_digest(stamp_of(person), payload["stamp"])
                or type(when) is not int or not payload["requested"] <= when <= time.time() + CLOCK_SKEW_SECONDS
                or time.time() - payload["requested"] > 300):
            raise SsoError(MSG_RETRY, "A fresh check of the same work account is required.")
        return Completed(person, INTENT_REVIEW, safe_next(payload["next"]), confirmation=payload["confirmation"])
    if payload["intent"] == INTENT_LINK:
        done = resolve_link(db, config, claims, payload.get("uid"), str(payload.get("stamp") or ""), stamp_of)
    else:
        done = resolve_sign_in(db, config, claims)
        done.next_url = safe_next(payload.get("next"))
    done.user.last_sign_in_at = utcnow()
    db.flush()
    return done


# --------------------------------------------------------------------------- account changes
def unlink_problem(db: Session, user: User, policy: SignInPolicy) -> str | None:
    """Why ``user``'s Microsoft account may not be disconnected now, or None."""
    if user.entra_object_id is None:
        return "No Microsoft account is connected."
    if not user.password_hash:
        return "This account has no password, so it could not sign in again. Set a password first."
    if not password_allowed(policy, user):
        return "Password sign-in is switched off, so this account could not sign in again."
    return None


def unlink(db: Session, user: User, actor: str) -> None:
    """Disconnect the Microsoft account (check unlink_problem first). Flushes; the caller commits."""
    user.entra_tenant_id = None
    user.entra_object_id = None
    audit.record(db, actor, "entra_unlink", "user", user.id, f"Disconnected the Microsoft account of {user.email}")
    db.flush()


def break_glass_problem(db: Session, user: User, new_role: str, new_active: bool, new_break_glass: bool,
                        policy: SignInPolicy) -> str | None:
    """Why this change to ``user`` must be refused, or None.

    Only active admins can be break-glass. While password sign-in is off, the last break-glass
    admin who can sign in with a password cannot lose that status, the admin role or be deactivated.
    """
    if new_break_glass and (new_role != "admin" or not new_active):
        return "Only active admins can be break-glass accounts."
    if new_break_glass and not user.password_hash and not user.is_break_glass:
        # Break-glass means "can still sign in with a password when Microsoft sign-in is down"
        # (2.12.0 review fix): an admin who only uses Microsoft sign-in cannot be one.
        return "Only admins with a password can be break-glass accounts. Set a password first."
    if policy.password_sign_in:
        return None
    keeps = new_break_glass and new_role == "admin" and new_active and bool(user.password_hash)
    if keeps:
        return None
    others = [u for u in break_glass_admins(db) if u.id != user.id]
    if not others and user in break_glass_admins(db):
        return ("Password sign-in is off and this is the last break-glass admin. Mark another admin as "
                "break-glass, or switch password sign-in back on, first.")
    return None


def set_break_glass(db: Session, user: User, value: bool, actor: str, policy: SignInPolicy) -> str | None:
    """Mark or unmark ``user`` as break-glass. Returns an error message, or None after flushing."""
    problem = break_glass_problem(db, user, user.role or "", bool(user.is_active), value, policy)
    if problem:
        return problem
    if bool(user.is_break_glass) == value:
        return None
    user.is_break_glass = value
    audit.record(db, actor, "update", "user", user.id,
                 f"{'Marked' if value else 'Unmarked'} {user.email} as a break-glass admin",
                 {"is_break_glass": [not value, value]})
    db.flush()
    return None
