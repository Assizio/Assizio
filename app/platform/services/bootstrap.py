"""First-run bootstrap of the initial admin account, and the first admin by invitation (2.50.0, #112).

Two ways the first admin arrives:

- Outside hosted mode (our own test installs), as before: ``BOOTSTRAP_ADMIN_EMAIL`` and ``BOOTSTRAP_ADMIN_PASSWORD``
  in the environment create the admin on the first start, when the users table is empty.
- Hosted mode: never from the environment (the app refuses to start with a bootstrap password set, app/hosting.py).
  During provisioning we run ``python -m app.cli first-admin --email ... --address https://...``, which creates the
  admin with no password and prints a single-use invitation link that expires after
  ``services/invitations.VALID_HOURS`` hours; the admin sets their own password through it. On an empty database that
  link is the only way in: there is no password to sign in with, Microsoft sign-in is not set up, and Microsoft sign-in
  never creates an account while the register has none (app/platform/services/sso.py).

Both take a transaction-level advisory lock (``LOCK_ID``) and count the users inside it, so two processes starting on
an empty database (or two provisioning runs) cannot both create a first admin.
"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import PLACEHOLDER, Settings
from app.models import User, UserInvitation, utcnow
from app.security import hash_password, password_problems

log = logging.getLogger("assizio.bootstrap")

from app.platform.services.lock_ids import BOOTSTRAP_LOCK_ID as LOCK_ID  # noqa: E402  (registry, #411)


class FirstAdminError(Exception):
    """The first admin cannot be invited; the message is safe to print."""


def _lock(db: Session) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": LOCK_ID})


def ensure_bootstrap_admin(db: Session, settings: Settings) -> None:
    """Create the first admin when the users table is empty and settings are complete (never in hosted mode)."""
    from app.platform.services import whats_new

    if settings.hosted:
        return
    if db.query(User.id).first() is not None:
        return
    email = (settings.bootstrap_admin_email or "").strip()
    password = settings.bootstrap_admin_password or ""
    # app/config.py secret_problems stops the start for a placeholder or a common password; this account is an Owner, so
    # it is checked again here for anything that calls this directly (#1005).
    if (not email or PLACEHOLDER.casefold() in password.casefold()
            or password_problems(password, settings.min_password_length)):
        log.warning(
            "Bootstrap admin not created: set BOOTSTRAP_ADMIN_EMAIL and "
            "BOOTSTRAP_ADMIN_PASSWORD (at least %d characters, and not a common password) before the first run.",
            settings.min_password_length,
        )
        return
    _lock(db)
    if db.query(User.id).first() is not None:  # another process got there first, while this one waited
        db.rollback()
        return
    user = User(
        email=email.lower(),
        display_name=email.split("@")[0] or "Administrator",
        password_hash=hash_password(password),
        role="admin",
        is_owner=True,  # #358: the first account is the Owner; only an Owner can make another
        is_active=True,
    )
    db.add(user)
    whats_new.mark_announced(db)
    db.commit()
    log.info("Created bootstrap admin %s", user.email)


@dataclass
class Invited:
    user: User
    link: str
    expires_at: datetime


def invite_first_admin(db: Session, email: str, address: str, now: datetime | None = None) -> Invited:
    """Create the first admin (an Owner, no password) and a single-use invitation link. Flushes; the caller commits.

    Refused when the register already has any account: from then on admins invite people from Admin, Users. The one
    exception is a first admin whose invitation was never used (it expired or the email went astray): that account has
    never signed in and has no password, so a new link replaces the old one (and the address, when a different one is
    given), and no other way in opens meanwhile."""
    from app.platform.services import audit, invitations, mail, whats_new

    now = now or utcnow()
    clean = mail.valid_address(email)
    if not clean:
        raise FirstAdminError("Give the first admin's email address as a plain address, such as it@example.org.")
    base = (address or "").strip().rstrip("/")
    problem = invitations.base_url_problem(base + "/", True)
    if problem or base.count("/") != 2:
        raise FirstAdminError("Give the register's own https address with nothing after the host name, such as "
                              "https://example.assizio.co.uk.")
    _lock(db)
    users = db.query(User).order_by(User.id).limit(2).all()
    if users:
        user = users[0] if len(users) == 1 else None
        pending = (user is not None and user.role == "admin" and user.password_hash is None
                   and user.entra_object_id is None and user.last_sign_in_at is None
                   and db.query(UserInvitation.id).filter(UserInvitation.user_id == user.id,
                                                          UserInvitation.created_by == "provisioning").first()
                   is not None
                   and db.query(UserInvitation.id).filter(UserInvitation.user_id == user.id,
                                                          UserInvitation.used_at.isnot(None)).first() is None)
        if not pending:
            raise FirstAdminError("The register already has accounts, so there is no first admin to invite. Invite "
                                  "people from Admin, Users.")
        assert user is not None
        for old in db.query(UserInvitation).filter(UserInvitation.user_id == user.id, UserInvitation.used_at.is_(None),
                                                   UserInvitation.cancelled_at.is_(None)).all():
            old.cancelled_at = now
        user.email, user.display_name = clean.lower(), clean.split("@")[0]
        db.flush()
    else:
        user = User(email=clean.lower(), display_name=clean.split("@")[0], password_hash=None, role="admin",
                    is_owner=True, is_active=True)
        db.add(user)
        whats_new.mark_announced(db)
        db.flush()
    token = secrets.token_urlsafe(invitations.TOKEN_BYTES)
    expires = now + timedelta(hours=invitations.VALID_HOURS)
    db.add(UserInvitation(user_id=user.id, token_sha256=invitations.token_hash(token), created_at=now,
                          expires_at=expires, created_by="provisioning"))
    audit.record(db, "provisioning", "invite", "user", user.id,
                 f"Invited the first admin {user.email} (valid {invitations.VALID_HOURS} hours)")
    db.flush()
    return Invited(user, f"{base}/invite/{token}", expires)
