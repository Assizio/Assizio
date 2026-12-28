"""API token lifecycle (3.13.0, #540; docs/WRITE-TOKENS-SPEC.md "Expiry and service accounts"): create, rotate, revoke,
note an expiry, and warn the Admins before one.

Every function flushes and audits but leaves the commit to the caller.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.models import (
    SCOPES, ApiToken, ServiceAccount, SignInAccount, User, clean_scopes, expiry_from, issue_token, utcnow,
)
from app.platform.services import audit

WARN_DAYS = (14, 3)  # a token is warned about once as it comes inside each of these many days
ACTOR = "system"


def read_form(form: dict) -> tuple[str, list[str], dict, dict]:
    """(name, permissions, expiry choice, what to show again) from the token form; ValueError says what is wrong.

    The expiry choice is ``{"lifetime_days": ..., "on": ...}`` for ``create``; the dates are checked there, so a forged
    lifetime over 365 days is refused with a message and nothing is made. The last item keeps the ticks and choices
    for the page to show again."""
    name = str(form.get("name") or "").strip()
    ticked = [scope for scope in SCOPES if form.get(f"scope_{scope}")]
    expiry = {"lifetime_days": (form.get("lifetime") or "").strip() or None, "on": (form.get("expires_on") or "").strip()}
    kept = {"name": name, "lifetime": expiry["lifetime_days"] or "", "expires_on": expiry["on"],
            **{f"scope_{scope}": "on" for scope in ticked}}
    if not name:
        raise FormProblem("Name is required.", kept)
    if len(name) > 200:
        raise FormProblem("Name must be at most 200 characters.", kept)
    try:
        scopes = clean_scopes(ticked)
        expiry_from(expiry["lifetime_days"], expiry["on"])
    except ValueError as exc:
        raise FormProblem(str(exc), kept) from None
    return name, scopes, expiry, kept


class FormProblem(ValueError):
    def __init__(self, message: str, kept: dict) -> None:
        super().__init__(message)
        self.kept = kept


def owner_label(row: ApiToken) -> str:
    return f"service account {row.service_account.name}" if row.service_account is not None else row.owner_name


def create(db: Session, actor: User, name: str, scopes, lifetime_days=None, on=None,
           service_account: ServiceAccount | None = None):
    """A new token (person's, or the service account's); the audit row says who made it and when it ends."""
    expires = expiry_from(lifetime_days, on)
    row, plaintext = issue_token(db, name, actor, scopes, expires_at=expires, service_account=service_account)
    owner = f" for service account {service_account.name}" if service_account else ""
    audit.record(db, actor.email, "create", "api_token", row.id,
                 f"Created API token {row.name}{owner} with permissions: {', '.join(row.scopes)}"[:500],
                 {"expires_at": [None, expires.isoformat()]})
    return row, plaintext


def revoke(db: Session, actor: User, row: ApiToken) -> None:
    row.is_active = False
    audit.record(db, actor.email, "revoke", "api_token", row.id, f"Revoked API token {row.name}")


def rotate(db: Session, actor: User, row: ApiToken):
    """A new token with the old one's name, permissions and owner, a fresh lifetime of the old token's length (at
    least 30 days, at most 365), and the old one revoked. Returns (new row, plaintext)."""
    length = max(30, min(365, round((row.expires_at - row.created_at).total_seconds() / 86400)))
    new, plaintext = issue_token(db, row.name, actor if row.service_account_id else row.creator, row.scopes,
                                 lifetime_days=length, service_account=row.service_account)
    row.is_active = False
    audit.record(db, actor.email, "rotate", "api_token", new.id,
                 f"Rotated API token {row.name}: replaced token {row.id}, which is revoked; expires "
                 f"{new.expires_at:%d %b %Y}")
    return new, plaintext


def note_expired(db: Session, row: ApiToken, now: datetime | None = None) -> bool:
    """Write the one "expire" audit row for a token past its end (when it is first refused or swept). True when written."""
    now = now or utcnow()
    if row.expiry_recorded_at is not None or not row.is_expired(now):
        return False
    row.expiry_recorded_at = now
    audit.record(db, ACTOR, "expire", "api_token", row.id,
                 f"API token {row.name} expired on {row.expires_at:%d %b %Y}")
    return True


def sweep(db: Session, now: datetime | None = None) -> int:
    """Audit every active token that has expired and has not been noted yet. Returns how many."""
    now = now or utcnow()
    rows = db.query(ApiToken).filter(ApiToken.is_active.is_(True), ApiToken.expires_at <= now,
                                     ApiToken.expiry_recorded_at.is_(None)).all()
    return sum(1 for row in rows if note_expired(db, row, now))


def warn_admins(db: Session, now: datetime | None = None) -> int:
    """Tell the Admins (a notification, and an email when their choice says so) about each token that has come inside
    one of WARN_DAYS, once per token per threshold. Returns the notifications written."""
    from app.collaboration.services import notifications

    now = now or utcnow()
    admins = [uid for (uid,) in (db.query(User.id).join(SignInAccount, SignInAccount.person_id == User.id)
                                 .filter(SignInAccount.role == "admin", User.is_active.is_(True)).order_by(User.id))]
    made = 0
    rows = (db.query(ApiToken).filter(ApiToken.is_active.is_(True), ApiToken.expires_at > now).order_by(ApiToken.id).all())
    for row in rows:
        left = row.days_left(now)
        due = [d for d in WARN_DAYS if left <= d and (row.warned_days is None or d < row.warned_days)]
        if not due:
            continue
        row.warned_days = min(due)
        made += len(notifications.emit(db, admins, "token_expiry", "expiring", None, None, now=now, queue_emails=True))
        audit.record(db, ACTOR, "expiry_warning", "api_token", row.id,
                     f"Told the Admins that API token {row.name} expires on {row.expires_at:%d %b %Y}")
    return made


def run_daily(db: Session, now: datetime | None = None) -> tuple[int, int]:
    """The daily check: note expired tokens, then warn about those about to expire. Returns (expired noted, warned)."""
    now = now or utcnow()
    return sweep(db, now), warn_admins(db, now)
