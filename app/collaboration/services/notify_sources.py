"""Who the notification sources tell (#268; docs/NOTES-NOTIFY-SPEC.md calls 11 to 13, 20 and Task X4).

The sources (email alerts, coverage gaps, connector and Microsoft 365 imports, check-outs, problem report replies and
What's new) call ``notifications.emit`` through these helpers. Nothing here sends email: the existing alert emails keep
their own path and the notification is in addition (``mailer=None``). A person is notified only for an email that was
accepted for their own address, and never for the person who did the thing.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import SignInAccount, User
from app.collaboration.services import notifications


def user_by_address(db: Session, address: str) -> User | None:
    """The active person whose register address this is (an alert went to it), else None."""
    if not address or not address.strip():
        return None
    return (db.query(User).filter(func.lower(User.email) == address.strip().lower(), User.is_active.is_(True))
            .order_by(User.id).first())


def user_by_actor(db: Session, actor: str) -> User | None:
    """The person named by the audit actor (an email address), or None for a job or system name such as \"cli\"."""
    if not actor or "@" not in actor:
        return None
    return db.query(User).filter(func.lower(User.email) == actor.strip().lower()).order_by(User.id).first()


def admin_ids(db: Session, *, company_id: int | None = None) -> list[int]:
    """Every active Admin, by id."""
    rows = (db.query(User.id).join(SignInAccount, SignInAccount.person_id == User.id)
            .filter(SignInAccount.role == "admin", User.is_active.is_(True)).order_by(User.id))
    if company_id is not None:
        rows = rows.filter(User.company_id == company_id)
    return [uid for (uid,) in rows]


def connector_failure(db: Session, actor: str, now: datetime | None = None, *, company_id: int | None = None) -> list:
    """A connector sync or Microsoft 365 import failed: every active Admin except the person who ran it (call 13)."""
    return notifications.emit(db, admin_ids(db, company_id=company_id), "connector_failure", "failed", None, user_by_actor(db, actor), now=now,
                              queue_emails=True)


def import_finished(db: Session, ok: bool, actor: str) -> None:
    """A Microsoft 365 import has finished (#268, Task X4). A failure tells the Admins; an applied import checks the
    service desk sends once, inside the caller's transaction (call 20)."""
    if ok:
        from app.collaboration.services import service_desk

        service_desk.check_after_sync(db)
    else:
        connector_failure(db, actor)
