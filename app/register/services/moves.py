"""Moving an asset between locations and people (3.13.0, #206 Asset transfer between users and locations;
docs/LIFECYCLE-SPEC.md "Moves"). Part of the register, not a module.

Rules:

- One Move action: to a location, to a person (the asset's assigned user), or both, with a reason and a date (default
  today, never in the future). "Clear the person" leaves the asset unassigned.
- Without transit the location and person change at once and one ``AssetMove`` row with status "done" records it.
- With "Send in transit" (only when ``constants.STAGE_TRANSITIONS`` allows In transit from the asset's stage) the
  asset's stage becomes In transit, the stage it left is saved in ``stage_before`` and the move stays "in_transit".
  Location and person change when someone confirms receipt: an editor, or the person it is going to. Receipt returns
  the asset to ``stage_before``, or to In stock when the map does not allow that. At most one move in transit per
  asset (a partial unique index; the service says so in words first). Receipt is refused for any other move.
- A checked-out device cannot be reassigned to someone else (or left with no one) until it is returned; a move to
  another location is fine. The rule is checked when the move is made and again at receipt.
- The names of the places and people are copied onto the row, so it reads correctly after a rename or removal.
- Every change is audited. Functions flush and never commit; the caller commits.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.collaboration.services import checkouts, notifications
from app.ids import parse_id
from app.models import Asset, AssetMove, Location, User, utcnow
from app.platform.services import audit, permissions
from app.register.services import assets as asset_service, lifecycle

MAX_REASON = 300


class MoveError(Exception):
    """A move that is not allowed; the message is safe to show. ``field`` names the form field it is about."""

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "on", "true", "yes"}


def _is_editor(actor: User) -> bool:
    from app.platform.services.permissions import user_can

    return bool(actor.is_active) and user_can(actor, "assets", "edit")


def person_name(user: User | None) -> str:
    return ((user.display_name or user.email) if user is not None else "")[:200]


def _location_name(location: Location | None) -> str:
    return (location.name if location is not None else "")[:200]


# ------------------------------------------------------------------ reading
def in_transit(db: Session, asset_id: int) -> AssetMove | None:
    return (db.query(AssetMove).filter(AssetMove.asset_id == asset_id, AssetMove.status == "in_transit").one_or_none())


def history(db: Session, asset_id: int, limit: int = 50) -> list[AssetMove]:
    """The asset's moves, newest first."""
    return (db.query(AssetMove).filter(AssetMove.asset_id == asset_id)
            .order_by(AssetMove.created_at.desc(), AssetMove.id.desc()).limit(limit).all())


@dataclass(frozen=True)
class Listing:
    rows: list[AssetMove]
    transit_count: int
    all_count: int


REPORT_LIMIT = 2000


def listing(db: Session, state: str = "") -> Listing:
    """Moves for the list page, newest first; ``state`` "transit" keeps those still in transit."""
    from sqlalchemy import func

    query = db.query(AssetMove).options(joinedload(AssetMove.asset))
    if state == "transit":
        query = query.filter(AssetMove.status == "in_transit")
    rows = query.order_by(AssetMove.status != "in_transit", AssetMove.created_at.desc(), AssetMove.id.desc()).limit(REPORT_LIMIT).all()
    transit, total = db.query(func.count(AssetMove.id).filter(AssetMove.status == "in_transit"), func.count(AssetMove.id)).one()
    return Listing(rows, transit, total)


def can_transit(asset: Asset, db: Session | None = None) -> bool:
    """Whether the asset may be sent in transit now: the map allows it and it is not already in transit."""
    return asset.lifecycle_stage != "in_transit" and lifecycle.transition_error(asset.lifecycle_stage, "in_transit") is None


def awaiting_receipt(db: Session, user: User, page: int):
    """Only show the destination person their own pending deliveries."""
    return (db.query(AssetMove).join(AssetMove.asset).options(joinedload(AssetMove.asset))
            .filter(AssetMove.to_user_id == user.id, AssetMove.status == "in_transit",
                    Asset.company_id == user.company_id, Asset.lifecycle_stage == "in_transit",
                    Asset.merged_into_asset_id.is_(None))
            .order_by(AssetMove.created_at, AssetMove.id).offset((page - 1) * 25).limit(26).all())


def can_confirm(db: Session, user: User, move: AssetMove) -> bool:
    return move.status == "in_transit" and bool(user.is_active) and (_is_editor(user) or move.to_user_id == user.id)


def _destination_issues(db: Session, asset: Asset, move_row: AssetMove) -> tuple[bool, bool]:
    """Return ``(recipient_blocked, location_blocked)`` for an in-transit move (#1069)."""
    recipient_blocked = False
    if move_row.to_user_id is not None:
        eligible = db.scalar(select(User.id).where(User.id == move_row.to_user_id, User.is_active.is_(True),
                                                   User.company_id == asset.company_id))
        recipient_blocked = not bool(eligible)
    elif move_row.to_user_name:
        recipient_blocked = True
    location_blocked = bool(move_row.to_location_id is None and move_row.to_location_name)
    return recipient_blocked, location_blocked


def destination_problem(db: Session, asset: Asset, move_row: AssetMove, *, can_see_people: bool = True) -> str | None:
    """Return a plain-English reason if an in-transit move's destination/recipient is no longer valid (#1069)."""
    recipient_blocked, location_blocked = _destination_issues(db, asset, move_row)
    if recipient_blocked:
        return ("The intended recipient is no longer available."
                if can_see_people else "The destination is no longer available.")
    if location_blocked:
        return "The destination location has been deleted."
    return None


def card_context(db: Session, asset: Asset, user: User | None) -> dict[str, Any]:
    """What the asset page's Moves card shows."""
    current = in_transit(db, asset.id)
    editor = user is not None and _is_editor(user)
    can_see_people = user is not None and permissions.can(db, user, "people")
    recipient_blocked, location_blocked = (
        _destination_issues(db, asset, current) if current is not None else (False, False)
    )
    blocked = destination_problem(db, asset, current, can_see_people=can_see_people) if current is not None else None
    recovery = None
    if current is not None and editor and blocked is not None and user is not None:
        candidate = form_context(db, asset, user)
        # Only offer recovery override when the editor can actually resolve the blocked field(s)
        can_fix_recipient = (not recipient_blocked) or bool(candidate["people"])
        can_fix_location = (not location_blocked) or bool(candidate["locations"])
        if can_fix_recipient and can_fix_location and (candidate["locations"] or candidate["people"]):
            recovery = candidate
    return {
        "open": current,
        "history": [m for m in history(db, asset.id) if current is None or m.id != current.id],
        "can_move": editor and asset.lifecycle_stage != "disposed",
        "can_confirm": current is not None and user is not None and can_confirm(db, user, current),
        "can_cancel": current is not None and editor,
        "destination_problem": blocked,
        "recovery": recovery,
        "can_transit": can_transit(asset) and current is None,
    }


def form_context(db: Session, asset: Asset, actor: User) -> dict[str, Any]:
    hidden = set(asset_service.hidden_fields(asset.category, db))
    return {
        "locations": db.query(Location).order_by(Location.name).all() if "location_id" not in hidden else [],
        "people": (db.query(User).filter(User.is_active.is_(True), User.company_id == asset.company_id)
                   .order_by(User.display_name, User.email).all()
                   if "assigned_user_id" not in hidden and permissions.can(db, actor, "people") else []),
        "can_transit": can_transit(asset),
        "open": checkouts.open_checkout(db, asset.id),
    }


# ------------------------------------------------------------------ changing
def _check_person_rule(db: Session, asset: Asset, new_user_id: int | None) -> None:
    """A checked-out device stays with the person it is checked out to until it is returned."""
    loan = checkouts.open_checkout(db, asset.id)
    if loan is None or new_user_id == loan.user_id:
        return
    if new_user_id is None:
        raise MoveError(f"{asset.asset_tag} is checked out to {loan.recipient_name}, so its person cannot be cleared "
                        "until it is returned.", "to_user_id")
    raise MoveError(f"{asset.asset_tag} is checked out to {loan.recipient_name}, so it cannot be given to someone else "
                    "until it is returned. A move to another location is fine.", "to_user_id")


def move(db: Session, asset: Asset, actor: User, form: dict[str, Any], now: datetime | None = None) -> AssetMove:
    """Move the asset. Form keys: ``to_location_id``, ``to_user_id``, ``clear_user``, ``reason``, ``moved_on``,
    ``send_in_transit``."""
    now = now or utcnow()
    if not _is_editor(actor):
        raise MoveError("Only editors and admins can move an asset.")
    # Serialise the stage check and creation of a move with disposal and receipt.
    asset = db.scalar(select(Asset).where(Asset.id == asset.id).with_for_update()
                      .execution_options(populate_existing=True))
    if asset is None:
        raise MoveError("The asset is no longer available.")
    if asset.lifecycle_stage == "disposed":
        raise MoveError(f"{asset.asset_tag} is disposed, so it cannot be moved.")
    if in_transit(db, asset.id) is not None:
        raise MoveError(f"{asset.asset_tag} is already in transit. Confirm its receipt before moving it again.")
    hidden = set(asset_service.hidden_fields(asset.category, db))
    reason = " ".join(str(form.get("reason") or "").split())
    if len(reason) > MAX_REASON:
        raise MoveError(f"The reason must be at most {MAX_REASON} characters.", "reason")
    raw_day = str(form.get("moved_on") or "").strip()
    try:
        moved_on = date.fromisoformat(raw_day) if raw_day else now.date()
    except ValueError:
        raise MoveError("The date must be in YYYY-MM-DD format.", "moved_on") from None
    if moved_on > now.date():
        raise MoveError("The date cannot be in the future.", "moved_on")
    to_location = None
    raw_location = str(form.get("to_location_id") or "").strip()
    if raw_location:
        loc_id = parse_id(raw_location)
        to_location = db.get(Location, loc_id) if loc_id is not None else None
        if to_location is None:
            raise MoveError("Choose a location from the list.", "to_location_id")
        if "location_id" in hidden:
            raise MoveError("This kind of asset has no location.", "to_location_id")
    to_user = None
    raw_user = str(form.get("to_user_id") or "").strip()
    clear_user = _flag(form.get("clear_user"))
    if (raw_user or clear_user) and not permissions.can(db, actor, "people"):
        raise MoveError("People access is required to change the assigned person.")
    if raw_user:
        uid = parse_id(raw_user)
        to_user = db.get(User, uid) if uid is not None else None
        if to_user is None or not to_user.is_active or to_user.company_id != asset.company_id:
            raise MoveError("Choose an active person from the list.", "to_user_id")
        if "assigned_user_id" in hidden:
            raise MoveError("This kind of asset is not assigned to a person.", "to_user_id")
        clear_user = False
    if to_location is None and to_user is None and not clear_user:
        raise MoveError("Choose where it is going: a location, a person, or both.", "to_location_id")
    final_user_id = to_user.id if to_user is not None else (None if clear_user else asset.assigned_user_id)
    final_location_id = to_location.id if to_location is not None else asset.location_id
    if final_user_id == asset.assigned_user_id and final_location_id == asset.location_id:
        raise MoveError(f"{asset.asset_tag} is already there. Nothing would change.", "to_location_id")
    if final_user_id != asset.assigned_user_id:
        _check_person_rule(db, asset, final_user_id)
    transit = _flag(form.get("send_in_transit"))
    if transit:
        problem = lifecycle.transition_error(asset.lifecycle_stage, "in_transit")
        if problem or asset.lifecycle_stage == "in_transit":
            raise MoveError(problem or f"{asset.asset_tag} is already In transit.", "send_in_transit")
    final_user = db.get(User, final_user_id) if final_user_id is not None else None
    final_location = db.get(Location, final_location_id) if final_location_id is not None else None
    old_user, old_location = asset.assigned_user, asset.location
    row = AssetMove(asset_id=asset.id, from_location_id=asset.location_id, to_location_id=final_location_id,
                    from_location_name=_location_name(old_location), to_location_name=_location_name(final_location),
                    from_user_id=asset.assigned_user_id, to_user_id=final_user_id,
                    from_user_name=person_name(old_user), to_user_name=person_name(final_user),
                    reason=reason, moved_on=moved_on, moved_by=actor.email[:254], created_at=now,
                    status="in_transit" if transit else "done", stage_before=asset.lifecycle_stage if transit else None)
    db.add(row)
    old_stage = asset.lifecycle_stage
    if transit:
        with lifecycle.stage_context(db, actor.email, reason or f"Sent to {row.to_location_name or row.to_user_name}"):
            asset.lifecycle_stage = "in_transit"
            db.flush()
    else:
        asset.location_id, asset.assigned_user_id = final_location_id, final_user_id
    audit.record(db, actor.email, "move", "asset", asset.id, _summary(asset, row, transit),
                 _changes(row, old_stage, asset.lifecycle_stage, transit))
    db.flush()
    if transit and to_user is not None:
        notifications.emit(db, [to_user.id], "checkout", "in_transit", actor=actor, now=now, queue_emails=True)
    return row


def _summary(asset: Asset, row: AssetMove, transit: bool) -> str:
    parts = []
    if row.from_location_id != row.to_location_id:
        parts.append(f"location {row.from_location_name or 'none'} to {row.to_location_name or 'none'}")
    if row.from_user_id != row.to_user_id:
        parts.append(f"person {row.from_user_name or 'none'} to {row.to_user_name or 'none'}")
    return f"{'Sent in transit' if transit else 'Moved'} {asset.asset_tag}: " + "; ".join(parts)


def _changes(row: AssetMove, old_stage: str, new_stage: str, transit: bool) -> dict[str, list[Any]]:
    changes: dict[str, list[Any]] = {}
    if not transit:
        if row.from_location_id != row.to_location_id:
            changes["location_id"] = [row.from_location_id, row.to_location_id]
        if row.from_user_id != row.to_user_id:
            changes["assigned_user_id"] = [row.from_user_id, row.to_user_id]
    else:
        changes["lifecycle_stage"] = [old_stage, new_stage]
    return changes


def _restore_stage(db: Session, asset: Asset, move_row: AssetMove, actor: User, reason: str) -> str | None:
    """Return ``asset`` from ``in_transit`` back to ``stage_before`` (or ``in_stock``). Returns new stage or None."""
    if asset.lifecycle_stage != "in_transit":
        return None
    back = move_row.stage_before or "in_stock"
    if lifecycle.transition_error("in_transit", back) is not None or back == "in_transit":
        back = "in_stock"
    with lifecycle.stage_context(db, actor.email, reason):
        asset.lifecycle_stage = back
        db.flush()
    return back


def confirm_receipt(db: Session, move_row: AssetMove, actor: User, now: datetime | None = None,
                    override: dict[str, Any] | None = None) -> AssetMove:
    """Confirm that an in-transit move arrived: apply the location and person, return the stage, record who and when.

    When ``override`` is supplied by an Editor/Admin (``to_location_id``, ``to_user_id``, ``clear_user``) for a move
    whose original recipient was deactivated or destination location deleted (#1069), completes receipt cleanly to the
    replacement destination instead of deadlocking in transit.
    """
    now = now or utcnow()
    # Follow the merge lock order. Reload both records even if the route has already read them.
    asset = db.scalar(select(Asset).where(Asset.id == move_row.asset_id).with_for_update()
                      .execution_options(populate_existing=True))
    current = db.scalar(select(AssetMove).where(AssetMove.id == move_row.id).with_for_update()
                        .execution_options(populate_existing=True))
    if asset is None or current is None or current.asset_id != asset.id or actor.company_id != asset.company_id:
        raise MoveError("The move is no longer available.")
    if current.status != "in_transit":
        raise MoveError("This move is not in transit, so there is nothing to receive.")
    if not can_confirm(db, actor, current):
        raise MoveError("Only an editor, or the person it is going to, can confirm receipt.")
    if (asset.lifecycle_stage != "in_transit" or asset.merged_into_asset_id is not None
            or asset.assigned_user_id != current.from_user_id or asset.location_id != current.from_location_id):
        raise MoveError("The stage, person or location changed during transit. Ask an editor to review the move.")

    target_location_id = current.to_location_id
    target_location_name = current.to_location_name
    target_user_id = current.to_user_id
    target_user_name = current.to_user_name
    reassigned = False

    raw_loc = str((override or {}).get("to_location_id") or "").strip()
    raw_user = str((override or {}).get("to_user_id") or "").strip()
    clear_user = _flag((override or {}).get("clear_user"))
    if raw_loc or raw_user or clear_user:
        if not _is_editor(actor):
            raise MoveError("Only an editor or administrator can change the destination of an in-transit move.")
        from app.collaboration.services import records

        if not records.can_write(db, actor, "asset", asset.id):
            raise MoveError("You do not have permission to edit this asset.")
        hidden = set(asset_service.hidden_fields(asset.category, db))
        if raw_loc:
            if "location_id" in hidden:
                raise MoveError("This kind of asset has no location.", "to_location_id")
            loc_id = parse_id(raw_loc)
            loc = db.get(Location, loc_id) if loc_id is not None else None
            if loc is None:
                raise MoveError("Choose a valid destination location.", "to_location_id")
            target_location_id, target_location_name = loc.id, _location_name(loc)
            reassigned = True
        if raw_user or clear_user:
            if not permissions.can(db, actor, "people"):
                raise MoveError("People access is required to change the assigned person.", "to_user_id")
            if "assigned_user_id" in hidden:
                raise MoveError("This kind of asset is not assigned to a person.", "to_user_id")
            if raw_user:
                uid = parse_id(raw_user)
                new_user = db.get(User, uid) if uid is not None else None
                if new_user is None or not new_user.is_active or new_user.company_id != asset.company_id:
                    raise MoveError("Choose an active person from the list.", "to_user_id")
                target_user_id, target_user_name = new_user.id, person_name(new_user)
            else:
                target_user_id, target_user_name = None, ""
            reassigned = True

    if target_user_id is not None:
        eligible = db.scalar(select(User.id).where(User.id == target_user_id, User.is_active.is_(True),
                                                   User.company_id == asset.company_id).with_for_update(read=True))
        if not eligible:
            raise MoveError("The intended recipient is no longer available.")
    elif target_user_name:
        raise MoveError("The intended recipient is no longer available.")
    if target_location_id is None and target_location_name:
        raise MoveError("The destination is no longer available.")
    if target_user_id != asset.assigned_user_id:
        _check_person_rule(db, asset, target_user_id)

    old_stage, old_location, old_user = asset.lifecycle_stage, asset.location_id, asset.assigned_user_id
    asset.location_id, asset.assigned_user_id = target_location_id, target_user_id
    if reassigned:
        current.to_location_id, current.to_location_name = target_location_id, target_location_name
        current.to_user_id, current.to_user_name = target_user_id, target_user_name
    current.status, current.received_by, current.received_at = "received", actor.email[:254], now
    changes: dict[str, list[Any]] = {}
    if old_location != asset.location_id:
        changes["location_id"] = [old_location, asset.location_id]
    if old_user != asset.assigned_user_id:
        changes["assigned_user_id"] = [old_user, asset.assigned_user_id]
    back = _restore_stage(db, asset, current, actor, "Received")
    if back is not None:
        changes["lifecycle_stage"] = [old_stage, back]
    summary = (f"Confirmed receipt of {asset.asset_tag} with updated destination"
               if reassigned else f"Confirmed receipt of {asset.asset_tag}")
    audit.record(db, actor.email, "receive", "asset", asset.id, summary, changes)
    db.flush()
    return current


def cancel_in_transit(db: Session, move_row: AssetMove, actor: User, reason: str = "",
                      now: datetime | None = None) -> AssetMove:
    """Cancel an in-transit move (Editor/Admin only, #1069): restore the pre-transit stage, keep the original
    location and assigned person intact, close the open move row cleanly, and record an audit event."""
    now = now or utcnow()
    if not _is_editor(actor):
        raise MoveError("Only editors and admins can cancel an in-transit move.")
    asset = db.scalar(select(Asset).where(Asset.id == move_row.asset_id).with_for_update()
                      .execution_options(populate_existing=True))
    current = db.scalar(select(AssetMove).where(AssetMove.id == move_row.id).with_for_update()
                        .execution_options(populate_existing=True))
    if asset is None or current is None or current.asset_id != asset.id or actor.company_id != asset.company_id:
        raise MoveError("The move is no longer available.")
    from app.collaboration.services import records

    if not records.can_write(db, actor, "asset", asset.id):
        raise MoveError("You do not have permission to edit this asset.")
    if current.status != "in_transit":
        raise MoveError("This move is not in transit, so it cannot be cancelled.")
    if asset.merged_into_asset_id is not None:
        raise MoveError("A merged asset's move cannot be cancelled.")

    clean_reason = " ".join(str(reason or "").split())
    if len(clean_reason) > MAX_REASON:
        raise MoveError(f"The reason must be at most {MAX_REASON} characters.", "reason")

    old_stage = asset.lifecycle_stage
    intended_loc = current.to_location_name or ""
    intended_user = current.to_user_name or ""
    # Restore stage and keep pre-transit location/person untouched (they were never changed on send_in_transit).
    back = _restore_stage(db, asset, current, actor, clean_reason or "Cancelled in-transit move")
    current.status = "done"
    current.to_location_id = current.from_location_id
    current.to_location_name = current.from_location_name
    current.to_user_id = current.from_user_id
    current.to_user_name = current.from_user_name
    current.received_by = actor.email[:254]
    current.received_at = now
    note = f"Cancelled: {clean_reason}" if clean_reason else "Cancelled in-transit move"
    if current.reason:
        note = f"{note} (was: {current.reason})"
    current.reason = note[:MAX_REASON]

    changes: dict[str, list[Any]] = {}
    if back is not None and back != old_stage:
        changes["lifecycle_stage"] = [old_stage, back]
    if intended_loc and intended_loc != current.from_location_name:
        changes["cancelled_to_location"] = [intended_loc, None]
    if intended_user and intended_user != current.from_user_name:
        changes["cancelled_to_user"] = [intended_user, None]
    summary = f"Cancelled in-transit move of {asset.asset_tag}"
    if clean_reason:
        summary = f"{summary}: {clean_reason}"
    audit.record(db, actor.email, "move_cancel", "asset", asset.id, summary[:500], changes)
    db.flush()
    return current
