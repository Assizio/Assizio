"""Invitation emails (2.16.0, FINAL): new users set their own password from a single-use emailed link.

Rules (invitations instead of admins setting passwords; the rest are design calls in
docs/INVITATIONS-SPEC.md):
- Only an active account with no password can be invited, and only while password sign-in is allowed for
  it (services/sso.password_allowed). Email sending must be ready (services/mail.load(db).ready).
- The link holds secrets.token_urlsafe(TOKEN_BYTES). Only its SHA-256 is stored; the token is never logged,
  audited or stored. A new invitation cancels the earlier open ones for that account.
- A link works once, for VALID_HOURS, while the account is active and still has no password.
- Every refusal at the link gets the same message, so it reveals nothing about accounts.
- Links use the saved register address; it must be https when secure cookies are on.
Functions flush and never commit; the caller commits (also after a failed send, so the send log stays).
"""
from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app import security
from app.models import User, UserInvitation, utcnow
from app.platform.services import audit, mail, sso

TOKEN_BYTES = 32
VALID_HOURS = 72
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{40,60}")  # token_urlsafe(32) is 43 characters
INVALID = "This invitation link is not valid or has expired. Ask an admin to send a new one."


class InvitationError(Exception):
    """An invitation that cannot be sent or used; the message is safe to show."""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def can_invite(db: Session, app: Any, user: User) -> str | None:
    """Why ``user`` cannot be sent an invitation, or None when they can."""
    if not user.is_active:
        return "Only an active account can be invited."
    if user.password_hash:
        return "This account already has a password."
    if not sso.password_allowed(sso.current_policy(app), user):
        return "Password sign-in is switched off for this account (Settings, People and sign-in, Sign-in), so it signs in with Microsoft."
    if not mail.load(db).ready:
        return "Email sending is not set up. Set it up under Settings, Email and notifications first."
    return None


def base_url_problem(base_url: str, https_only: bool) -> str | None:
    """Why the address a link would use is not acceptable, or None."""
    if not base_url:
        return "The register's address is not set (Settings, Email and notifications), so an invitation link cannot be built."
    parts = urlsplit(base_url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return "Check the register address under Settings, Email and notifications."
    if https_only and parts.scheme != "https":
        return "Invitation links must use https. Set the register's address to its https address (Settings, Email and notifications) and send it again."
    return None


@dataclass
class Sent:
    ok: bool
    message: str


def _open(db: Session, user_id: int) -> list[UserInvitation]:
    return db.query(UserInvitation).filter(UserInvitation.user_id == user_id, UserInvitation.used_at.is_(None),
                                           UserInvitation.cancelled_at.is_(None)).all()


def send(db: Session, app: Any, user: User, base_url: str, actor: User, branding: Any,
         now: datetime | None = None) -> Sent:
    """Create an invitation for ``user`` and email it. Earlier open invitations are cancelled."""
    now = now or utcnow()
    problem = can_invite(db, app, user) or base_url_problem(base_url, bool(app.state.settings.session_https_only))
    if problem:
        return Sent(False, problem)
    for old in _open(db, user.id):
        old.cancelled_at = now
    token = secrets.token_urlsafe(TOKEN_BYTES)
    row = UserInvitation(user_id=user.id, token_sha256=token_hash(token), created_at=now,
                         expires_at=now + timedelta(hours=VALID_HOURS), created_by=actor.email[:254])
    db.add(row)
    db.flush()
    link = base_url.rstrip("/") + "/invite/" + token
    result = mail.send(db, app.state.settings.encryption_key, "invitation", user.email,
                       {"name": user.display_name or user.email, "link": link,
                        "expires": row.expires_at.strftime("%d %b %Y %H:%M UTC"),
                        "inviter": actor.display_name or actor.email},
                       branding, actor.email)
    if not result.ok:
        row.cancelled_at = now  # a link nobody received must not stay usable
        audit.record(db, actor.email, "invite", "user", user.id, f"Invitation to {user.email} not sent: {result.error}"[:500])
        db.flush()
        return Sent(False, f"The invitation was not sent: {result.error}")
    audit.record(db, actor.email, "invite", "user", user.id,
                 f"Sent an invitation to {user.email} (valid {VALID_HOURS} hours)")
    db.flush()
    return Sent(True, f"Invitation sent to {user.email}. The link works once, for {VALID_HOURS} hours.")


def find(db: Session, token: str, now: datetime | None = None,
         policy: sso.SignInPolicy | None = None) -> tuple[UserInvitation, User] | None:
    """The usable invitation and its account for ``token``, or None for every kind of refusal.

    ``policy`` is the current sign-in policy: while password sign-in is switched off for the person, the link
    cannot set a password (#383). The routes always pass it."""
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        return None
    now = now or utcnow()
    row = db.query(UserInvitation).filter(UserInvitation.token_sha256 == token_hash(token)).one_or_none()
    if row is None or row.used_at is not None or row.cancelled_at is not None or row.expires_at <= now:
        return None
    user = db.get(User, row.user_id)
    if user is None or user.account is None or not user.is_active or user.password_hash:
        return None  # no register access (#383), deactivated, or a password already set
    if policy is not None and not sso.password_allowed(policy, user):
        return None
    return row, user


def accept(db: Session, token: str, password: str, confirm: str, minimum: int,
           now: datetime | None = None, policy: sso.SignInPolicy | None = None) -> User:
    """Set the account's password from a usable link; the link is used up. Raises InvitationError."""
    now = now or utcnow()
    found = find(db, token, now, policy)
    if found is None:
        raise InvitationError(INVALID)
    row, user = found
    problems = security.password_problems(password or "", minimum)
    if problems:
        raise InvitationError(" ".join(problems))
    if password != confirm:
        raise InvitationError("The two passwords do not match.")
    # Used first, in the same flush: a second submit of the same link finds it used.
    # Still open at the moment of the update (#383): an admin who cancels or resends at the same time wins.
    updated = (db.query(UserInvitation).filter(UserInvitation.id == row.id, UserInvitation.used_at.is_(None),
                                               UserInvitation.cancelled_at.is_(None), UserInvitation.expires_at > now)
               .update({UserInvitation.used_at: now}, synchronize_session=False))
    if updated != 1:
        raise InvitationError(INVALID)
    user.password_hash = security.hash_password(password)
    user.failed_logins, user.locked_until = 0, None
    from app.platform.services import password_reset

    password_reset.cancel_open(db, user, now)  # 2.19.0 (none can exist without a password; kept for the rule)
    for other in _open(db, user.id):
        other.cancelled_at = now
    audit.record(db, user.email, "password_set", "user", user.id, f"{user.email} set a password from an invitation")
    db.flush()
    return user
