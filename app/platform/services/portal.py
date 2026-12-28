"""User portal (2.20.0, FINAL): what a person sees of their own items, and what a staff account may see.

Rules (docs/USER-PORTAL-SPEC.md):
- ``items_in_name``: active assets where the person is the assigned user or the custodian, one row per asset
  with every role it has for them. Ownership (personal or through a team) stays with
  confirmations.my_assets, check-outs with services/checkouts.
- Staff accounts see a fixed, read-only summary of each item: ``STAFF_FIELDS``. Costs, notes, classification,
  supplier, audit history, connector data and vulnerability counts are never part of it.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

from app import constants
from app.models import Asset, AssetCheckout, User
from app.templating import fmt_date
from app.register.services.categories import registry

ROLE_ASSIGNED = "Assigned user"
ROLE_CUSTODIAN = "Custodian"

# (label, key) in the order the summary shows them. The keys are read by summary() only.
STAFF_FIELDS: tuple[tuple[str, str], ...] = (
    ("Tag", "asset_tag"),
    ("Name", "name"),
    ("Category", "category"),
    ("Manufacturer and model", "make_model"),
    ("Serial number", "serial_number"),
    ("Location", "location"),
    ("Lifecycle stage", "lifecycle_stage"),
    ("Warranty end", "warranty_end"),
    ("Checked out", "checked_out"),
    ("Owner", "owner"),
)


@dataclass
class PortalItem:
    asset: Asset
    roles: list[str]


def items_in_name(db: Session, user: User, *, ids=None) -> list[PortalItem]:
    """Active assets where ``user`` is the assigned user or custodian, by tag. One statement."""
    assets = (db.query(Asset).filter(Asset.company_id == user.company_id, Asset.id.in_(ids) if ids is not None else True)
              .filter(Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
                      or_(Asset.assigned_user_id == user.id, Asset.custodian_id == user.id))
              .order_by(Asset.asset_tag).all())
    items = []
    for asset in assets:
        roles = []
        if asset.assigned_user_id == user.id:
            roles.append(ROLE_ASSIGNED)
        if asset.custodian_id == user.id:
            roles.append(ROLE_CUSTODIAN)
        items.append(PortalItem(asset, roles))
    return items


def _text(value: object) -> str:
    return "" if value is None else str(value)


def summaries(db: Session, assets: list[Asset]) -> dict[int, list[tuple[str, str]]]:
    """For each asset: the STAFF_FIELDS as (label, text) pairs, ready to show (escaped by the template). Three
    statements whatever the number of assets: open check-outs, then locations and owners loaded in groups.
    The category labels come from the session's category registry, which the page loads anyway."""
    by_id = {a.id: a for a in assets}
    if not by_id:
        return {}
    ids = sorted(by_id)
    open_checkouts = {c.asset_id: c for c in db.query(AssetCheckout).filter(AssetCheckout.asset_id.in_(ids),
                                                                            AssetCheckout.returned_at.is_(None))}
    db.query(Asset).options(selectinload(Asset.location), selectinload(Asset.owner)).filter(Asset.id.in_(ids)).all()
    categories = registry(db).categories
    out: dict[int, list[tuple[str, str]]] = {}
    for asset_id in ids:
        asset = by_id[asset_id]
        checkout = open_checkouts.get(asset_id)
        category = categories.get(asset.category)
        values = {
            "asset_tag": _text(asset.asset_tag),
            "name": _text(asset.name),
            "category": category[0] if category else _text(asset.category),
            "make_model": " ".join(v for v in (_text(asset.manufacturer), _text(asset.model)) if v),
            "serial_number": _text(asset.serial_number),
            "location": _text(asset.location.name if asset.location else ""),
            "lifecycle_stage": constants.LIFECYCLE_STAGES.get(asset.lifecycle_stage, _text(asset.lifecycle_stage)),
            "warranty_end": fmt_date(asset.warranty_end) if asset.warranty_end else "",
            "checked_out": fmt_date(checkout.checked_out_at) if checkout is not None else "",
            "owner": _text(asset.owner.display_name if asset.owner else (asset.owner_group or "")),
        }
        out[asset_id] = [(label, values[key]) for label, key in STAFF_FIELDS]
    return out
