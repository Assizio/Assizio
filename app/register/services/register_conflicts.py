"""One asset revision for the form and conditional API writes, and the contract form's revision (after 3.19.1)."""
import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import object_session

from app.models import Asset, AssetTag, StockTake, StockTakeItem, Suggestion, User
from app.platform.services import companies


def asset_etag(asset: Asset) -> str:
    """Strong, quoted revision of the attached record and related editable state."""
    db = object_session(asset)
    tags = db.execute(select(AssetTag.tag_id, AssetTag.rule_id).where(
        AssetTag.asset_id == asset.id).order_by(AssetTag.id))
    proposals = db.execute(select(Suggestion.id, Suggestion.updated_at, Suggestion.status,
                                  Suggestion.proposed_changes_json).where(
        Suggestion.company_id == asset.company_id, Suggestion.entity_type.in_(("asset", "certificate")),
        Suggestion.entity_id == asset.id).order_by(Suggestion.id))
    counts = db.execute(select(StockTake.id, StockTake.status, StockTake.snapshot_at).where(
        (StockTake.id.in_(select(StockTakeItem.stock_take_id).where(StockTakeItem.asset_id == asset.id)))
        | (StockTake.id == asset.missing_stock_take_id)).order_by(StockTake.id))
    data = [{column.key: getattr(asset, column.key) for column in Asset.__mapper__.column_attrs},
            *[[tuple(row) for row in rows] for rows in (tags, proposals, counts)]]
    return _etag(data)


def contract_etag(snapshot: dict) -> str:
    """Strong, quoted revision of a contract's editable fields (routes/contracts.contract_snapshot). A sync's own
    bookkeeping is left out, so a run that changes nothing a person sees does not refuse their save."""
    return _etag(snapshot)


def _etag(data) -> str:
    payload = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
    return '"' + hashlib.sha256(payload.encode()).hexdigest() + '"'


def lock_asset(db, asset_id, company_id):
    """The asset locked for a change, or 404 outside ``company_id`` (#851): another company's row is never locked."""
    asset = db.scalar(select(Asset).where(Asset.id == asset_id, Asset.company_id == company_id)
                      .with_for_update().execution_options(populate_existing=True))
    if asset is None:
        raise HTTPException(404, "Asset not found")
    return asset


def check_people(db, asset, company=None):
    """Hold the selected people until commit so a simultaneous move cannot invalidate this save."""
    fields = {"Owner": asset.owner_id, "Custodian": asset.custodian_id, "Assigned user": asset.assigned_user_id}
    if not any(fields.values()):
        return []
    target = company.id if company else asset.company_id or companies.first_company(db).id
    with db.no_autoflush:
        members = set(db.scalars(select(User.id).where(
            User.id.in_([i for i in fields.values() if i]), User.company_id == target
        ).order_by(User.id).with_for_update(read=True)))
    return [f"{label} must belong to the selected company." for label, person in fields.items()
            if person and person not in members]
