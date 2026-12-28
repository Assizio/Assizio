"""Self-service password reset (2.19.0, FINAL): a single-use link emailed to the account's own address.

Rules (28 Nov 2026, and docs/PASSWORD-RESET-SPEC.md):
- Off until an admin switches it on under Admin, Sign-in. It can be switched on only while email sending is
  ready and the register address (Admin, Email, app/platform/services/site.py) is set, https while secure cookies are on.
- Links always start from the stored register address, never from the request's Host header,
  because anyone can ask for one.
- Who can reset: an active account that already has a password and may use password sign-in. An admin only
  when an authenticator app is set up, and the reset still asks for its code; anyone else with an
  app is asked for it too. Everyone else silently gets nothing.
- The request form always gives the same answer, and the email is built and sent after the response
  (send_later), so the answer takes the same time whether or not an account exists. Requests never lock or
  change the account.
- The token is secrets.token_urlsafe(TOKEN_BYTES); only its SHA-256 is stored. A link works once, for
  VALID_MINUTES. A new request cancels the earlier open links; any other password change cancels them too
  (cancel_open, called by the own change, the admin's set and invitations.accept).
- At most MAX_PER_HOUR reset emails per account per hour, counted from the table (survives a restart), and a
  per-network limit on the request form and the link pages (app.state.reset_throttle, in the routes).
- Every refusal at the link gets INVALID. After a reset the password changes, the other sessions end (the
  stamp), the 15-minute lock clears, the 100-wrong-code lock does not; the link never signs anyone in. A notice
  email says the password was changed.
- Audit: an email sent for an eligible account, a completed reset, a refused completion for a known link. The
  token never reaches the audit log, the send log (subject only) or the app log (main.MaskInvitationLinks).
"""
from __future__ import annotations

import hashlib
import logging
import re
import secrets
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import security
from app.models import PasswordReset, User, utcnow
from app.platform.services import app_settings, audit, branding, local_mfa, mail, site, sso

log = logging.getLogger("assizio.password_reset")

TOKEN_BYTES = 32
VALID_MINUTES = 30
MAX_PER_HOUR = 3
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{40,60}")
INVALID = "This reset link is not valid or has expired. Ask for a new one from the sign-in page."
REQUEST_ANSWER = ("If that address belongs to an account that can reset its password, an email with a link is on "
                  "its way. It works once, for 30 minutes.")
TEMPLATE_LINK = "password_reset"
TEMPLATE_CHANGED = "password_changed"
ACTOR = "password-reset"


class ResetError(Exception):
    """A reset that cannot go ahead; the message is safe to show."""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


# ------------------------------------------------------------------ the switch
def setting_on(db: Session) -> bool:
    return sso.load(db).password_reset


def why_not_ready(db: Session, app: Any) -> str | None:
    """Why the feature cannot work now (email or the register address missing), or None."""
    if not mail.load(db).ready:
        return "Email sending is not set up."
    address = site.register_address(db)
    if not address:
        return "The register's address is not set."
    if app.state.settings.session_https_only and not address.startswith("https://"):
        return "The register's address must start with https:// while the register sends secure cookies."
    return None


def enabled(db: Session, app: Any) -> bool:
    """Switched on and able to send links."""
    return setting_on(db) and why_not_ready(db, app) is None


def save_enabled(db: Session, app: Any, on: bool, actor: str) -> list[str]:
    """Switch the feature on or off. Returns problems; on none it has audited and flushed (caller refreshes the
    sign-in policy)."""
    if on:
        problem = why_not_ready(db, app)
        if problem:
            return [f"Password reset by email cannot be switched on: {problem}"]
    raw = app_settings.get(db, sso.SETTINGS_KEY, {}) or {}
    raw = raw if isinstance(raw, dict) else {}
    for key, default in sso.DEFAULTS.items():
        raw.setdefault(key, default)
    raw["password_reset"] = bool(on)
    app_settings.set(db, sso.SETTINGS_KEY, raw, actor,
                     "Password reset by email switched " + ("on" if on else "off"))
    return []


# ------------------------------------------------------------------ who can reset
def eligible(db: Session, app: Any, user: User | None) -> bool:
    if user is None or not user.is_active or not user.password_hash:
        return False
    if not sso.password_allowed(sso.current_policy(app), user):
        return False
    if user.role == "admin" and not local_mfa.has_app(user):
        return False  # admins only with an authenticator app, and the reset asks for its code
    return True


def needs_code(user: User) -> bool:
    return local_mfa.has_app(user)


# ------------------------------------------------------------------ requesting a link
def _open(db: Session, user_id: int) -> list[PasswordReset]:
    return db.query(PasswordReset).filter(PasswordReset.user_id == user_id, PasswordReset.used_at.is_(None),
                                          PasswordReset.cancelled_at.is_(None)).all()


def cancel_open(db: Session, user: User, now: datetime | None = None) -> int:
    """Cancel every open link of ``user`` (any password change does this). Returns how many. Flushes."""
    now = now or utcnow()
    rows = _open(db, user.id)
    for row in rows:
        row.cancelled_at = now
    db.flush()
    return len(rows)


def request(db: Session, app: Any, email: str, now: datetime | None = None) -> tuple[int, str] | None:
    """Make a link for the account with this address when it may have one. Returns (user id, token) for
    send_later, or None; the route shows REQUEST_ANSWER either way. Commits."""
    now = now or utcnow()
    address = str(email or "").strip().lower()[:254]
    if not address or not enabled(db, app):
        db.rollback()
        return None
    user = db.query(User).filter(User.email == address).one_or_none()
    if user is None or not eligible(db, app, user):
        db.rollback()
        return None
    recent = (db.query(func.count(PasswordReset.id))
              .filter(PasswordReset.user_id == user.id, PasswordReset.created_at > now - timedelta(hours=1)).scalar())
    if recent >= MAX_PER_HOUR:
        db.rollback()
        return None
    cancel_open(db, user, now)
    token = secrets.token_urlsafe(TOKEN_BYTES)
    db.add(PasswordReset(user_id=user.id, token_sha256=token_hash(token), created_at=now,
                         expires_at=now + timedelta(minutes=VALID_MINUTES)))
    db.commit()
    return user.id, token


def send_later(app: Any, user_id: int, token: str) -> None:
    """Email the link (a background task after the response). A failed send cancels the link. Never raises."""
    try:
        with app.state.session_factory() as db:
            user = db.get(User, user_id)
            row = db.query(PasswordReset).filter(PasswordReset.token_sha256 == token_hash(token)).one_or_none()
            base = site.register_address(db)
            if user is None or row is None or not base:
                return
            link = f"{base}/password/reset/{token}"
            result = mail.send(db, app.state.settings.encryption_key, TEMPLATE_LINK, user.email,
                               {"name": user.display_name or user.email, "reset_link": link,
                                "expires": row.expires_at.strftime("%d %b %Y %H:%M UTC")},
                               branding.load(db, app.state.settings), ACTOR)
            if result.ok:
                audit.record(db, user.email, "password_reset", "user", user.id,
                             f"Password reset email sent to {user.email}")
            else:
                row.cancelled_at = utcnow()  # a link nobody received must not stay usable
                audit.record(db, user.email, "password_reset", "user", user.id,
                             f"Password reset email to {user.email} not sent: {result.error}"[:500])
            db.commit()
    except Exception:  # noqa: BLE001 - a background task must never take the process down
        log.warning("password reset email failed", exc_info=True)


# ------------------------------------------------------------------ using a link
def find(db: Session, app: Any, token: str, now: datetime | None = None) -> tuple[PasswordReset, User] | None:
    """The usable link and its account, or None for every kind of refusal (shape, unknown, used, cancelled,
    expired, the account no longer eligible)."""
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        return None
    now = now or utcnow()
    row = db.query(PasswordReset).filter(PasswordReset.token_sha256 == token_hash(token)).one_or_none()
    if row is None or row.used_at is not None or row.cancelled_at is not None or row.expires_at <= now:
        return None
    user = db.get(User, row.user_id)
    if user is None or not eligible(db, app, user):
        return None
    return row, user


def complete(db: Session, app: Any, token: str, password: str, confirm: str, code: str,
             now: datetime | None = None) -> User:
    """Set a new password from a usable link; the link is used up. Raises ResetError. Commits."""
    now = now or utcnow()
    found = find(db, app, token, now)
    if found is None:
        db.rollback()
        raise ResetError(INVALID)
    row, user = found
    minimum = app.state.settings.min_password_length
    problems = security.password_problems(password or "", minimum)
    if password != confirm:
        problems.append("The two passwords do not match.")
    if problems:
        _refused(db, user, "the new password was not accepted")
        raise ResetError(" ".join(problems))
    if needs_code(user):
        user_id = user.id
        result = local_mfa.check(db, app, user, (code or "")[:64], None)
        if not result.ok:
            refused_user = db.get(User, user_id)
            if refused_user is not None:
                _refused(db, refused_user, "the authenticator code was not right")
            raise ResetError(result.message)
        reloaded_user = db.get(User, user_id)
        reloaded_row = db.get(PasswordReset, row.id)
        if reloaded_user is None or reloaded_row is None:
            db.rollback()
            raise ResetError(INVALID)
        user = reloaded_user
        row = reloaded_row
    # Used first, with a condition: a second submit of the same link, even at the same moment, finds it used.
    updated = (db.query(PasswordReset).filter(PasswordReset.id == row.id, PasswordReset.used_at.is_(None),
                                              PasswordReset.cancelled_at.is_(None))
               .update({PasswordReset.used_at: now}, synchronize_session=False))
    if updated != 1:
        db.rollback()
        raise ResetError(INVALID)
    user.password_hash = security.hash_password(password)
    user.failed_logins, user.locked_until = 0, None  # mfa_failures stays: only an admin's Unlock clears it
    cancel_open(db, user, now)
    audit.record(db, user.email, "password_reset", "user", user.id, f"{user.email} reset their password by email")
    db.commit()
    return user


def _refused(db: Session, user: User, why: str) -> None:
    audit.record(db, user.email, "password_reset_failed", "user", user.id, f"Password reset refused: {why}")
    db.commit()


def notify_changed(app: Any, user_id: int) -> None:
    """Tell the account its password was changed (a background task). Never raises."""
    try:
        with app.state.session_factory() as db:
            user = db.get(User, user_id)
            if user is None or not mail.load(db).ready:
                return
            mail.send(db, app.state.settings.encryption_key, TEMPLATE_CHANGED, user.email,
                      {"name": user.display_name or user.email, "when": utcnow().strftime("%d %b %Y %H:%M UTC")},
                      branding.load(db, app.state.settings), ACTOR)
            db.commit()
    except Exception:  # noqa: BLE001
        log.warning("password changed notice failed", exc_info=True)
