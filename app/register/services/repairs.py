"""Repairs and RMAs (3.13.0, #205 Repair and RMA management; docs/LIFECYCLE-SPEC.md "Repairs").

Rules:

- Opening a repair moves the asset to In repair along ``constants.STAGE_TRANSITIONS`` (refused when the map does not
  allow it) and records who and why through ``lifecycle.stage_context``. An asset has at most one open repair (a
  partial unique index in the database; the service says so in words first).
- Data check before a device leaves (a safety rule): when the asset's category stores data (it shows the disposal
  media fields, the ones ``constants._MEDIA_DISPOSAL`` names), a repair with a "sent on" date, whether given when it
  is opened or added later, needs a data check (``constants.REPAIR_DATA_CHECKS``: wiped, encrypted, storage removed,
  not needed). Who recorded it and when are kept with the repair.
- Closing needs an outcome (``constants.REPAIR_OUTCOMES``; the database requires an outcome exactly when a repair is
  closed). Repaired offers In use or In stock (default In use when the asset has an assigned person, else In stock);
  replaced and unrepairable offer Pending disposal or Retired. The person chooses among the stages the map allows.
  The stage changes only when the asset is still In repair.
- Every change is audited. Functions flush and never commit; the caller commits.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app import constants
from app.models import Asset, AssetRepair, Supplier, User, utcnow
from app.platform.services import audit, money
from app.register.services import assets as asset_service, lifecycle

MAX_FAULT = 1000
MAX_NOTES = 2000
MAX_NAME = 200
MAX_RMA = 120


class RepairError(Exception):
    """A repair action that is not allowed; the message is safe to show. ``field`` names the form field it is about."""

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "on", "true", "yes"}


def _text(value: Any, limit: int, label: str, field: str, multiline: bool = False) -> str:
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    out = raw if multiline else " ".join(raw.split())
    if len(out) > limit:
        raise RepairError(f"{label} must be at most {limit} characters.", field)
    if "\x00" in out:
        raise RepairError(f"{label} contains a character that cannot be stored.", field)
    return out


def _day(value: Any, label: str, field: str, today: date) -> date | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        raise RepairError(f"{label} must be a date in YYYY-MM-DD format.", field) from None
    if day > today:
        raise RepairError(f"{label} cannot be in the future.", field)
    return day


def stores_data(db: Session, asset: Asset) -> bool:
    """Whether the asset's category stores data: it shows the disposal media fields (a laptop does; software does not)."""
    hidden = asset_service.hidden_fields(asset.category, db)
    return not set(constants._MEDIA_DISPOSAL) <= set(hidden)


# ------------------------------------------------------------------ reading
def open_repair(db: Session, asset_id: int) -> AssetRepair | None:
    return (db.query(AssetRepair).options(joinedload(AssetRepair.supplier))
            .filter(AssetRepair.asset_id == asset_id, AssetRepair.closed_at.is_(None)).one_or_none())


def history(db: Session, asset_id: int, limit: int = 50) -> list[AssetRepair]:
    """The asset's repairs, newest first."""
    return (db.query(AssetRepair).options(joinedload(AssetRepair.supplier)).filter(AssetRepair.asset_id == asset_id)
            .order_by(AssetRepair.opened_at.desc(), AssetRepair.id.desc()).limit(limit).all())


def days_out(repair: AssetRepair, today: date) -> int:
    """Whole days since the device was sent (or the repair opened), to its return (or today)."""
    start = repair.sent_on or repair.opened_at.date()
    end = repair.returned_on or (repair.closed_at.date() if repair.closed_at else today)
    return max(0, (end - start).days)


@dataclass(frozen=True)
class Listing:
    rows: list[AssetRepair]
    open_count: int
    closed_count: int


REPORT_LIMIT = 2000


def listing(db: Session, state: str = "") -> Listing:
    """Repairs for the list page, open ones first (longest out first), then closed (newest first).
    ``state`` is "open", "closed" or "" (both)."""
    query = db.query(AssetRepair).options(joinedload(AssetRepair.asset), joinedload(AssetRepair.supplier))
    if state == "open":
        query = query.filter(AssetRepair.closed_at.is_(None))
    elif state == "closed":
        query = query.filter(AssetRepair.closed_at.isnot(None))
    rows = (query.order_by(AssetRepair.closed_at.isnot(None), func.coalesce(AssetRepair.sent_on, func.date(AssetRepair.opened_at)),
                           AssetRepair.id.desc()).limit(REPORT_LIMIT).all())
    open_count, closed_count = db.query(
        func.count(AssetRepair.id).filter(AssetRepair.closed_at.is_(None)),
        func.count(AssetRepair.id).filter(AssetRepair.closed_at.isnot(None))).one()
    return Listing(rows, open_count, closed_count)


def close_choices(asset: Asset, outcome: str) -> tuple[str, ...]:
    """The stages the asset may go to when its repair closes with ``outcome``; none unless it is still In repair."""
    if asset.lifecycle_stage != "in_repair":
        return ()
    wanted = ("in_use", "in_stock") if outcome == "repaired" else ("pending_disposal", "retired")
    return tuple(s for s in wanted if lifecycle.transition_error("in_repair", s) is None)


def default_next_stage(asset: Asset, outcome: str) -> str | None:
    choices = close_choices(asset, outcome)
    if not choices:
        return None
    if outcome == "repaired":
        preferred = "in_use" if asset.assigned_user_id else "in_stock"
    else:
        preferred = "pending_disposal"
    return preferred if preferred in choices else choices[0]


def card_context(db: Session, asset: Asset) -> dict[str, Any]:
    """What the asset page's Repairs card shows (one dict, so the page route adds one key)."""
    current = open_repair(db, asset.id)
    suppliers = db.query(Supplier).order_by(Supplier.name).limit(500).all()
    return {
        "open": current,
        "history": [r for r in history(db, asset.id) if current is None or r.id != current.id],
        "stores_data": stores_data(db, asset),
        "can_open": current is None,
        "open_blocked": lifecycle.transition_error(asset.lifecycle_stage, "in_repair"),
        "suppliers": suppliers,
        "data_checks": constants.REPAIR_DATA_CHECKS,
        "outcomes": constants.REPAIR_OUTCOMES,
        "close_choices": {o: close_choices(asset, o) for o in constants.REPAIR_OUTCOMES},
        "close_defaults": {o: default_next_stage(asset, o) for o in constants.REPAIR_OUTCOMES},
    }


# ------------------------------------------------------------------ changing
def _fields(db: Session, form: dict[str, Any], today: date) -> dict[str, Any]:
    """Read and check the fields an open or an update form carries."""
    fault = _text(form.get("fault"), MAX_FAULT, "The fault", "fault", multiline=True)
    supplier_id = None
    raw_supplier = str(form.get("supplier_id") or "").strip()
    if raw_supplier:
        supplier = db.get(Supplier, int(raw_supplier)) if raw_supplier.isdigit() else None
        if supplier is None:
            raise RepairError("Choose a supplier from the list, or leave it blank.", "supplier_id")
        supplier_id = supplier.id
    cost, problem = money.parse_money(form.get("cost"), "The cost")
    if problem:
        raise RepairError(problem, "cost")
    currency = str(form.get("currency") or "").strip().upper() or "GBP"
    if len(currency) != 3 or not currency.isalpha():
        raise RepairError("The currency must be a three-letter code such as GBP.", "currency")
    sent_on = _day(form.get("sent_on"), "The sent-on date", "sent_on", today)
    returned_on = _day(form.get("returned_on"), "The returned-on date", "returned_on", today)
    if sent_on and returned_on and returned_on < sent_on:
        raise RepairError("The returned-on date cannot be before the sent-on date.", "returned_on")
    data_check = str(form.get("data_check") or "").strip()
    if data_check and data_check not in constants.REPAIR_DATA_CHECKS:
        raise RepairError("Choose what was done to the data from the list.", "data_check")
    return {
        "fault": fault,
        "repaired_by": _text(form.get("repaired_by"), MAX_NAME, "Repaired by", "repaired_by"),
        "supplier_id": supplier_id,
        "rma_reference": _text(form.get("rma_reference"), MAX_RMA, "The RMA reference", "rma_reference") or None,
        "sent_on": sent_on, "returned_on": returned_on, "cost": cost, "currency": currency,
        "warranty_claim": _flag(form.get("warranty_claim")),
        "notes": _text(form.get("notes"), MAX_NOTES, "Notes", "notes", multiline=True),
        "data_check": data_check or None,
    }


def _require_data_check(db: Session, asset: Asset, sent_on: date | None, data_check: str | None) -> None:
    if sent_on is not None and not data_check and stores_data(db, asset):
        raise RepairError(
            f"{asset.asset_tag} stores data. Before it leaves, record what was done to the data: wiped, encrypted, "
            "storage removed, or not needed.", "data_check")


def _is_editor(actor: User) -> bool:
    from app.platform.services.permissions import user_can

    return bool(actor.is_active) and user_can(actor, "assets", "edit")


def open_new(db: Session, asset: Asset, actor: User, form: dict[str, Any], now: datetime | None = None) -> AssetRepair:
    """Open a repair and move the asset to In repair. Form keys: ``fault`` (required), ``repaired_by``,
    ``supplier_id``, ``rma_reference``, ``sent_on``, ``cost``, ``currency``, ``warranty_claim``, ``data_check``,
    ``notes``."""
    now = now or utcnow()
    if not _is_editor(actor):
        raise RepairError("Only editors and admins can open a repair.")
    if open_repair(db, asset.id) is not None:
        raise RepairError(f"{asset.asset_tag} already has an open repair. Close it before opening another.")
    values = _fields(db, form, now.date())
    if not values["fault"]:
        raise RepairError("Describe the fault.", "fault")
    _require_data_check(db, asset, values["sent_on"], values["data_check"])
    problem = lifecycle.transition_error(asset.lifecycle_stage, "in_repair")
    if problem:
        raise RepairError(problem)
    data_check = values.pop("data_check")
    row = AssetRepair(asset_id=asset.id, opened_by=actor.email[:254], opened_at=now, **values)
    if data_check:
        row.data_check, row.data_checked_by, row.data_checked_at = data_check, actor.email[:254], now
    db.add(row)
    old_stage = asset.lifecycle_stage
    with lifecycle.stage_context(db, actor.email, f"Repair opened: {values['fault'][:200]}"):
        asset.lifecycle_stage = "in_repair"
        db.flush()
    audit.record(db, actor.email, "repair_open", "asset", asset.id,
                 f"Opened a repair on {asset.asset_tag}" + (f" (RMA {row.rma_reference})" if row.rma_reference else ""),
                 {"lifecycle_stage": [old_stage, "in_repair"], "fault": [None, values["fault"][:200]],
                  "data_check": [None, row.data_check]})
    db.flush()
    return row


def update(db: Session, repair: AssetRepair, actor: User, form: dict[str, Any], now: datetime | None = None) -> AssetRepair:
    """Change an open repair (same form keys as opening). A sent-on date added now needs the data check too."""
    now = now or utcnow()
    if not _is_editor(actor):
        raise RepairError("Only editors and admins can change a repair.")
    if repair.closed_at is not None:
        raise RepairError("This repair is closed, so it cannot be changed.")
    asset = repair.asset
    values = _fields(db, form, now.date())
    if not values["fault"]:
        values["fault"] = repair.fault
    new_check = values.pop("data_check") or repair.data_check
    _require_data_check(db, asset, values["sent_on"], new_check)
    changes: dict[str, list[Any]] = {}
    for key, value in values.items():
        old = getattr(repair, key)
        if old != value:
            changes[key] = [str(old) if old is not None else None, str(value) if value is not None else None]
            setattr(repair, key, value)
    if new_check != repair.data_check:
        changes["data_check"] = [repair.data_check, new_check]
        repair.data_check, repair.data_checked_by, repair.data_checked_at = new_check, actor.email[:254], now
    if changes:
        audit.record(db, actor.email, "repair_update", "asset", asset.id, f"Changed the repair of {asset.asset_tag}",
                     {k: [v[0][:200] if v[0] else v[0], v[1][:200] if v[1] else v[1]] for k, v in changes.items()})
    db.flush()
    return repair


def close(db: Session, repair: AssetRepair, actor: User, form: dict[str, Any], now: datetime | None = None) -> AssetRepair:
    """Close an open repair. Form keys: ``outcome`` (required), ``returned_on`` (blank is today), ``next_stage``."""
    now = now or utcnow()
    if not _is_editor(actor):
        raise RepairError("Only editors and admins can close a repair.")
    if repair.closed_at is not None:
        raise RepairError("This repair is already closed.")
    outcome = str(form.get("outcome") or "").strip()
    if outcome not in constants.REPAIR_OUTCOMES:
        raise RepairError("Choose the outcome: repaired, replaced or unrepairable.", "outcome")
    today = now.date()
    returned_on = _day(form.get("returned_on"), "The returned-on date", "returned_on", today) or repair.returned_on or today
    if repair.sent_on and returned_on < repair.sent_on:
        raise RepairError("The returned-on date cannot be before the sent-on date.", "returned_on")
    asset = repair.asset
    choices = close_choices(asset, outcome)
    chosen = str(form.get("next_stage") or "").strip() or default_next_stage(asset, outcome)
    if choices:
        if chosen not in choices:
            names = ", ".join(lifecycle.stage_label(s) for s in choices)
            raise RepairError(f"After a repair with this outcome the asset can go to: {names}.", "next_stage")
        problem = lifecycle.transition_error(asset.lifecycle_stage, chosen)
        if problem:
            raise RepairError(problem, "next_stage")
        if chosen in constants.INACTIVE_STAGES:
            from app.collaboration.services.checkouts import open_checkout

            # #849: a device on loan stays active until its return is recorded, as on the asset form. Locked first, as
            # a check-out does, so a loan cannot start between the check and the change.
            db.refresh(asset, ["lifecycle_stage"], with_for_update=True)
            if open_checkout(db, asset.id) is not None:
                raise RepairError("This device is on loan. Record its return before retiring it.", "next_stage")
    else:
        chosen = None
    repair.outcome, repair.returned_on = outcome, returned_on
    repair.closed_at, repair.closed_by = now, actor.email[:254]
    old_stage = asset.lifecycle_stage
    if chosen:
        with lifecycle.stage_context(db, actor.email, f"Repair closed: {constants.REPAIR_OUTCOMES[outcome].lower()}"):
            asset.lifecycle_stage = chosen
            db.flush()
    audit.record(db, actor.email, "repair_close", "asset", asset.id,
                 f"Closed the repair of {asset.asset_tag}: {constants.REPAIR_OUTCOMES[outcome].lower()}",
                 {"outcome": [None, outcome], "lifecycle_stage": [old_stage, asset.lifecycle_stage]})
    db.flush()
    return repair
