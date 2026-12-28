"""Support access (2.36.0, FINAL): our support accounts, how they sign in to a register, and what marks their work.

Rules (docs/PROBLEM-REPORTS-SPEC.md, design calls 17 to 20):
- Support accounts are rows in ``support_operators``, never in ``users``. Only the server command
  ``python -m app.cli support-operator add|disable|list`` (add_operator, disable_operator, operators) creates or changes
  them; no register route writes the table. So an organisation's admin cannot create one, raise one, reset its
  password, invite it, link it to Microsoft sign-in or sign in as it.
- Support access works only when the install setting SUPPORT_ACCESS is on (Settings.support_access, from the
  environment). When it is off every /support page answers 404 and nobody can sign in there.
- Sign-in is its own form: email, password and the current authenticator code, every time. One answer for every
  failure; LOCKOUT_THRESHOLD failures lock the account for LOCKOUT_MINUTES; a code step is accepted once.
- A support session holds ``op_uid`` and ``op_cred`` and never ``uid``, so security.current_user treats it as signed
  out and every register page refuses it. Starting one clears whatever the session held. The stamp is an HMAC of the
  password hash and the authenticator counter, so a new password, a new secret or disabling the account ends it.
- Everything support does is audited with the actor operator_actor(op): "Support: <name> <email>".
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from datetime import timedelta
from typing import Any, cast

from cryptography.fernet import InvalidToken, MultiFernet
from fastapi import HTTPException, Request, status
from sqlalchemy import case, func, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app import security
from app.models import SupportOperator, utcnow
from app.platform.services import audit, totp
from app.platform.services import keyring

LOCKOUT_THRESHOLD = security.LOCKOUT_THRESHOLD  # the number security.reserve_attempt holds tries to
LOCKOUT_MINUTES = 15
SESSION_UID = "op_uid"
SESSION_CRED = "op_cred"
LOGIN_ERROR = "Incorrect email, password or code."
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,189}$")
ISSUER = "Register support"


class SupportError(ValueError):
    """A support account could not be made or changed (the message is safe to print)."""


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "support_access", False))


def operator_actor(op: SupportOperator) -> str:
    return f"Support: {op.display_name} <{op.email}>"[:254]


def _fernet(encryption_key: str) -> MultiFernet:
    if not encryption_key:
        raise SupportError("ENCRYPTION_KEY is not set, so a support account's authenticator secret cannot be stored.")
    return keyring.fernet(encryption_key)


def _secret(op: SupportOperator, encryption_key: str) -> bytes | None:
    try:
        return _fernet(encryption_key).decrypt(op.mfa_secret.encode())
    except (InvalidToken, SupportError, ValueError):
        return None


# ------------------------------------------------------------------ server command (app.cli)
def add_operator(db: Session, email: str, name: str, password: str, encryption_key: str,
                 min_length: int) -> tuple[SupportOperator, str]:
    """Create a support account and its authenticator secret. Returns (account, otpauth URI shown once).
    Flushes; the caller commits. Raises SupportError with a printable message."""
    email = (email or "").strip().lower()
    name = (name or "").strip()
    if not _EMAIL.fullmatch(email):
        raise SupportError("Give an email address for the support account.")
    if not name or len(name) > 200 or any(ord(c) < 32 for c in name):
        raise SupportError("Give a name of at most 200 characters for the support account.")
    problems = security.password_problems(password, min_length)
    if problems:
        raise SupportError(" ".join(problems))
    existing = db.query(SupportOperator).filter(SupportOperator.email == email).one_or_none()
    if existing is not None and existing.mfa_secret:
        raise SupportError("A support account with that email address exists already.")
    secret = totp.new_secret()
    if existing is not None:  # 3.7.0 (#499): an account whose secret rotate-encryption-key --forget-unreadable cleared
        existing.display_name, existing.password_hash = name, security.hash_password(password)
        existing.mfa_secret = _fernet(encryption_key).encrypt(secret).decode()
        existing.mfa_counter, existing.mfa_last_step = (existing.mfa_counter or 1) + 1, None
        existing.is_active, existing.failed_logins, existing.locked_until = True, 0, None
        db.flush()
        audit.record(db, "cli", "update", "support_operator", existing.id,
                     f"Support account {email} set up again on the server")
        return existing, totp.provisioning_uri(ISSUER, email, secret)
    op = SupportOperator(email=email, display_name=name, password_hash=security.hash_password(password),
                         mfa_secret=_fernet(encryption_key).encrypt(secret).decode(), mfa_counter=1, is_active=True,
                         failed_logins=0)
    db.add(op)
    db.flush()
    audit.record(db, "cli", "create", "support_operator", op.id, f"Support account {email} created on the server")
    return op, totp.provisioning_uri(ISSUER, email, secret)


def disable_operator(db: Session, email: str) -> bool:
    """Switch a support account off and end its sessions (the counter moves on). False when there is none."""
    op = db.query(SupportOperator).filter(SupportOperator.email == (email or "").strip().lower()).one_or_none()
    if op is None:
        return False
    op.is_active = False
    op.mfa_counter = (op.mfa_counter or 1) + 1
    audit.record(db, "cli", "update", "support_operator", op.id, f"Support account {op.email} switched off on the server")
    db.flush()
    return True


def operators(db: Session) -> list[SupportOperator]:
    return db.query(SupportOperator).order_by(SupportOperator.display_name, SupportOperator.email).all()


# ------------------------------------------------------------------ sign-in
_STAMP_DOMAIN = b"assizio-support-stamp-v1"


def _stamp_key(secret_key: str) -> bytes:
    """A key for support stamps only, derived from SECRET_KEY (#1009, as security._credential_stamp_key), so a stamp
    never reuses the key that signs session cookies nor the one behind register stamps."""
    return hmac.new(secret_key.encode(), _STAMP_DOMAIN, hashlib.sha256).digest()


def stamp(op: SupportOperator, secret_key: str) -> str:
    material = f"support|{op.id}|{op.password_hash}|mfa:{op.mfa_counter}"
    return hmac.new(_stamp_key(secret_key), material.encode(), hashlib.sha256).hexdigest()[:32]


def authenticate(db: Session, settings: Any, email: str, password: str, code: str,
                 now: float | None = None) -> SupportOperator | None:
    """The support account when email, password and code are all right, else None. Counts failures and locks.

    The password hash runs exactly once on every path (as security.authenticate), so the answer takes the same
    time whether or not the account exists. Nothing here starts a session.
    """
    if not enabled(settings):
        return None
    now = time.time() if now is None else now
    when = utcnow()
    op = db.query(SupportOperator).filter(SupportOperator.email == (email or "").strip().lower()).one_or_none()
    op_id = op.id if op is not None else None
    op_hash = op.password_hash if op is not None else None
    op_active = bool(op.is_active) if op is not None else False
    db.commit()  # nothing written yet: hand the connection back before the hash waits for a slot (#382, #458)
    if op_id is None or not op_active:
        security.verify_password(password, None)
        return None
    # After 3.19.1: a try is reserved on the account first, which a locked account refuses, so sign-ins sent together
    # cannot be checked past the lock.
    if not security.reserve_attempt(db, op_id, operator=True):
        security.verify_password(password, None)
        return None
    reserved = True
    try:
        signed_in, reserved = _check(db, settings, op_id, op_hash, password, code, now, when)
        return signed_in
    finally:
        if reserved:  # nothing was counted: the hash never ran, or the sign-in was abandoned
            db.rollback()
            security.release_attempt(db, op_id, operator=True)
            db.commit()


def _check(db: Session, settings: Any, op_id: int, op_hash: str | None, password: str, code: str, now: float,
           when) -> tuple[SupportOperator | None, bool]:
    """The check itself, with a try reserved: (who signed in, whether the try still has to be given back)."""
    password_ok = security.verify_password(password, op_hash)
    op = db.get(SupportOperator, op_id, populate_existing=True)
    if op is None or not op.is_active:  # removed or deactivated while the hash ran
        db.rollback()
        return None, True
    secret = _secret(op, settings.encryption_key) if password_ok else None
    step = totp.verify(secret, (code or "").strip(), now, op.mfa_last_step) if secret else None
    if not password_ok or step is None:
        failures = func.coalesce(SupportOperator.failed_logins, 0) + 1
        locks = failures >= LOCKOUT_THRESHOLD
        counted = db.execute(update(SupportOperator).where(SupportOperator.id == op.id).values(
            failed_logins=case((locks, 0), else_=failures),
            locked_until=case((locks, when + timedelta(minutes=LOCKOUT_MINUTES)), else_=SupportOperator.locked_until)
        ).returning(SupportOperator.failed_logins)).scalar()
        if counted == 0:  # locked by this failure (#492)
            from app.platform.services import security_events

            security_events.record(db, "account_locked", family=security_events.SIGN_IN,
                                   reason="too many failed support sign-ins", entity_type="support_operator",
                                   entity_id=op.id, summary="Support account locked after repeated failed sign-ins")
        audit.record(db, operator_actor(op), "login_failed", "support_operator", op.id, "Failed support sign-in")
        security.release_attempt(db, op_id, operator=True)
        db.commit()  # the count and the release together
        return None, False
    # The step is taken with a conditional UPDATE, so two sign-ins racing with the same code cannot both pass.
    taken = cast(CursorResult[Any], db.execute(update(SupportOperator).where(
        SupportOperator.id == op.id,
        (SupportOperator.mfa_last_step.is_(None)) | (SupportOperator.mfa_last_step < step)).values(
        mfa_last_step=step, failed_logins=0, locked_until=None, last_sign_in_at=when))).rowcount
    if taken != 1:
        db.rollback()
        return None, True
    audit.record(db, operator_actor(op), "login", "support_operator", op.id, "Support signed in")
    security.release_attempt(db, op_id, operator=True)
    db.commit()
    db.refresh(op)
    return op, False


def start_session(request: Request, op: SupportOperator) -> None:
    """A fresh session for support only: whatever the browser held before (a register session) goes."""
    request.session.clear()
    request.session[SESSION_UID] = op.id
    request.session[security.SID_KEY] = secrets.token_urlsafe(18)  # #341/#458: lets sign-out end this session on the server
    request.session[security.STARTED_KEY] = int(time.time())       # #341/#458: the absolute age limit counts from here
    request.session[SESSION_CRED] = stamp(op, request.app.state.settings.secret_key)


def current_operator(request: Request) -> SupportOperator:
    """Dependency for /support pages: 404 while support access is off, 401 without a valid support session."""
    settings = request.app.state.settings
    if not enabled(settings):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    op_id = request.session.get(SESSION_UID)
    cred = request.session.get(SESSION_CRED)
    op = request.state.db.get(SupportOperator, op_id) if isinstance(op_id, int) else None
    if (
        op is None
        or not op.is_active
        or not isinstance(cred, str)
        or not hmac.compare_digest(cred, stamp(op, settings.secret_key))
        or security.session_expired(request.state.db, request)
    ):
        request.session.pop(SESSION_UID, None)
        request.session.pop(SESSION_CRED, None)
        if isinstance(op_id, int):
            request.session.pop(security.SID_KEY, None)
            request.session.pop(security.STARTED_KEY, None)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Support sign-in required")
    request.state.operator = op
    return op


def require_enabled(request: Request) -> None:
    """Dependency for the support sign-in pages: 404 while support access is off."""
    if not enabled(request.app.state.settings):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
