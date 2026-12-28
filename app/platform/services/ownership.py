"""Who owns the register: an Owner hands it over, or someone with shell access replaces a lost Owner (#1005).

An Owner is an Admin with ``is_owner`` set (docs/TAG-ACCESS-SPEC.md design call 15). Both ways here work in Core, with no
commercial package. Each takes the lock that guards every change to Admins, then reads the accounts again, so two changes
at once cannot leave the register with no Owner. Nothing here commits.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.models import SignInAccount, User
from app.platform.services import audit, local_mfa, mail, password_reset, sso
from app.platform.services.lock_ids import ADMIN_CHANGE_LOCK_ID
from app.security import hash_password, password_problems


class OwnershipError(ValueError):
    """A change refused; the message is for the page or the terminal. ``field`` names the form field at fault."""

    def __init__(self, message: str, field: str = "") -> None:
        super().__init__(message)
        self.field = field


def _lock(db: Session) -> None:
    """Wait for any other change to Admins, then forget what was read before it."""
    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": ADMIN_CHANGE_LOCK_ID})
    db.expire_all()


def is_owner(user: User) -> bool:
    return bool(user.is_active and user.role == "admin" and user.is_owner)


def can_sign_in(policy: sso.SignInPolicy, user: User) -> bool:
    """The account has a way in that the sign-in settings allow today."""
    by_password = bool(user.password_hash) and sso.password_allowed(policy, user)
    by_microsoft = bool(user.entra_object_id) and sso.entra_session_allowed(policy, user)
    return bool(user.is_active) and (by_password or by_microsoft)


def candidates(db: Session, policy: sso.SignInPolicy) -> list[User]:
    """The Admins ownership can go to, in any company (an Owner administers them all): active, able to sign in and not
    already an Owner."""
    admins = (db.query(User).join(SignInAccount, SignInAccount.person_id == User.id)
              .filter(SignInAccount.role == "admin", SignInAccount.is_owner.is_(False))
              .order_by(func.lower(User.display_name), User.id).all())
    return [person for person in admins if can_sign_in(policy, person)]


def transfer(db: Session, actor: User, target_id: int | None, confirm_email: str, stay: bool,
             policy: sso.SignInPolicy) -> User:
    """Make another Admin an Owner. ``actor`` becomes an Admin unless they ``stay``. Returns the new Owner."""
    from app.register.services import tags

    _lock(db)
    if not is_owner(actor):
        raise OwnershipError("Only an Owner can transfer ownership.")
    target = next((person for person in candidates(db, policy) if person.id == target_id), None)
    if target is None:
        raise OwnershipError("Choose an Admin from the list.", "owner_id")
    if (confirm_email or "").strip().casefold() != target.email.casefold():
        raise OwnershipError("Type the new Owner's email address exactly as shown in the list.", "confirm_email")
    tags.apply_owner(db, target, True, actor.email)
    if not stay:
        tags.apply_owner(db, actor, False, actor.email)
    return target


@dataclass
class Recovered:
    email: str
    created: bool
    notes: list[str] = field(default_factory=list)


def recover(db: Session, email: str, *, password: str | None, name: str, keep_owners: bool, policy: sso.SignInPolicy,
            minimum: int, actor: str = "cli") -> Recovered:
    """Make ``email`` an Owner who can sign in, whatever state the register's Owners are in, creating the account when there
    is none. Only the command line calls this: whoever can run it already holds the database."""
    from app.register.services import tags

    clean = mail.valid_address(email).lower()
    if not clean:
        raise OwnershipError("give a plain email address, such as it@example.org")
    if password is not None:
        problems = password_problems(password, minimum)
        if problems:
            raise OwnershipError("the password was refused: " + " ".join(problems))
    _lock(db)
    user = db.query(User).filter(func.lower(User.email) == clean).one_or_none()
    done = Recovered(clean, created=user is None)
    if user is None:
        if password is None:
            raise OwnershipError("no account has that email address; add --set-password to create one")
        user = User(email=clean, display_name=" ".join(name.split())[:200] or clean.split("@")[0], role="admin",
                    is_active=True)
        db.add(user)
        db.flush()
        audit.record(db, actor, "create", "user", user.id, f"Created the Admin {clean} from the command line")
    else:
        if not user.is_active:
            raise OwnershipError("that account is switched off; choose another email address")
        if user.role != "admin":
            old = user.role
            if user.account is None:
                user.account = SignInAccount(role="admin")
            else:
                user.role, user.custom_role_id = "admin", None
            db.flush()
            audit.record(db, actor, "update", "user", user.id, f"Made {clean} an Admin from the command line",
                         {"role": [old, "admin"]})
            done.notes.append(f"their role was {old or 'no access'} and is now Admin")
    if password is not None:
        user.password_hash = hash_password(password)
        user.failed_logins, user.locked_until = 0, None
        password_reset.cancel_open(db, user)
        if not done.created:
            audit.record(db, actor, "password_reset", "user", user.id, f"Reset password for {clean}")
        if not sso.password_allowed(policy, user):
            problem = sso.set_break_glass(db, user, True, actor, policy)
            if problem:
                raise OwnershipError(problem)
            done.notes.append("password sign-in is off, so they are marked as a break-glass admin")
    if not can_sign_in(policy, user):
        raise OwnershipError("that account has no way to sign in; add --set-password")
    tags.apply_owner(db, user, True, actor)
    if not keep_owners:
        others = (db.query(User).join(SignInAccount, SignInAccount.person_id == User.id)
                  .filter(SignInAccount.is_owner.is_(True), User.id != user.id).order_by(User.id).all())
        for other in others:
            tags.apply_owner(db, other, False, actor)
            done.notes.append(f"{other.email} is no longer an Owner; they are still an Admin")
    if user.mfa_enabled_at is not None and (user.mfa_failures or 0) >= local_mfa.MAX_FAILURES:
        done.notes.append(f"their authenticator app is locked after too many wrong codes; run mfa-reset {clean}")
    elif user.mfa_enabled_at is not None:
        done.notes.append(f"they need their authenticator app to sign in; if it is lost, run mfa-reset {clean}")
    db.flush()
    return done
