"""Multi-factor authentication for local accounts (2.18.0, FINAL): authenticator apps and recovery codes.

Rules (28 Nov 2026, and docs/LOCAL-MFA-SPEC.md):
- The second step for password sign-in is a code from an authenticator app (app/platform/services/totp.py), or a one-time
  recovery code for a lost phone. Never a code by email (NIST SP 800-63B-4: email SHALL NOT be used for
  out-of-band authentication). Microsoft sign-ins keep their own MFA check and are not affected.
- Who must use it is the admin's choice under Admin, Sign-in (MODES): off, required for admins (the default,
  break-glass admins included), or required for everyone. Anyone may set one up when it is not required. It is
  enforced only while ENCRYPTION_KEY is set, because the secrets are stored encrypted with it.
- Enrolment: a 160-bit secret, shown once as a QR code and as text; nothing is stored on the account until a
  code from the app is right (the pending secret travels encrypted in the session for ENROL_SECONDS). Ten
  recovery codes are made at the same time and shown once.
- Checking: the current step and one step back; the last accepted step moves forward with one conditional
  UPDATE, so a code works once even with two requests at once. A recovery code is marked used the same way.
- Failures count towards the existing five-failure, 15-minute lock, and towards MAX_FAILURES consecutive wrong
  codes, which locks the app until an admin uses Unlock (NIST SP 800-63B-4 section 3.2.2). A right code resets
  the count; a password reset does not.
- Setting up, removing or resetting an app moves ``mfa_counter``, which is part of the session stamp, so
  every other session ends. Accounts that never had an app keep today's stamp.
- Notice emails (when email is set up) tell the person an app was set up or removed, new recovery codes were
  made, or a recovery code was used, with no code or secret in them. A failed notice never blocks anything.
- Everything is audited without codes or secrets.
"""
from __future__ import annotations

import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, cast

from cryptography.fernet import InvalidToken, MultiFernet
from sqlalchemy import case, func, or_, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app import security
from app.models import SignInAccount, User, UserRecoveryCode, utcnow
from app.platform.services import app_settings, audit, mail, sso, totp
from app.platform.services import keyring

log = logging.getLogger("assizio.local_mfa")

MODE_OFF, MODE_ADMINS, MODE_EVERYONE = sso.LOCAL_MFA_MODES
MODES = sso.LOCAL_MFA_MODES
MODE_LABELS = {MODE_OFF: "Off", MODE_ADMINS: "Required for admins", MODE_EVERYONE: "Required for everyone"}
DEFAULT_MODE = MODE_ADMINS
MAX_FAILURES = 100
RECOVERY_CODES = 10
INDEX_LENGTH = 4
SECRET_LENGTH = 10
ENROL_SECONDS = 600     # how long a shown QR code can still be confirmed
ENROL_KEY = "mfa_enrol"
TEMPLATE_KEY = "mfa_notice"
_B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"

INVALID = "That code is not right. Use the current code from your authenticator app, or a recovery code."
LOCKED = ("Your authenticator app is locked after too many wrong codes. Ask an administrator to unlock your "
          "account.")
NO_KEY = "Authenticator apps cannot be used because ENCRYPTION_KEY is not set on the server."

EVENT_SET_UP = "An authenticator app was set up for your account."
EVENT_CODES = "New recovery codes were made for your account. The old ones no longer work."
EVENT_RECOVERY = "A recovery code was used to sign in to your account."


class MfaError(Exception):
    """An action that cannot go ahead; the message is safe to show."""


# ------------------------------------------------------------------ who must use it
def available(app: Any) -> bool:
    """Can secrets be stored (ENCRYPTION_KEY set)?"""
    return bool(getattr(app.state.settings, "encryption_key", ""))


def has_app(user: User) -> bool:
    return user.mfa_enabled_at is not None and bool(user.mfa_secret)


def required_for(policy: sso.SignInPolicy, user: User) -> bool:
    """Does the admin's setting require an app for this account's password sign-in?"""
    if policy.local_mfa == MODE_EVERYONE:
        return True
    if policy.local_mfa == MODE_ADMINS:
        return user.role == "admin"
    return False


def enforced_for(app: Any, user: User) -> bool:
    """Required by the setting, and enforceable on this server."""
    return available(app) and required_for(sso.current_policy(app), user)


def needs_code(app: Any, user: User) -> bool:
    """Does a password sign-in for this account need the code step (or set-up first)?"""
    return has_app(user) or enforced_for(app, user)


def save_mode(db: Session, app: Any, mode: str, actor: User) -> list[str]:
    """Store the setting. Returns problems; on none it has audited and flushed (the caller refreshes the policy).

    An admin cannot turn on a requirement that covers themselves before setting up their own app.
    """
    mode = str(mode or "").strip()
    if mode not in MODES:
        return ["Choose who must use an authenticator app from the list."]
    if mode != MODE_OFF and not available(app):
        return [NO_KEY]
    if required_for(sso.SignInPolicy(local_mfa=mode), actor) and not has_app(actor):
        return ["Set up your own authenticator app under Account first, so the requirement cannot lock you out."]
    raw = app_settings.get(db, sso.SETTINGS_KEY, {}) or {}
    raw = raw if isinstance(raw, dict) else {}
    for key, default in sso.DEFAULTS.items():
        raw.setdefault(key, default)
    raw["local_mfa"] = mode
    app_settings.set(db, sso.SETTINGS_KEY, raw, actor.email,
                     f"Authenticator app for password sign-in: {MODE_LABELS[mode]}")
    return []


# ------------------------------------------------------------------ secrets at rest
def _fernet(app: Any) -> MultiFernet:
    if not available(app):
        raise MfaError(NO_KEY)
    return keyring.fernet(app.state.settings.encryption_key)


def _secret_of(app: Any, user: User) -> bytes:
    try:
        return totp.from_base32(_fernet(app).decrypt(str(user.mfa_secret).encode()).decode())
    except (InvalidToken, ValueError):
        raise MfaError("The stored authenticator secret cannot be read with the current ENCRYPTION_KEY.") from None


# ------------------------------------------------------------------ enrolment
@dataclass(frozen=True)
class Enrolment:
    """What the set-up page shows: the secret as text (grouped) and as a QR code."""

    secret_text: str
    qr_data_uri: str
    uri: str


def begin_enrolment(request: Any, user: User, issuer: str) -> Enrolment:
    """A new pending secret for ``user`` (or the one already pending and still fresh), kept encrypted in the
    session only. Nothing is written to the account."""
    secret = enrolment_secret(request, user)
    if secret is None:
        secret = totp.new_secret()
        token = _fernet(request.app).encrypt(json.dumps({"uid": user.id, "s": totp.to_base32(secret)}).encode())
        request.session[ENROL_KEY] = token.decode()
    uri = totp.provisioning_uri(issuer, user.email, secret)
    return Enrolment(totp.grouped(totp.to_base32(secret)), totp.qr_data_uri(uri), uri)


def enrolment_secret(request: Any, user: User) -> bytes | None:
    """The pending secret for this user when it is still within ENROL_SECONDS, else None."""
    token = request.session.get(ENROL_KEY)
    if not isinstance(token, str) or not available(request.app):
        return None
    try:
        data = json.loads(_fernet(request.app).decrypt(token.encode(), ttl=ENROL_SECONDS))
        if data.get("uid") != user.id:
            return None
        return totp.from_base32(str(data.get("s")))
    except (InvalidToken, ValueError, AttributeError, TypeError):
        return None


def confirm_enrolment(db: Session, request: Any, user: User, code: str, now: float | None = None) -> list[str]:
    """Store the pending secret once a code from it is right. Returns the new recovery codes (shown once).
    Raises MfaError. Audited; flushes."""
    secret = enrolment_secret(request, user)
    if secret is None:
        raise MfaError("The set-up took too long or was started elsewhere. Scan the new code and try again.")
    step = totp.verify(secret, code, now if now is not None else time.time(), None)
    if step is None:
        raise MfaError("That code is not right. Enter the code your authenticator app shows now.")
    user.mfa_secret = _fernet(request.app).encrypt(totp.to_base32(secret).encode()).decode()
    user.mfa_enabled_at = utcnow()
    user.mfa_counter = (user.mfa_counter or 0) + 1
    user.mfa_last_step = step
    user.mfa_failures = 0
    request.session.pop(ENROL_KEY, None)
    codes = new_recovery_codes(db, user)
    audit.record(db, user.email, "mfa_setup", "user", user.id, "Set up an authenticator app")
    db.flush()
    return codes


# ------------------------------------------------------------------ recovery codes
def _random(length: int) -> str:
    return "".join(secrets.choice(_B32) for _ in range(length))


def format_code(index: str, secret: str) -> str:
    return f"{index}-{secret[:5]}-{secret[5:]}"


def parse_recovery(code: str) -> tuple[str, str] | None:
    """(index, secret) from a recovery code as typed (case, spaces and dashes ignored), else None."""
    cleaned = "".join((code or "").upper().replace("-", "").split())
    if len(cleaned) != INDEX_LENGTH + SECRET_LENGTH or any(c not in _B32 for c in cleaned):
        return None
    return cleaned[:INDEX_LENGTH], cleaned[INDEX_LENGTH:]


def new_recovery_codes(db: Session, user: User) -> list[str]:
    """Replace the account's recovery codes with RECOVERY_CODES new ones. Returns them as text (shown once);
    only each secret's scrypt hash is stored (about 50 bits each, so a password hashing scheme)."""
    db.query(UserRecoveryCode).filter(UserRecoveryCode.user_id == user.id).delete(synchronize_session=False)
    indexes: set[str] = set()
    while len(indexes) < RECOVERY_CODES:
        indexes.add(_random(INDEX_LENGTH))
    codes = []
    now = utcnow()
    for index in sorted(indexes):
        secret = _random(SECRET_LENGTH)
        db.add(UserRecoveryCode(user_id=user.id, code_index=index, code_hash=security.hash_password(secret),
                                created_at=now))
        codes.append(format_code(index, secret))
    db.flush()
    return codes


def remaining_codes(db: Session, user: User) -> int:
    return (db.query(func.count(UserRecoveryCode.id))
            .filter(UserRecoveryCode.user_id == user.id, UserRecoveryCode.used_at.is_(None)).scalar() or 0)


def make_new_codes(db: Session, app: Any, user: User, code: str, now: float | None = None) -> list[str]:
    """New recovery codes after a current code (or a recovery code). Raises MfaError. Audited; commits."""
    result = check(db, app, user, code, now)
    if not result.ok:
        raise MfaError(result.message)
    db.refresh(user)
    codes = new_recovery_codes(db, user)
    audit.record(db, user.email, "mfa_codes", "user", user.id, "Made new recovery codes")
    db.commit()
    return codes


# ------------------------------------------------------------------ checking a code
@dataclass(frozen=True)
class CheckResult:
    ok: bool
    method: str = ""      # "app" or "recovery"
    message: str = ""


def _count_failure(db: Session, user_id: int) -> None:
    """One statement: the five-failure, 15-minute lock and the consecutive wrong-code count."""
    now = utcnow()
    from datetime import timedelta

    failures = func.coalesce(SignInAccount.failed_logins, 0) + 1
    locks = failures >= security.LOCKOUT_THRESHOLD
    counted = db.execute(update(SignInAccount).where(SignInAccount.person_id == user_id).values(
        failed_logins=case((locks, 0), else_=failures),
        locked_until=case((locks, now + timedelta(minutes=security.LOCKOUT_MINUTES)),
                          else_=SignInAccount.locked_until),
        mfa_failures=func.coalesce(SignInAccount.mfa_failures, 0) + 1,
    ).returning(SignInAccount.failed_logins)).scalar()
    if counted == 0:  # locked by this failure (#492)
        from app.platform.services import security_events

        security_events.record(db, "account_locked", family=security_events.SIGN_IN, reason="too many wrong codes",
                               entity_type="user", entity_id=user_id,
                               summary=f"Account locked for {security.LOCKOUT_MINUTES} minutes after wrong sign-in codes")
    db.commit()


def check(db: Session, app: Any, user: User, code: str, now: float | None = None) -> CheckResult:
    """Check a code from the app or a recovery code for ``user``. Counts failures and commits, so the count
    survives whatever the caller does next."""
    now_ts = now if now is not None else time.time()
    row = (db.query(User.id, SignInAccount.mfa_secret, SignInAccount.mfa_enabled_at, SignInAccount.mfa_last_step,
                    SignInAccount.mfa_failures, SignInAccount.locked_until, User.is_active)
           .outerjoin(SignInAccount, SignInAccount.person_id == User.id)
           .filter(User.id == user.id).one_or_none())
    db.commit()  # nothing written yet: hand the connection back before any hash runs
    if row is None or not row.is_active or row.mfa_secret is None or row.mfa_enabled_at is None:
        return CheckResult(False, "", INVALID)
    if (row.mfa_failures or 0) >= MAX_FAILURES:
        return CheckResult(False, "", LOCKED)
    if row.locked_until is not None and row.locked_until > utcnow():
        security.verify_password(code or "x", None)  # the same work as a wrong code
        return CheckResult(False, "", INVALID)
    person_id = user.id
    # After 3.19.1: codes sent together share the account's remaining tries, as passwords do.
    if not security.reserve_attempt(db, person_id, most_wrong_codes=MAX_FAILURES):
        security.verify_password(code or "x", None)
        return CheckResult(False, "", INVALID)
    reserved = True
    try:
        result = _check_reserved(db, app, user, row, code, now_ts)
        if result is None:
            security.release_attempt(db, person_id)
            reserved = False
            _count_failure(db, person_id)  # commits the count and the release together
            return CheckResult(False, "", INVALID)
        return result
    finally:
        if reserved:
            security.release_attempt(db, person_id)
            db.commit()


def _check_reserved(db: Session, app: Any, user: User, row: Any, code: str, now_ts: float) -> CheckResult | None:
    """The check itself, with a try reserved. None for a wrong code (the caller counts it)."""
    try:
        secret = totp.from_base32(_fernet(app).decrypt(str(row.mfa_secret).encode()).decode())
    except (InvalidToken, ValueError, MfaError):
        return CheckResult(False, "", "The stored authenticator secret cannot be read. Ask an administrator.")

    if totp.looks_like_code(code):
        step = totp.verify(secret, code, now_ts, row.mfa_last_step)
        if step is not None:
            moved = cast(CursorResult[Any], db.execute(update(SignInAccount).where(
                SignInAccount.person_id == user.id,
                or_(SignInAccount.mfa_last_step.is_(None), SignInAccount.mfa_last_step < step),
            ).values(mfa_last_step=step, mfa_failures=0, failed_logins=0, locked_until=None)))
            if moved.rowcount == 1:
                db.commit()
                return CheckResult(True, "app")
            db.rollback()  # another request took this step first: a code works once
    else:
        parsed = parse_recovery(code)
        if parsed is not None:
            index, secret_part = parsed
            stored = (db.query(UserRecoveryCode.id, UserRecoveryCode.code_hash)
                      .filter(UserRecoveryCode.user_id == user.id, UserRecoveryCode.code_index == index,
                              UserRecoveryCode.used_at.is_(None)).one_or_none())
            db.commit()
            if security.verify_password(secret_part, stored.code_hash if stored is not None else None):
                assert stored is not None
                used = cast(CursorResult[Any], db.execute(update(UserRecoveryCode).where(
                    UserRecoveryCode.id == stored.id, UserRecoveryCode.used_at.is_(None),
                ).values(used_at=utcnow())))
                if used.rowcount == 1:
                    db.execute(update(SignInAccount).where(SignInAccount.person_id == user.id).values(
                        mfa_failures=0, failed_logins=0, locked_until=None))
                    db.commit()
                    return CheckResult(True, "recovery")
                db.rollback()
    return None


# ------------------------------------------------------------------ removing
def remove(db: Session, user: User, actor: str, reason: str) -> bool:
    """Remove the account's app and recovery codes; every other session ends (the stamp). False when it had
    none. Audited; flushes."""
    if not has_app(user):
        return False
    user.mfa_secret = None
    user.mfa_enabled_at = None
    user.mfa_last_step = None
    user.mfa_failures = 0
    user.mfa_counter = (user.mfa_counter or 0) + 1
    db.query(UserRecoveryCode).filter(UserRecoveryCode.user_id == user.id).delete(synchronize_session=False)
    audit.record(db, actor, "mfa_remove", "user", user.id, f"Removed the authenticator app of {user.email}: {reason}"[:500])
    db.flush()
    return True


def unlock(user: User) -> bool:
    """Clear the wrong-code lock (Admin, Users, Unlock). True when there was a count to clear."""
    if not user.mfa_failures:
        return False
    user.mfa_failures = 0
    return True


# ------------------------------------------------------------------ notices
def notify(db: Session, encryption_key: str, user: User, event: str, branding: Any) -> bool:
    """Email the person what happened, when email is set up. Never raises; True when the send was accepted."""
    try:
        if not mail.load(db).ready:
            return False
        result = mail.send(db, encryption_key, TEMPLATE_KEY, user.email,
                           {"name": user.display_name or user.email, "event": event,
                            "when": utcnow().strftime("%d %b %Y %H:%M UTC")}, branding, "local-mfa")
        return result.ok
    except Exception:  # noqa: BLE001 - a notice must never block the action it reports
        log.warning("authenticator notice email failed", exc_info=True)
        return False


def removed_event(by_admin: str | None) -> str:
    if by_admin:
        return f"The authenticator app on your account was removed by an administrator ({by_admin})."
    return "The authenticator app on your account was removed."
