"""Laptop check-out and return (2.10.0, FINAL): who received a device, when it came back, and acceptance.

Rules (26 and 27 Nov 2026; smaller points are design calls in docs/CHECKOUT-SPEC.md):
- A dated record of who received a device and when it came back, as evidence for ISO/IEC 27002 control 5.11
  (return of assets). 3.13.0 (#202 Loaner asset management, docs/LIFECYCLE-SPEC.md "Loans") reverses the 26 Nov 2026
  "no expected return date" decision: a check-out may carry an optional expected return date (not before the
  check-out date; an editor can move it while the loan is open), a reminder ``reminder_days`` before it and an
  overdue notice after it, each sent once (``run_reminders``, the ``loan-reminders`` job), and the return records
  the device's condition (``constants.RETURN_CONDITIONS``, optional).
- Editors and admins check a device out to an active person and record its return. An asset has
  at most one open check-out. A retired, disposed or lost asset cannot be checked out; it can still
  be returned. Checking out makes the recipient the asset's assigned user; the return clears that
  when it is still the recipient. The return date can be earlier than now (a late entry) but not
  before the check-out or in the future.
- Optionally the recipient accepts the device, and the organisation's terms and conditions when
  any are set, in the app. One text for the organisation, versioned: each acceptance records the
  version accepted. Only the recipient may accept, only while the check-out is open, once. People
  who sign in with a password can accept as well as people who use Microsoft sign-in; the record
  says which (``accepted_via``, from the session).
- Every change is audited. Functions flush and never commit; the caller commits.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from app import constants
from app.models import Asset, AssetCheckout, CheckoutTerms, User, utcnow
from app.platform.services import app_settings, audit, permissions
from app.platform.services.form_errors import FieldError
from app.collaboration.services import notifications  # #268: the recipient is told of a check-out

MAX_NOTES = 1000
MAX_TERMS = 20_000
SETTINGS_KEY = "checkout"
DEFAULT_REMINDER_DAYS = 2  # #202: days before the expected return date the reminder goes out (0 is the day itself)
MAX_REMINDER_DAYS = 30
DUE_SOON_DAYS = 7  # the "Due soon" filter on the Check-outs report
MAX_LOAN_DAYS = 3650  # an expected return date further out than this is a typing slip
VIA_LABELS = {"password": "Signed in with a password", "entra": "Signed in with Microsoft"}


class CheckoutError(Exception):
    """A check-out action that is not allowed; the message is safe to show."""


def _clean(value: Any, limit: int, label: str) -> str:
    text_value = " ".join(str(value or "").split())
    if len(text_value) > limit:
        raise CheckoutError(f"{label} must be at most {limit} characters.")
    return text_value


def _is_editor(user: User) -> bool:
    # 2.47.0: through app/platform/services/permissions.py, so a custom role with assets edit counts and none ever raises.
    from app.platform.services.permissions import user_can

    return bool(user.is_active) and user_can(user, "assets", "edit")


# ------------------------------------------------------------------ settings and terms
def require_acceptance_default(db: Session) -> bool:
    """Whether the check-out form ticks "Ask the recipient to accept" by default (off unless an admin turns it on)."""
    raw = app_settings.get(db, SETTINGS_KEY, {}) or {}
    return isinstance(raw, dict) and raw.get("acceptance_default") is True


def reminder_days(db: Session) -> int:
    """How many days before the expected return date the reminder is sent (an admin setting; default 2)."""
    raw = app_settings.get(db, SETTINGS_KEY, {}) or {}
    value = raw.get("reminder_days") if isinstance(raw, dict) else None
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_REMINDER_DAYS:
        return value
    return DEFAULT_REMINDER_DAYS


def current_terms(db: Session) -> CheckoutTerms | None:
    """The terms in force (the newest version), or None when none were ever set or the newest is blank."""
    row = db.query(CheckoutTerms).order_by(CheckoutTerms.id.desc()).first()
    return row if row is not None and row.text.strip() else None


def save_settings(db: Session, form: dict[str, Any], actor: str) -> list[str]:
    """Store the terms text (a new version when it changed; blank removes them) and the acceptance default.

    Form keys: ``terms`` (multi-line text), ``acceptance_default`` (a ticked box).
    """
    terms = str(form.get("terms") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(terms) > MAX_TERMS:
        return [FieldError(f"The terms and conditions must be at most {MAX_TERMS} characters.", "terms")]
    if "\x00" in terms:
        return [FieldError("The terms and conditions contain a character that cannot be stored.", "terms")]
    default = str(form.get("acceptance_default") or "").strip().lower() in {"1", "on", "true", "yes"}
    days = reminder_days(db)  # a form without the field keeps the saved value
    if "reminder_days" in form:
        raw_days = str(form.get("reminder_days") or "").strip()
        if not raw_days:
            days = DEFAULT_REMINDER_DAYS
        elif raw_days.isdigit() and int(raw_days) <= MAX_REMINDER_DAYS:
            days = int(raw_days)
        else:
            return [FieldError(f"Days before the return date must be a whole number from 0 to {MAX_REMINDER_DAYS}.",
                               "reminder_days")]
    app_settings.set(db, SETTINGS_KEY, {"acceptance_default": default, "reminder_days": days}, actor,
                     "Changed the check-out settings")
    newest = db.query(CheckoutTerms).order_by(CheckoutTerms.id.desc()).first()
    if (newest.text if newest else "") != terms:
        row = CheckoutTerms(text=terms, created_by=actor[:254])
        db.add(row)
        db.flush()
        audit.record(db, actor, "update", "settings", None,
                     f"{'Changed' if terms else 'Removed'} the device terms and conditions (version {row.id})",
                     {"terms_sha256": [None, hashlib.sha256(terms.encode()).hexdigest()]})
    db.flush()
    return []


# ------------------------------------------------------------------ reading
def open_checkout(db: Session, asset_id: int, *, for_update: bool = False) -> AssetCheckout | None:
    query = db.query(AssetCheckout).filter(AssetCheckout.asset_id == asset_id, AssetCheckout.returned_at.is_(None))
    if for_update:
        # PostgreSQL rechecks the open condition after waiting for any competing return.
        return query.with_for_update().populate_existing().one_or_none()
    return query.options(joinedload(AssetCheckout.terms)).one_or_none()


def history(db: Session, asset_id: int, limit: int = 100) -> list[AssetCheckout]:
    """The asset's check-outs, newest first."""
    return (db.query(AssetCheckout).filter(AssetCheckout.asset_id == asset_id)
            .order_by(AssetCheckout.checked_out_at.desc(), AssetCheckout.id.desc()).limit(limit).all())


def awaiting_acceptance(db: Session, user: User, *, ids=None) -> list[AssetCheckout]:
    """Open check-outs to ``user`` that ask for acceptance and are not yet accepted, with their assets."""
    return (db.query(AssetCheckout).options(joinedload(AssetCheckout.asset))
            .filter(AssetCheckout.asset_id.in_(ids) if ids is not None else True)
            .filter(AssetCheckout.user_id == user.id, AssetCheckout.returned_at.is_(None),
                    AssetCheckout.acceptance_required.is_(True), AssetCheckout.accepted_at.is_(None))
            .order_by(AssetCheckout.checked_out_at).all())


def held_by(db: Session, user: User, *, ids=None) -> list[AssetCheckout]:
    """Every open check-out to ``user``, with its asset."""
    return (db.query(AssetCheckout).options(joinedload(AssetCheckout.asset))
            .filter(AssetCheckout.asset_id.in_(ids) if ids is not None else True)
            .filter(AssetCheckout.user_id == user.id, AssetCheckout.returned_at.is_(None))
            .order_by(AssetCheckout.checked_out_at).all())


@dataclass(frozen=True)
class Listing:
    rows: list[AssetCheckout]
    open_count: int
    returned_count: int
    awaiting_count: int
    overdue_count: int = 0
    due_soon_count: int = 0


REPORT_LIMIT = 50  # rows on the report page; the CSV download has no limit (it is the 5.11 evidence)


def days_overdue(row: AssetCheckout, today: date) -> int | None:
    """Whole days an open loan is past its expected return date; None when it is not overdue or has no date."""
    if row.returned_at is not None or row.expected_return_date is None or row.expected_return_date >= today:
        return None
    return (today - row.expected_return_date).days


def listing(db: Session, state: str = "", limit: int | None = REPORT_LIMIT, today: date | None = None, *,
            offset: int = 0, scope=None, clause=True) -> Listing:
    """Every check-out, newest first, for the report: ``state`` "open", "returned", "awaiting", "overdue", "due_soon"
    or "" (all).

    Overdue: open with an expected return date before today (longest overdue first). Due soon: open and due from
    today to ``DUE_SOON_DAYS`` days on (soonest first). A few statements whatever the number of rows. ``limit`` caps
    the rows for the page; ``None`` returns every row (the CSV).
    """
    today = today or utcnow().date()
    soon = today + timedelta(days=DUE_SOON_DAYS)
    is_open = AssetCheckout.returned_at.is_(None)
    overdue_clause = and_(is_open, AssetCheckout.expected_return_date < today)
    soon_clause = and_(is_open, AssetCheckout.expected_return_date >= today, AssetCheckout.expected_return_date <= soon)
    query = db.query(AssetCheckout).options(joinedload(AssetCheckout.asset))
    if scope is not None:
        query = scope.restrict("asset", query.join(AssetCheckout.asset))
    query = query.filter(clause)
    if state == "overdue":
        query = query.filter(overdue_clause)
    elif state == "due_soon":
        query = query.filter(soon_clause)
    elif state == "open":
        query = query.filter(AssetCheckout.returned_at.is_(None))
    elif state == "returned":
        query = query.filter(AssetCheckout.returned_at.isnot(None))
    elif state == "awaiting":
        query = query.filter(AssetCheckout.returned_at.is_(None), AssetCheckout.acceptance_required.is_(True),
                             AssetCheckout.accepted_at.is_(None))
    if state == "overdue":
        query = query.order_by(AssetCheckout.expected_return_date, AssetCheckout.id)
    elif state == "due_soon":
        query = query.order_by(AssetCheckout.expected_return_date, AssetCheckout.id)
    else:
        query = query.order_by(AssetCheckout.checked_out_at.desc(), AssetCheckout.id.desc())
    rows = (query.offset(offset).limit(limit) if limit is not None else query).all()
    totals = db.query(
        func.count(AssetCheckout.id).filter(AssetCheckout.returned_at.is_(None)),
        func.count(AssetCheckout.id).filter(AssetCheckout.returned_at.isnot(None)),
        func.count(AssetCheckout.id).filter(AssetCheckout.returned_at.is_(None), AssetCheckout.acceptance_required.is_(True),
                                            AssetCheckout.accepted_at.is_(None)),
        func.count(AssetCheckout.id).filter(overdue_clause),
        func.count(AssetCheckout.id).filter(soon_clause),
    )
    if scope is not None:
        totals = scope.restrict("asset", totals.join(AssetCheckout.asset))
    open_count, returned_count, awaiting, overdue, due_soon = totals.filter(clause).one()
    return Listing(rows, open_count, returned_count, awaiting, overdue, due_soon)


# ------------------------------------------------------------------ changing
def _parse_when(value: Any, label: str, now: datetime) -> datetime:
    """A date (YYYY-MM-DD) as noon on that day, today meaning now; blank is now. Never in the future.

    Noon, not midnight, so that a return recorded for the same day as its check-out still sorts after it.
    """
    raw = str(value or "").strip()
    if not raw:
        return now
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        raise CheckoutError(f"{label} must be a date in YYYY-MM-DD format.") from None
    if day > now.date():
        raise CheckoutError(f"{label} cannot be in the future.")
    return now if day == now.date() else datetime.combine(day, time(12, 0))


def _parse_expected(value: Any, earliest: date) -> date | None:
    """The expected return date: blank is none; not before ``earliest`` (the check-out day), not absurdly far out."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        raise CheckoutError("The expected return date must be a date in YYYY-MM-DD format.") from None
    if day < earliest:
        raise CheckoutError("The expected return date cannot be before the check-out date.")
    if day > earliest + timedelta(days=MAX_LOAN_DAYS):
        raise CheckoutError("The expected return date is too far away. Check the year.")
    return day


def check_out(db: Session, asset: Asset, recipient: User | None, actor: User, form: dict[str, Any],
              now: datetime | None = None) -> AssetCheckout:
    """Record that ``recipient`` received the device. Form keys: ``checked_out_on``, ``expected_return_on`` (optional),
    ``notes``, ``ask_acceptance``."""
    now = now or utcnow()
    if not _is_editor(actor):
        raise CheckoutError("Only editors and admins can check a device out.")
    # #854: the form offers people only to someone who may view them, so the save asks for the same, before anything
    # about the recipient is looked at or said.
    if not permissions.can(db, actor, "people", "view"):
        raise CheckoutError("People access is required to check a device out.")
    # A retirement locks the asset too (#849), so the stage read here is the one this loan is recorded against.
    db.refresh(asset, ["lifecycle_stage", "assigned_user_id"], with_for_update=True)
    if asset.lifecycle_stage in constants.INACTIVE_STAGES:
        raise CheckoutError(f"{asset.asset_tag} is {asset.lifecycle_stage.replace('_', ' ')}, so it cannot be checked out.")
    if recipient is not None and recipient.company_id != asset.company_id:
        recipient = None  # #851: someone in another company is answered as no one
    if recipient is None or not recipient.is_active:
        raise CheckoutError("Choose an active person to receive the device.")
    if open_checkout(db, asset.id) is not None:
        raise CheckoutError(f"{asset.asset_tag} is already checked out. Record its return first.")
    when = _parse_when(form.get("checked_out_on"), "The check-out date", now)
    notes = _clean(form.get("notes"), MAX_NOTES, "Notes")
    expected = _parse_expected(form.get("expected_return_on"), when.date())
    ask = str(form.get("ask_acceptance") or "").strip().lower() in {"1", "on", "true", "yes"}
    row = AssetCheckout(asset_id=asset.id, user_id=recipient.id, recipient_email=recipient.email[:254],
                        recipient_name=(recipient.display_name or recipient.email)[:200], checked_out_at=when,
                        checked_out_by=actor.email[:254], notes=notes, acceptance_required=ask, return_notes="",
                        expected_return_date=expected)
    db.add(row)
    old_assigned = asset.assigned_user_id
    asset.assigned_user_id = recipient.id
    db.flush()
    audit.record(db, actor.email, "checkout", "asset", asset.id,
                 f"Checked {asset.asset_tag} out to {recipient.email}" + (" (acceptance requested)" if ask else "")
                 + (f", due back {expected.isoformat()}" if expected else ""),
                 {"assigned_user_id": [old_assigned, recipient.id], "checked_out_at": [None, when.isoformat()],
                  "expected_return_date": [None, expected.isoformat() if expected else None]})
    db.flush()
    # #268 (call 13, Task X4): the person it was checked out to is told, unless they did it themselves. Staff see it
    # because the device is now assigned to them (notifications._staff_owns).
    notifications.emit(db, [recipient.id], "checkout", "due", ("asset", asset.id), actor, now=now,
                       queue_emails=True)
    return row


def record_return(db: Session, asset: Asset, actor: User, form: dict[str, Any], now: datetime | None = None) -> AssetCheckout:
    """Record that the device came back. Form keys: ``returned_on``, ``return_notes``, ``return_condition`` (optional,
    one of ``constants.RETURN_CONDITIONS``)."""
    now = now or utcnow()
    if not _is_editor(actor):
        raise CheckoutError("Only editors and admins can record a return.")
    row = open_checkout(db, asset.id, for_update=True)
    if row is None:
        raise CheckoutError(f"{asset.asset_tag} is not checked out.")
    condition = str(form.get("return_condition") or "").strip()
    if condition and condition not in constants.RETURN_CONDITIONS:
        raise CheckoutError("Choose the condition from the list, or leave it blank.")
    when = _parse_when(form.get("returned_on"), "The return date", now)
    if when < row.checked_out_at:
        if when.date() == row.checked_out_at.date():
            when = row.checked_out_at
        else:
            raise CheckoutError("The return date cannot be before the check-out date.")
    row.return_notes = _clean(form.get("return_notes"), MAX_NOTES, "Return notes")
    row.returned_at, row.returned_by = when, actor.email[:254]
    row.return_condition = condition or None
    changes: dict[str, list[Any]] = {"returned_at": [None, when.isoformat()]}
    if condition:
        changes["return_condition"] = [None, condition]
    # The route loaded the asset before locking the loan. Preserve any newer assignment.
    if db.is_modified(asset, include_collections=False):
        db.flush()  # Keep a reassignment made in this transaction too.
    db.refresh(asset, ["assigned_user_id"], with_for_update=True)
    if row.user_id is not None and asset.assigned_user_id == row.user_id:
        asset.assigned_user_id = None
        changes["assigned_user_id"] = [row.user_id, None]
    audit.record(db, actor.email, "return", "asset", asset.id,
                 f"Recorded the return of {asset.asset_tag} from {row.recipient_email}", changes)
    db.flush()
    return row


def set_expected_return(db: Session, asset: Asset, actor: User, value: Any) -> AssetCheckout:
    """Change (or clear, with a blank) the expected return date of the asset's open loan. Editors only. A date moved
    later asks for the reminder and the overdue notice again."""
    if not _is_editor(actor):
        raise CheckoutError("Only editors and admins can change the expected return date.")
    row = open_checkout(db, asset.id)
    if row is None:
        raise CheckoutError(f"{asset.asset_tag} is not checked out.")
    new = _parse_expected(value, row.checked_out_at.date())
    old = row.expected_return_date
    if new == old:
        return row
    if new is not None and (old is None or new > old):
        row.reminder_sent_at = None
        row.overdue_notified_at = None
    row.expected_return_date = new
    audit.record(db, actor.email, "update", "asset", asset.id,
                 f"Changed the expected return date of {asset.asset_tag} to {new.isoformat() if new else 'none'}",
                 {"expected_return_date": [old.isoformat() if old else None, new.isoformat() if new else None]})
    db.flush()
    return row


@dataclass(frozen=True)
class ReminderResult:
    reminders: int
    overdue: int


def run_reminders(db: Session, now: datetime | None = None) -> ReminderResult:
    """Send the reminder (``reminder_days`` before the expected return date, or on the day) and the overdue notice
    (after it), each once per loan, to the recipient and to the person who checked the device out. Flushes; the caller
    commits. Rows are locked while they are handled, so two runs never send twice."""
    from app.collaboration.services import notifications

    now = now or utcnow()
    today = now.date()
    window = today + timedelta(days=reminder_days(db))
    rows = (db.query(AssetCheckout).options(selectinload(AssetCheckout.asset))
            .filter(AssetCheckout.returned_at.is_(None), AssetCheckout.expected_return_date.isnot(None),
                    or_(and_(AssetCheckout.expected_return_date < today, AssetCheckout.overdue_notified_at.is_(None)),
                        and_(AssetCheckout.expected_return_date >= today, AssetCheckout.expected_return_date <= window,
                             AssetCheckout.reminder_sent_at.is_(None))))
            .order_by(AssetCheckout.id).with_for_update(skip_locked=True, of=AssetCheckout).all())
    emails = {r.checked_out_by.lower() for r in rows}
    senders = {u.email.lower(): u.id for u in db.query(User).filter(func.lower(User.email).in_(emails))} if emails else {}
    reminders = overdue = 0
    for row in rows:
        ids = [i for i in (row.user_id, senders.get(row.checked_out_by.lower())) if i is not None]
        if row.expected_return_date < today:
            event = "return_overdue"
            row.overdue_notified_at = now
            overdue += 1
        else:
            event = "return_due"
            row.reminder_sent_at = now
            reminders += 1
        notifications.emit(db, ids, "checkout", event, ("asset", row.asset_id), None, now=now, queue_emails=True)
    db.flush()
    return ReminderResult(reminders, overdue)


def accept(db: Session, checkout_id: int, user: User, via: str | None, now: datetime | None = None,
           shown_terms_id: str | None = None) -> AssetCheckout:
    """The recipient accepts the device and the terms in force. ``via`` is the session's sign-in method.

    ``shown_terms_id`` is the terms version the page showed ("" for none); the route always passes it.
    If an admin saved new terms while the page was open, the acceptance is refused (2.12.0 review
    fix), so a record never says someone accepted wording they were not shown.
    """
    now = now or utcnow()
    # Serialise with returns and other acceptances, even when the session cached the open loan.
    row = db.get(AssetCheckout, checkout_id, with_for_update=True, populate_existing=True)
    if row is None or row.user_id != user.id or not user.is_active:
        raise CheckoutError("This device was not checked out to you.")
    if row.returned_at is not None:
        raise CheckoutError("This device has been returned, so there is nothing to accept.")
    if not row.acceptance_required:
        raise CheckoutError("This check-out does not ask for acceptance.")
    if row.accepted_at is not None:
        raise CheckoutError("You have already accepted this device.")
    if via not in VIA_LABELS:
        raise CheckoutError("Sign in again, then accept the device.")
    terms = current_terms(db)
    if shown_terms_id is not None and str(shown_terms_id).strip() != (str(terms.id) if terms else ""):
        raise CheckoutError("The terms and conditions changed while the page was open. Read them again, then accept.")
    row.accepted_at, row.accepted_via, row.terms_id = now, via, terms.id if terms else None
    asset = db.get(Asset, row.asset_id)
    audit.record(db, user.email, "accept", "asset", row.asset_id,
                 f"{user.email} accepted {asset.asset_tag if asset else 'a device'}"
                 + (f" and the terms and conditions (version {terms.id})" if terms else "")
                 + f" ({VIA_LABELS[via].lower()})")
    db.flush()
    return row


def recipients(db: Session, asset: Asset) -> list[User]:
    """Active people of the asset's company, by name, for the check-out form."""
    return (db.query(User).filter(User.is_active.is_(True), User.company_id == asset.company_id)
            .order_by(User.display_name, User.email).all())

