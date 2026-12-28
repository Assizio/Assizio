"""Disposal evidence, disposal batches and the Receive action (3.13.0; #204 Disposal and decommissioning workflow and
#194 Purchase order workflow; docs/LIFECYCLE-SPEC.md).

Rules:

- Disposal evidence is a reference to a document held elsewhere: a kind, a reference (required) and an optional link.
  A link must start with ``https://``; anything else is refused and never stored, so no page ever renders a
  ``javascript:`` or ``http:`` link. The register keeps no files.
- An asset can be set to Disposed only with a disposal date, a method (unless its category hides the disposal method)
  and at least one evidence item: its own, or its batch's (``disposal_problem``). The edit form, the write API, the
  assistant, the bulk stage change and closing a batch all ask the same function.
- A batch is open while assets are added (each moves to Pending disposal) and closes once: closing needs a date, a
  method and evidence on the batch or on each asset, and sets every asset to Disposed with the batch's details copied
  to it, in one transaction.
- Receive moves an asset from Ordered to In stock with who, when and the serial number.

Functions flush and audit; the caller commits (and rolls back after a ``DisposalError``).
"""
from __future__ import annotations

import re
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import constants
from app.models import Asset, DisposalBatch, DisposalEvidence, Location, today_utc, utcnow
from app.platform.services import access, audit
from app.register.services import lifecycle

REFERENCE_MAX = 300
URL_MAX = 500
BATCH_REFERENCE_MAX = 120
BATCH_TEXT_MAX = 200
NOTES_MAX = 2000
MAX_BATCH_ASSETS = 500
_BAD_URL = re.compile(r"[\s\x00-\x1f\x7f<>\"'`\\]")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DisposalError(Exception):
    """A change refused; the message is safe to show."""


# ---------------------------------------------------------------------------------------------------- evidence
def clean_url(raw: object) -> str | None:
    """The link as it is stored: blank is None; anything but a plain https link is refused."""
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) > URL_MAX:
        raise DisposalError(f"The link must be at most {URL_MAX} characters.")
    lowered = text.lower()
    if not lowered.startswith("https://") or len(text) <= len("https://") or _BAD_URL.search(text):
        raise DisposalError("The link must be a plain https:// address, or left blank.")
    host = text[len("https://"):].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not host or host.startswith((".", ":", "@")) or "@" in host:
        raise DisposalError("The link must be a plain https:// address, or left blank.")
    return "https://" + text[len("https://"):]


def own_evidence(db: Session, *, asset_id: int | None = None, batch_id: int | None = None) -> list[DisposalEvidence]:
    column = DisposalEvidence.asset_id if asset_id is not None else DisposalEvidence.batch_id
    value = asset_id if asset_id is not None else batch_id
    return list(db.scalars(select(DisposalEvidence).where(column == value)
                           .order_by(DisposalEvidence.added_at, DisposalEvidence.id)))


def evidence_for(db: Session, asset: Asset) -> list[DisposalEvidence]:
    """The asset's own evidence, then its batch's."""
    if asset.id is None:
        return []
    items = own_evidence(db, asset_id=asset.id)
    if asset.disposal_batch_id is not None:
        items += own_evidence(db, batch_id=asset.disposal_batch_id)
    return items


def evidence_count(db: Session, asset: Asset) -> int:
    """How many evidence items count for the asset (its own and its batch's)."""
    if asset.id is None:
        return 0
    with db.no_autoflush:
        total = db.scalar(select(func.count(DisposalEvidence.id)).where(DisposalEvidence.asset_id == asset.id)) or 0
        if asset.disposal_batch_id is not None:
            total += db.scalar(select(func.count(DisposalEvidence.id))
                               .where(DisposalEvidence.batch_id == asset.disposal_batch_id)) or 0
    return total


def add_evidence(db: Session, actor: str, *, asset: Asset | None = None, batch: DisposalBatch | None = None,
                 kind: object, reference: object, url: object = "") -> DisposalEvidence:
    if (asset is None) == (batch is None):
        raise ValueError("Give an asset or a batch.")
    kind = str(kind or "").strip()
    if kind not in constants.DISPOSAL_EVIDENCE_KINDS:
        raise DisposalError("Choose what kind of evidence it is.")
    ref = " ".join(str(reference or "").split())
    if not ref:
        raise DisposalError("Enter the evidence reference, for example a certificate number.")
    if len(ref) > REFERENCE_MAX:
        raise DisposalError(f"The reference must be at most {REFERENCE_MAX} characters.")
    link = clean_url(url)
    if batch is not None:
        _lock_open_batch(db, batch)
    item = DisposalEvidence(asset_id=asset.id if asset else None, batch_id=batch.id if batch else None, kind=kind,
                            reference=ref, url=link, added_by=(actor or "")[:254])
    db.add(item)
    db.flush()
    label = constants.DISPOSAL_EVIDENCE_KINDS[kind]
    if asset is not None:
        audit.record(db, actor, "update", "asset", asset.id, f"Added disposal evidence to {asset.asset_tag}: {label}, {ref}",
                     changes={"disposal_evidence_added": [None, {"kind": kind, "reference": ref, "url": link}]})
    else:
        audit.record(db, actor, "update", "disposal_batch", batch.id,
                     f"Added disposal evidence to batch {batch.reference}: {label}, {ref}",
                     changes={"disposal_evidence_added": [None, {"kind": kind, "reference": ref, "url": link}]})
    return item


def remove_evidence(db: Session, actor: str, item_id: int, *, asset: Asset | None = None,
                    batch: DisposalBatch | None = None) -> None:
    item = db.get(DisposalEvidence, item_id)
    if item is None or (asset is not None and item.asset_id != asset.id) or (batch is not None and item.batch_id != batch.id):
        raise DisposalError("That evidence item was not found.")
    if batch is not None:
        _lock_open_batch(db, batch)
    if asset is not None and asset.lifecycle_stage == "disposed":
        raise DisposalError("This asset is disposed of; its evidence is kept.")
    entity, ident = ("asset", asset.id) if asset is not None else ("disposal_batch", batch.id)
    what = asset.asset_tag if asset is not None else f"batch {batch.reference}"
    changes = {"disposal_evidence_removed": [{"kind": item.kind, "reference": item.reference, "url": item.url}, None]}
    db.delete(item)
    db.flush()
    audit.record(db, actor, "update", entity, ident, f"Removed disposal evidence from {what}: {item.reference}",
                 changes=changes)


# ---------------------------------------------------------------------------------------------------- the rule
def disposal_problem(db: Session, asset: Asset, hidden: tuple[str, ...] | set[str] = ()) -> str | None:
    """Why ``asset`` cannot be set to Disposed yet, or None. ``hidden`` is its category's hidden fields."""
    if asset.disposal_date is None:
        return "Disposed assets need a disposal date."
    if "disposal_method" not in hidden and asset.disposal_method is None:
        return "Disposed assets need a disposal method."
    if evidence_count(db, asset) < 1:
        return ("Disposed assets need at least one piece of disposal evidence. Add it on the asset page "
                "(Disposal evidence), then set the stage to Disposed.")
    return None


def hidden_of(db: Session, asset: Asset) -> tuple[str, ...]:
    from app.register.services.categories import registry

    return registry(db).hidden(asset.category)


# ---------------------------------------------------------------------------------------------------- batches
def get_batch(db: Session, batch_id: int) -> DisposalBatch | None:
    return db.get(DisposalBatch, batch_id)


def batches(db: Session) -> list[DisposalBatch]:
    return list(db.scalars(select(DisposalBatch).order_by(DisposalBatch.status.desc(), DisposalBatch.created_at.desc(),
                                                          DisposalBatch.id.desc())))


def open_batches(db: Session, company_id: int) -> list[DisposalBatch]:
    """The company's open batches: its assets can join no other (#851)."""
    return list(db.scalars(select(DisposalBatch).where(DisposalBatch.status == "open",
                                                       DisposalBatch.company_id == company_id)
                           .order_by(DisposalBatch.created_at.desc(), DisposalBatch.id.desc())))


def batch_assets(db: Session, batch: DisposalBatch) -> list[Asset]:
    return list(db.scalars(select(Asset).where(Asset.disposal_batch_id == batch.id).order_by(Asset.asset_tag)))


def asset_counts(db: Session) -> dict[int, int]:
    return dict(db.execute(select(Asset.disposal_batch_id, func.count(Asset.id))
                           .where(Asset.disposal_batch_id.is_not(None)).group_by(Asset.disposal_batch_id)).all())


def _text(raw: object, limit: int, label: str) -> str | None:
    value = " ".join(str(raw or "").split())
    if len(value) > limit:
        raise DisposalError(f"{label} must be at most {limit} characters.")
    return value or None


def _date(raw: object, label: str) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if not _DATE_RE.match(text):
        raise DisposalError(f"{label} must be a date in YYYY-MM-DD format, or blank.")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise DisposalError(f"{label} must be a date in YYYY-MM-DD format, or blank.") from None


def _snapshot(batch: DisposalBatch) -> dict:
    return {f: getattr(batch, f) for f in ("reference", "status", "disposal_date", "disposal_method", "sanitisation_level",
                                           "performed_by", "destination", "carrier", "recycler", "notes")}


def _apply_details(batch: DisposalBatch, form: dict) -> None:
    method = str(form.get("disposal_method") or "").strip()
    if method and method not in constants.DISPOSAL_METHODS:
        raise DisposalError("Disposal method must be one of the known methods, or blank.")
    level = str(form.get("sanitisation_level") or "").strip()
    if level and level not in constants.SANITISATION_LEVELS:
        raise DisposalError("Sanitisation level must be one of the known levels, or blank.")
    batch.disposal_date = _date(form.get("disposal_date"), "Disposal date")
    batch.disposal_method = method or None
    batch.sanitisation_level = level or None
    batch.performed_by = _text(form.get("performed_by"), BATCH_TEXT_MAX, "Done by")
    batch.destination = _text(form.get("destination"), BATCH_TEXT_MAX, "Destination")
    batch.carrier = _text(form.get("carrier"), BATCH_TEXT_MAX, "Carrier")
    batch.recycler = _text(form.get("recycler"), BATCH_TEXT_MAX, "Recycler")
    notes = str(form.get("notes") or "").strip()
    if len(notes) > NOTES_MAX:
        raise DisposalError(f"Notes must be at most {NOTES_MAX} characters.")
    batch.notes = notes


def create_batch(db: Session, actor: str, reference: object, company_id: int | None = None) -> DisposalBatch:
    """An open batch of ``company_id``: the company of the person opening it (#851)."""
    ref = " ".join(str(reference or "").split())
    if not ref:
        raise DisposalError("Enter a reference for the batch, for example the collection or job number.")
    if len(ref) > BATCH_REFERENCE_MAX:
        raise DisposalError(f"The reference must be at most {BATCH_REFERENCE_MAX} characters.")
    batch = DisposalBatch(reference=ref, status="open", created_by=(actor or "")[:254])
    if company_id is not None:
        batch.company_id = company_id
    db.add(batch)
    db.flush()
    audit.record(db, actor, "create", "disposal_batch", batch.id, f"Opened disposal batch {ref}",
                 changes=audit.diff({}, _snapshot(batch)))
    return batch


def _lock_open_batch(db: Session, batch: DisposalBatch) -> None:
    """Take the batch lock before member locks and discard any pre-lock snapshot."""
    db.refresh(batch, with_for_update=True)
    if batch.status != "open":
        raise DisposalError("This batch is closed.")


def _member_count(db: Session, batch: DisposalBatch) -> int:
    # Only the aggregate crosses the tag limit. Never display it or load hidden rows.
    with access.unlimited(db):
        return db.scalar(select(func.count(Asset.id)).where(Asset.disposal_batch_id == batch.id)) or 0


def lock_assets(db: Session, assets: list[Asset]) -> list[Asset]:
    """Lock in id order, retaining selection order when allocating the last places."""
    ids = [asset.id for asset in assets]
    rows = db.scalars(select(Asset).where(Asset.id.in_(ids)).order_by(Asset.id)
                      .with_for_update().execution_options(populate_existing=True))
    current = {asset.id: asset for asset in rows}
    if current.keys() != set(ids):
        raise DisposalError("The selection has changed. Review the assets and try again.")
    return [current[key] for key in ids]


def update_batch(db: Session, actor: str, batch: DisposalBatch, form: dict) -> None:
    _lock_open_batch(db, batch)
    old = _snapshot(batch)
    ref = " ".join(str(form.get("reference") or batch.reference).split())
    if not ref or len(ref) > BATCH_REFERENCE_MAX:
        raise DisposalError(f"The reference is required and at most {BATCH_REFERENCE_MAX} characters.")
    batch.reference = ref
    _apply_details(batch, form)
    changes = audit.diff(old, _snapshot(batch))
    if changes:
        audit.record(db, actor, "update", "disposal_batch", batch.id, f"Updated disposal batch {batch.reference}",
                     changes=changes)
    db.flush()


def pending_move_problem(db: Session, asset: Asset) -> str | None:
    from app.register.services.moves import in_transit

    if in_transit(db, asset.id) is not None:
        return "Confirm receipt of the move before disposal."
    return None


def can_join(db: Session, asset: Asset, batch: DisposalBatch) -> str | None:
    """Why ``asset`` cannot join ``batch``, or None."""
    if batch.status != "open":
        return "The batch is closed."
    if asset.company_id != batch.company_id:
        return "This asset belongs to another company."
    if asset.disposal_batch_id is not None and asset.disposal_batch_id != batch.id:
        return "This asset is already in another disposal batch."
    if asset.lifecycle_stage in ("disposed", "lost_stolen"):
        return f"This asset is {constants.LIFECYCLE_STAGES[asset.lifecycle_stage].lower()}."
    problem = pending_move_problem(db, asset)
    if problem:
        return problem
    if asset.lifecycle_stage != "pending_disposal":
        problem = lifecycle.transition_error(asset.lifecycle_stage, "pending_disposal")
        if problem:
            return problem
    from app.collaboration.services.checkouts import open_checkout

    holding = open_checkout(db, asset.id)
    if holding is not None:
        return "Record the return of this checked-out asset first."
    return None


def add_assets(db: Session, actor: str, batch: DisposalBatch, assets: list[Asset]) -> tuple[int, list[str]]:
    """Put assets in an open batch and move them to Pending disposal. Returns (added, refusals)."""
    _lock_open_batch(db, batch)
    assets = lock_assets(db, assets)
    in_batch = _member_count(db, batch)
    added, refused = 0, []
    for asset in assets:
        if asset.disposal_batch_id == batch.id:
            continue
        problem = can_join(db, asset, batch)
        if problem is None and in_batch + added >= MAX_BATCH_ASSETS:
            problem = f"A batch holds at most {MAX_BATCH_ASSETS} assets."
        if problem:
            refused.append(f"{asset.asset_tag}: {problem}")
            continue
        old = {"lifecycle_stage": asset.lifecycle_stage, "disposal_batch_id": asset.disposal_batch_id}
        with lifecycle.stage_context(db, actor, f"Added to disposal batch {batch.reference}"):
            asset.disposal_batch_id = batch.id
            asset.lifecycle_stage = "pending_disposal"
            db.flush()
        audit.record(db, actor, "update", "asset", asset.id, f"Added {asset.asset_tag} to disposal batch {batch.reference}",
                     changes={"lifecycle_stage": [old["lifecycle_stage"], "pending_disposal"],
                              "disposal_batch": [None, batch.reference]})
        added += 1
    if added:
        audit.record(db, actor, "update", "disposal_batch", batch.id,
                     f"Added {added} asset{'s' if added != 1 else ''} to disposal batch {batch.reference}")
    return added, refused


def remove_asset(db: Session, actor: str, batch: DisposalBatch, asset: Asset) -> None:
    """Take an asset out of an open batch; it stays in Pending disposal."""
    _lock_open_batch(db, batch)
    asset, = lock_assets(db, [asset])
    if asset.disposal_batch_id != batch.id:
        raise DisposalError("That asset is not in this batch.")
    asset.disposal_batch_id = None
    db.flush()
    audit.record(db, actor, "update", "asset", asset.id, f"Removed {asset.asset_tag} from disposal batch {batch.reference}",
                 changes={"disposal_batch": [batch.reference, None]})


def close_problems(db: Session, batch: DisposalBatch, assets: list[Asset]) -> list[str]:
    out: list[str] = []
    if batch.status != "open":
        return ["This batch is already closed."]
    if not assets:
        out.append("Add at least one asset before closing the batch.")
    if batch.disposal_date is None:
        out.append("Enter the disposal date.")
    if batch.disposal_method is None:
        out.append("Choose the disposal method.")
    from app.collaboration.services.checkouts import open_checkout

    batch_has = bool(own_evidence(db, batch_id=batch.id))
    for asset in assets:
        if asset.lifecycle_stage == "disposed":
            continue  # disposed on its own record: the close leaves it as it is
        if asset.lifecycle_stage != "pending_disposal":
            out.append(f"{asset.asset_tag} is no longer pending disposal. Remove it from the batch.")
            continue
        move_problem = pending_move_problem(db, asset)
        if move_problem:
            out.append(f"{asset.asset_tag}: {move_problem}")
        if not batch_has and not own_evidence(db, asset_id=asset.id):
            out.append(f"{asset.asset_tag} has no disposal evidence: add evidence to the batch or to the asset.")
        holding = open_checkout(db, asset.id)
        if holding is not None:
            out.append(f"{asset.asset_tag} is checked out to {holding.recipient_name}. Record its return first.")
    return out


def close_batch(db: Session, actor: str, batch: DisposalBatch) -> int:
    """Dispose of every asset in the batch with the batch's details. All or nothing: raises DisposalError first."""
    from app.register.services.assets import asset_snapshot

    _lock_open_batch(db, batch)
    assets = list(db.scalars(select(Asset).where(Asset.disposal_batch_id == batch.id,
                                                  Asset.company_id == batch.company_id)
                             .order_by(Asset.id).with_for_update().execution_options(populate_existing=True)))
    if len(assets) != _member_count(db, batch):
        raise DisposalError("Ask an administrator to review the whole batch before closing it.")
    problems = close_problems(db, batch, assets)
    if problems:
        raise DisposalError(" ".join(dict.fromkeys(problems[:6])))
    due = [asset for asset in assets if asset.lifecycle_stage == "pending_disposal"]
    for asset in due:
        old = asset_snapshot(asset)
        hidden = hidden_of(db, asset)
        with lifecycle.stage_context(db, actor, f"Disposal batch {batch.reference} closed"):
            asset.lifecycle_stage = "disposed"
            asset.disposal_date = batch.disposal_date
            if "disposal_method" not in hidden:
                asset.disposal_method = batch.disposal_method
                asset.sanitisation_level = batch.sanitisation_level
                asset.disposal_performed_by = batch.performed_by
                asset.disposal_destination = batch.destination
                asset.disposal_carrier = batch.carrier
                asset.disposal_recycler = batch.recycler
            db.flush()
        audit.record(db, actor, "update", "asset", asset.id,
                     f"Disposed of {asset.asset_tag} with disposal batch {batch.reference}",
                     changes=audit.diff(old, asset_snapshot(asset)))
    old_batch = _snapshot(batch)
    batch.status = "closed"
    batch.closed_by = (actor or "")[:254]
    batch.closed_at = utcnow()
    db.flush()
    audit.record(db, actor, "update", "disposal_batch", batch.id,
                 f"Closed disposal batch {batch.reference}: {len(due)} asset{'s' if len(due) != 1 else ''} disposed",
                 changes=audit.diff(old_batch, _snapshot(batch)))
    return len(due)


# ---------------------------------------------------------------------------------------------------- receive
def can_receive(asset: Asset) -> bool:
    return asset.lifecycle_stage == "ordered"


def receive(db: Session, actor: str, asset: Asset, *, received_on: object = "", serial: object = "",
            location_id: object = "") -> None:
    """Ordered to In stock: who (``actor``), when, the serial number and, optionally, where it was put."""
    from app.ids import parse_id
    from app.register.services.assets import asset_snapshot, column_limit

    if not can_receive(asset):
        raise DisposalError("Only an asset that is Ordered can be received.")
    day = _date(received_on, "Received date") or today_utc()
    if day > today_utc():
        raise DisposalError("The received date cannot be in the future.")
    new_serial = " ".join(str(serial or "").split())
    if len(new_serial) > column_limit("serial_number"):
        raise DisposalError(f"The serial number must be at most {column_limit('serial_number')} characters.")
    if new_serial and asset.serial_number and asset.serial_number != new_serial:
        raise DisposalError(f"The serial number is already recorded as {asset.serial_number}. "
                            "Edit the asset to change it.")
    place = str(location_id or "").strip()
    location = None
    if place:
        lid = parse_id(place)
        location = db.get(Location, lid) if lid is not None else None
        if location is None:
            raise DisposalError("Choose a location from the list.")
    old = asset_snapshot(asset)
    if new_serial and not asset.serial_number:
        asset.serial_number = new_serial
    if location is not None:
        asset.location_id = location.id
    reason = "Received" if day == today_utc() else f"Received on {day.isoformat()}"
    with lifecycle.stage_context(db, actor, reason):
        asset.lifecycle_stage = "in_stock"
        db.flush()
    changes = audit.diff(old, asset_snapshot(asset))
    changes["received_on"] = [None, day.isoformat()]
    audit.record(db, actor, "receive", "asset", asset.id, f"Received {asset.asset_tag} ({asset.name}) on {day.isoformat()}",
                 changes=changes)


# ---------------------------------------------------------------------------------------------------- asset page
def asset_page_context(db: Session, asset: Asset, can_edit: bool) -> dict:
    """What the asset page's lifecycle partial (_asset_lifecycle.html) shows: time in stage, the stage history, the
    disposal evidence and batch, and the Receive action."""
    own = own_evidence(db, asset_id=asset.id)
    batch = db.get(DisposalBatch, asset.disposal_batch_id) if asset.disposal_batch_id is not None else None
    from_batch = own_evidence(db, batch_id=batch.id) if batch is not None else []
    show = (asset.lifecycle_stage in ("pending_disposal", "disposed") or bool(own) or batch is not None
            or bool(asset.disposal_evidence))
    return {
        "lc_can_edit": can_edit,
        "lc_days": lifecycle.days_in_stage(asset),
        "lc_history": lifecycle.history(db, asset.id),
        "lc_show_disposal": show,
        "lc_evidence": own,
        "lc_batch_evidence": from_batch,
        "lc_batch": batch,
        "lc_open_batches": open_batches(db, asset.company_id) if can_edit and asset.lifecycle_stage not in ("disposed", "lost_stolen")
        and batch is None else [],
        "lc_can_receive": can_edit and can_receive(asset),
        "lc_locations": list(db.scalars(select(Location).order_by(Location.name))) if can_edit and can_receive(asset) else [],
        "lc_evidence_locked": asset.lifecycle_stage == "disposed",
        "lc_stage_label": lifecycle.stage_label,
        "lc_today": today_utc(),
    }
