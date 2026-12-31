"""Retiring legacy connector-synthesised flat software rows (3.13.0 #539; consolidated in 4.15.0 Item 21).

Connectors no longer create or update flat ``software`` assets: every software stream feeds
``SoftwareSnapshot`` / ``SoftwareObservation`` (Software Catalogue) and, where supported,
``DeviceSoftwarePosture`` rollups. Manual ISO 27002 software assets (``discovered=False``) are never touched.

Flat rows an earlier sync already made are retired on that connector's next complete sync (``retire_flat``),
so they leave All assets. A person can bring one back by setting its stage again. A row is kept, never retired,
when a person has touched it or the register uses it:

- a person changed it (an audit event for the asset whose actor is not ``connector:...`` or ``system``);
- a Software Catalogue decision in the same company names the same title (case and spacing ignored);
- it is linked to a contract or a business application;
- a person linked it to another record (an entity link whose origin is ``manual``, or an asset link a connector did not make);
- it has a comment, a tag put on by hand, or a custom field value;
- an owner or editor confirmed it (an automatic confirmation does not count);
- it has another source (a source record of another tool, or discovery data from another tool).

Only rows whose only source is this connector, still discovered and still active are candidates. One audit event is
written per retired row, as the retire step for missing machines does (app/connectors/services/source_presence.py).
"""
from __future__ import annotations

from typing import Iterable

from sqlalchemy.orm import Session

from app import constants
from app.models import (
    Asset,
    AssetConfirmation,
    AssetLink,
    AssetTag,
    AuditEvent,
    BusinessApplicationAsset,
    Comment,
    ContractAsset,
    EntityLink,
    SoftwareDecision,
    SourceRecord,
)
from app.platform.services import audit
from app.register.services.assets import asset_snapshot

BATCH = 5000
AUTOMATED_ACTOR = "system"
CONNECTOR_ACTOR_PREFIX = "connector:"


def drain(items: Iterable) -> int:
    """Read a software stream to its end and count it. A tool that provides software posture builds its rollups while
    the stream is read, so the stream is read, but nothing is kept."""
    count = 0
    for _item in items:
        count += 1
    return count


def _title(value: str | None) -> str:
    return " ".join((value or "").split()).lower()


def _chunks(ids: list[int]):
    for start in range(0, len(ids), BATCH):
        yield ids[start:start + BATCH]


def _has_custom_value(asset: Asset) -> bool:
    custom = (asset.attributes or {}).get("custom")
    return isinstance(custom, dict) and any(value not in (None, "", [], {}, False) for value in custom.values())


def _other_discovery(asset: Asset, kind: str) -> bool:
    discovery = (asset.attributes or {}).get("discovery")
    return isinstance(discovery, dict) and any(source != kind for source in discovery)


def kept_ids(db: Session, assets: list[Asset], kind: str) -> dict[int, str]:
    """Asset id -> the reason it is kept, for the assets a person or the register uses. The rest may be retired."""
    kept: dict[int, str] = {}

    def keep(asset_id, reason: str) -> None:
        if asset_id is not None:
            kept.setdefault(asset_id, reason)

    company_ids = {asset.company_id for asset in assets if asset.company_id is not None}
    decision_titles = (
        {
            (cid, _title(title))
            for cid, title in db.query(SoftwareDecision.company_id, SoftwareDecision.title)
            .filter(SoftwareDecision.title.is_not(None), SoftwareDecision.company_id.in_(company_ids))
            .all()
        }
        if company_ids
        else set()
    )
    for asset in assets:
        if _other_discovery(asset, kind):
            keep(asset.id, "another source")
        if _has_custom_value(asset):
            keep(asset.id, "custom field value")
        if asset.tags:
            keep(asset.id, "tags")
        if (asset.company_id, _title(asset.name)) in decision_titles:
            keep(asset.id, "software decision")
    ids = [asset.id for asset in assets]
    for batch in _chunks(ids):
        for (asset_id,) in db.query(AuditEvent.entity_id).filter(
                AuditEvent.entity_type == "asset", AuditEvent.entity_id.in_(batch),
                ~AuditEvent.actor.startswith(CONNECTOR_ACTOR_PREFIX), AuditEvent.actor != AUTOMATED_ACTOR).distinct():
            keep(asset_id, "changed by a person")
        for (asset_id,) in db.query(SourceRecord.asset_id).filter(
                SourceRecord.asset_id.in_(batch), SourceRecord.source != kind).distinct():
            keep(asset_id, "another source")
        for (asset_id,) in db.query(ContractAsset.asset_id).filter(ContractAsset.asset_id.in_(batch)).distinct():
            keep(asset_id, "contract")
        for (asset_id,) in db.query(BusinessApplicationAsset.asset_id).filter(
                BusinessApplicationAsset.asset_id.in_(batch)).distinct():
            keep(asset_id, "business application")
        for column, type_column in ((EntityLink.source_id, EntityLink.source_type),
                                    (EntityLink.target_id, EntityLink.target_type)):
            for (asset_id,) in db.query(column).filter(type_column == "asset", column.in_(batch),
                                                       EntityLink.origin == "manual").distinct():
                keep(asset_id, "link made by a person")
        for column in (AssetLink.from_asset_id, AssetLink.to_asset_id):
            for (asset_id,) in db.query(column).filter(column.in_(batch), AssetLink.made_by.is_(None)).distinct():
                keep(asset_id, "link made by a person")
        for (asset_id,) in db.query(Comment.asset_id).filter(Comment.asset_id.in_(batch)).distinct():
            keep(asset_id, "comment")
        for (asset_id,) in db.query(AssetTag.asset_id).filter(
                AssetTag.asset_id.in_(batch), AssetTag.rule_id.is_(None)).distinct():
            keep(asset_id, "tag")
        for (asset_id,) in db.query(AssetConfirmation.asset_id).filter(
                AssetConfirmation.asset_id.in_(batch), AssetConfirmation.kind != "automatic").distinct():
            keep(asset_id, "confirmed by a person")
    return kept


def retire_flat(db: Session, kind: str, company_id: int | None, actor: str) -> tuple[int, int]:
    """Retire the flat software rows ``kind`` made earlier that nobody has touched. Flushes; the caller commits.

    Returns (retired, kept). Candidates: category software, source ``kind``, in this company, still discovered and
    active. Each retired row gets its own audit event."""
    query = db.query(Asset).filter(
        Asset.category == "software", Asset.source == kind, Asset.discovered.is_(True),
        Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES))
    if company_id is not None:
        query = query.filter(Asset.company_id == company_id)
    candidates = query.order_by(Asset.id).with_for_update(skip_locked=True).populate_existing().all()
    candidates = [a for a in candidates if a.discovered and a.lifecycle_stage not in constants.INACTIVE_STAGES]
    if not candidates:
        return 0, 0
    kept = kept_ids(db, candidates, kind)
    retired = 0
    for asset in candidates:
        if asset.id in kept:
            continue
        old = asset_snapshot(asset)
        asset.discovered = False
        asset.lifecycle_stage = "retired"
        audit.record(
            db, actor, "retire", "asset", asset.id,
            f"Retired {asset.asset_tag} ({asset.name}): {kind} now reports software into the software catalogue "
            f"and device rollups instead of separate software assets. Set the stage back to bring it back.",
            changes=audit.diff(old, asset_snapshot(asset)))
        retired += 1
    return retired, len(candidates) - retired
