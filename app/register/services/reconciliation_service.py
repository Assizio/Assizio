"""Core reconciliation queue, Do-Not-Merge rules, and immutable decision history (Wave 13, Item 18 / #638).

Provides the Assizio Core foundation for reviewing ambiguous matches and conflicting identifiers
from both CSV imports and connector syncs, enforcing permanent ``AssetDoNotMerge`` rules, and
recording immutable ``ReconciliationDecision`` entries. Assizio Intelligence extends this workspace
via capability hooks (``reconciliation.explain_pair``, ``reconciliation.explain_relationship``).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.connectors.services import asset_matching, sightings
from app.models import (
    Asset,
    AssetDoNotMerge,
    ReconciliationDecision,
    ReconciliationQueueItem,
    SourceRecord,
    User,
    utcnow,
)
from app.platform.services import audit
from app.register.services import asset_merge


class ReconciliationError(ValueError):
    """Plain-English validation or permission error for reconciliation actions."""


@dataclass(frozen=True)
class KeyComparison:
    matching_keys: dict[str, str]
    conflicting_keys: dict[str, list[str]]


# ------------------------------------------------------------------ listing & counts

def queue_counts(db: Session, company_id: int) -> dict[str, int]:
    open_cnt = int(
        db.scalar(
            select(func.count(ReconciliationQueueItem.id)).where(
                ReconciliationQueueItem.company_id == company_id,
                ReconciliationQueueItem.status == "open",
            )
        )
        or 0
    )
    resolved_cnt = int(
        db.scalar(
            select(func.count(ReconciliationQueueItem.id)).where(
                ReconciliationQueueItem.company_id == company_id,
                ReconciliationQueueItem.status.in_(("resolved", "dismissed")),
            )
        )
        or 0
    )
    dnm_cnt = int(
        db.scalar(
            select(func.count(AssetDoNotMerge.id)).where(AssetDoNotMerge.company_id == company_id)
        )
        or 0
    )
    dec_cnt = int(
        db.scalar(
            select(func.count(ReconciliationDecision.id)).where(ReconciliationDecision.company_id == company_id)
        )
        or 0
    )
    return {
        "open": open_cnt,
        "resolved": resolved_cnt,
        "do_not_merge": dnm_cnt,
        "decisions": dec_cnt,
    }


def list_queue_items(
    db: Session,
    company_id: int,
    *,
    status: str = "open",
    source: str | None = None,
    reason: str | None = None,
    limit: int = 200,
) -> list[ReconciliationQueueItem]:
    q = db.query(ReconciliationQueueItem).filter(ReconciliationQueueItem.company_id == company_id)
    if status == "open":
        q = q.filter(ReconciliationQueueItem.status == "open")
    elif status == "resolved":
        q = q.filter(ReconciliationQueueItem.status.in_(("resolved", "dismissed")))
    if source:
        q = q.filter(ReconciliationQueueItem.source_kind == source.strip())
    if reason:
        q = q.filter(ReconciliationQueueItem.reason == reason.strip())
    return q.order_by(ReconciliationQueueItem.created_at.desc(), ReconciliationQueueItem.id.desc()).limit(limit).all()


def list_do_not_merge(
    db: Session,
    company_id: int,
    *,
    limit: int = 200,
) -> list[tuple[AssetDoNotMerge, Asset | None, Asset | None]]:
    rules = (
        db.query(AssetDoNotMerge)
        .filter(AssetDoNotMerge.company_id == company_id)
        .order_by(AssetDoNotMerge.created_at.desc(), AssetDoNotMerge.id.desc())
        .limit(limit)
        .all()
    )
    asset_ids = sorted({aid for r in rules for aid in (r.asset_low_id, r.asset_high_id)})
    assets = (
        {a.id: a for a in db.query(Asset).filter(Asset.id.in_(asset_ids), Asset.company_id == company_id).all()}
        if asset_ids
        else {}
    )
    return [(r, assets.get(r.asset_low_id), assets.get(r.asset_high_id)) for r in rules]


def list_decisions(
    db: Session,
    company_id: int,
    *,
    limit: int = 200,
) -> tuple[list[ReconciliationDecision], dict[int, Asset]]:
    rows = (
        db.query(ReconciliationDecision)
        .filter(ReconciliationDecision.company_id == company_id)
        .order_by(ReconciliationDecision.created_at.desc(), ReconciliationDecision.id.desc())
        .limit(limit)
        .all()
    )
    ids: set[int] = set()
    for r in rows:
        if r.surviving_asset_id:
            ids.add(r.surviving_asset_id)
        if r.merged_asset_id:
            ids.add(r.merged_asset_id)
        for cid in r.candidate_asset_ids or ():
            if isinstance(cid, int):
                ids.add(cid)
    assets = (
        {a.id: a for a in db.query(Asset).filter(Asset.id.in_(sorted(ids)), Asset.company_id == company_id).all()}
        if ids
        else {}
    )
    return rows, assets


# ------------------------------------------------------------------ comparison helpers

@dataclass(frozen=True)
class ReviewSource:
    """Only the keys needed for comparison, explanations and decision history."""

    source: str
    integration_id: int | None
    retired_in_source: bool
    external_id: str
    bios_uuid: str | None
    cloud_instance_id: str | None
    edr_agent_id: str | None
    falcon_agent: bool

    @classmethod
    def from_record(cls, company_id: int, sr: SourceRecord) -> ReviewSource:
        external = sr.external_id
        agent = sr.edr_agent_id
        if sr.source == "crowdstrike":
            external = asset_matching.falcon_reference(company_id, f"crowdstrike:{external}")
        falcon_agent = bool(agent and (sr.source == "crowdstrike" or agent.strip().lower().startswith("crowdstrike:")))
        if falcon_agent and agent:
            agent = asset_matching.falcon_reference(company_id, agent)
        return cls(sr.source, sr.integration_id, sr.retired_in_source, external,
                   sr.bios_uuid, sr.cloud_instance_id, agent, falcon_agent)


def candidate_sources(db: Session, company_id: int, candidates: list[Asset]) -> dict[int, list[ReviewSource]]:
    """Load candidate evidence once, retaining unbound history but excluding other companies' connections."""
    records: dict[int, list[ReviewSource]] = {a.id: [] for a in candidates if a.company_id == company_id}
    if records:
        rows = (
            db.query(SourceRecord)
            .filter(SourceRecord.asset_id.in_(list(records)), sightings.same_company(company_id))
            .order_by(SourceRecord.source.asc(), SourceRecord.id.asc())
        )
        for sr in rows:
            if sr.asset_id is not None:
                records[sr.asset_id].append(ReviewSource.from_record(company_id, sr))
    return records


def compare_assets(
    db: Session,
    assets: list[Asset],
    source_records: dict[int, list[ReviewSource]],
) -> KeyComparison:
    """Compute matching and conflicting identifier summaries across candidate assets."""
    if len(assets) < 2:
        return KeyComparison(matching_keys={}, conflicting_keys={})

    def _vals(getter) -> list[str]:
        out: list[str] = []
        for a in assets:
            v = getter(a)
            if v:
                out.append(v)
        return out

    matching: dict[str, str] = {}
    conflicting: dict[str, list[str]] = {}

    simple_fields = (
        ("serial_number", lambda a: asset_matching.normalise_serial(a.serial_number)),
        ("entra_device_id", lambda a: asset_matching.normalise_entra_id(a.entra_device_id)),
        ("hostname", lambda a: asset_matching.normalise_short_host(asset_matching.matchable_hostname(a))),
    )
    for label, fn in simple_fields:
        vals = _vals(fn)
        distinct = sorted(set(vals))
        if len(vals) >= 2 and len(distinct) == 1:
            matching[label] = distinct[0]
        elif len(distinct) > 1:
            conflicting[label] = distinct

    per_asset_macs: list[set[str]] = []
    for a in assets:
        macs = {m for raw in (a.mac_addresses or []) if (m := asset_matching.normalise_mac(raw))}
        if macs:
            per_asset_macs.append(macs)
    if len(per_asset_macs) >= 2:
        shared_macs = set.intersection(*per_asset_macs)
        union_macs = sorted(set.union(*per_asset_macs))
        if shared_macs:
            matching["mac_addresses"] = sorted(shared_macs)[0]
        elif len(union_macs) > 1:
            conflicting["mac_addresses"] = union_macs

    for label, attr, norm in (
        ("bios_uuid", "bios_uuid", asset_matching.normalise_bios_uuid),
        ("cloud_instance_id", "cloud_instance_id", asset_matching.normalise_cloud_instance_id),
        ("edr_agent_id", "edr_agent_id", asset_matching.normalise_edr_agent_id),
    ):
        per_asset: list[set[str]] = []
        for a in assets:
            ks = {k for sr in source_records.get(a.id, ()) if (k := norm(getattr(sr, attr, None)))}
            if ks:
                per_asset.append(ks)
        if len(per_asset) >= 2:
            shared = set.intersection(*per_asset)
            union = sorted(set.union(*per_asset))
            if shared:
                matching[label] = sorted(shared)[0]
            elif len(union) > 1:
                conflicting[label] = union

    return KeyComparison(matching_keys=matching, conflicting_keys=conflicting)


def get_item_detail(
    db: Session,
    company_id: int,
    item_id: int,
) -> dict[str, Any] | None:
    item = (
        db.query(ReconciliationQueueItem)
        .filter(
            ReconciliationQueueItem.id == item_id,
            ReconciliationQueueItem.company_id == company_id,
        )
        .one_or_none()
    )
    if item is None:
        return None

    raw_ids = [int(x) for x in (item.candidate_asset_ids or ()) if isinstance(x, int)]
    candidates = (
        db.query(Asset)
        .filter(Asset.id.in_(raw_ids), Asset.company_id == company_id)
        .order_by(Asset.id.asc())
        .all()
        if raw_ids
        else []
    )
    cand_ids = [a.id for a in candidates]
    sr_map = candidate_sources(db, company_id, candidates)

    dnm_rules = (
        db.query(AssetDoNotMerge)
        .filter(
            AssetDoNotMerge.company_id == company_id,
            AssetDoNotMerge.asset_low_id.in_(cand_ids),
            AssetDoNotMerge.asset_high_id.in_(cand_ids),
        )
        .all()
        if len(cand_ids) >= 2
        else []
    )
    decisions = (
        db.query(ReconciliationDecision)
        .filter(
            ReconciliationDecision.company_id == company_id,
            ReconciliationDecision.queue_item_id == item.id,
        )
        .order_by(ReconciliationDecision.created_at.desc(), ReconciliationDecision.id.desc())
        .all()
    )
    comparison = compare_assets(db, candidates, sr_map)
    return {
        "item": item,
        "candidates": candidates,
        "source_records": sr_map,
        "do_not_merge_rules": dnm_rules,
        "decisions": decisions,
        "comparison": comparison,
    }


# ------------------------------------------------------------------ mutations & decisions

def record_decision(
    db: Session,
    *,
    company_id: int,
    decision: str,
    candidate_asset_ids: list[int],
    reviewer: User,
    queue_item_id: int | None = None,
    surviving_asset_id: int | None = None,
    merged_asset_id: int | None = None,
    matching_keys: dict[str, Any] | None = None,
    conflicting_keys: dict[str, Any] | None = None,
    rule_outcome: str = "",
    reason: str = "",
) -> ReconciliationDecision:
    row = ReconciliationDecision(
        company_id=company_id,
        queue_item_id=queue_item_id,
        decision=decision,
        candidate_asset_ids=sorted({int(x) for x in candidate_asset_ids}),
        surviving_asset_id=surviving_asset_id,
        merged_asset_id=merged_asset_id,
        matching_keys=dict(matching_keys or {}),
        conflicting_keys=dict(conflicting_keys or {}),
        rule_outcome=rule_outcome[:120],
        reason=(reason or "").strip()[:500],
        reviewer_id=reviewer.id,
        reviewer_email=reviewer.email[:254],
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def create_do_not_merge(
    db: Session,
    *,
    company_id: int,
    asset_a_id: int,
    asset_b_id: int,
    reason: str,
    reviewer: User,
    queue_item_id: int | None = None,
    matching_keys: dict[str, Any] | None = None,
    conflicting_keys: dict[str, Any] | None = None,
    rule_outcome: str = "kept_separate",
) -> tuple[AssetDoNotMerge, ReconciliationDecision]:
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ReconciliationError("Provide a short reason for keeping these assets separate.")
    if asset_a_id == asset_b_id:
        raise ReconciliationError("Choose two different assets.")
    low_id, high_id = (asset_a_id, asset_b_id) if asset_a_id < asset_b_id else (asset_b_id, asset_a_id)
    # Lock ReconciliationQueueItem BEFORE Assets (ascending ID) so every path follows one lock hierarchy.
    item: ReconciliationQueueItem | None = None
    if queue_item_id is not None:
        item = (
            db.query(ReconciliationQueueItem)
            .filter_by(id=queue_item_id, company_id=company_id)
            .with_for_update()
            .one_or_none()
        )
        if item is None or item.status != "open":
            raise ReconciliationError("This reconciliation item has already been resolved.")

    assets = (
        db.query(Asset)
        .filter(Asset.id.in_([low_id, high_id]), Asset.company_id == company_id)
        .order_by(Asset.id.asc())
        .with_for_update()
        .all()
    )
    if len(assets) != 2:
        raise ReconciliationError("Both assets must exist in your organisation.")
    if any(a.merged_into_asset_id is not None for a in assets):
        raise ReconciliationError("Cannot add a Do not merge rule for an asset that has already been merged.")

    now = utcnow()
    stmt = pg_insert(AssetDoNotMerge).values(
        company_id=company_id,
        asset_low_id=low_id,
        asset_high_id=high_id,
        reason=clean_reason[:500],
        created_by_id=reviewer.id,
        created_by_email=reviewer.email[:254],
        created_at=now,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["company_id", "asset_low_id", "asset_high_id"],
        set_={
            "reason": stmt.excluded.reason,
            "created_by_id": stmt.excluded.created_by_id,
            "created_by_email": stmt.excluded.created_by_email,
            "created_at": stmt.excluded.created_at,
        },
    )
    db.execute(stmt)
    db.flush()

    rule = (
        db.query(AssetDoNotMerge)
        .filter_by(company_id=company_id, asset_low_id=low_id, asset_high_id=high_id)
        .one()
    )
    decision = record_decision(
        db,
        company_id=company_id,
        decision="kept_separate",
        candidate_asset_ids=[low_id, high_id],
        reviewer=reviewer,
        queue_item_id=queue_item_id,
        matching_keys=matching_keys,
        conflicting_keys=conflicting_keys,
        rule_outcome=rule_outcome,
        reason=clean_reason,
    )
    if item is not None and item.status == "open":
        cand_ids = [int(x) for x in (item.candidate_asset_ids or ()) if isinstance(x, int)]
        if len(cand_ids) <= 2:
            item.status = "resolved"
            item.resolved_at = now
            item.resolved_by = reviewer.email[:254]
        else:
            # 3+ candidates: only close once every remaining candidate pair has a DNM rule.
            existing_dnm = {
                (r.asset_low_id, r.asset_high_id)
                for r in db.query(AssetDoNotMerge)
                .filter(
                    AssetDoNotMerge.company_id == company_id,
                    AssetDoNotMerge.asset_low_id.in_(cand_ids),
                    AssetDoNotMerge.asset_high_id.in_(cand_ids),
                )
                .all()
            }
            all_pairs = {
                (min(cand_ids[i], cand_ids[j]), max(cand_ids[i], cand_ids[j]))
                for i in range(len(cand_ids))
                for j in range(i + 1, len(cand_ids))
            }
            if all_pairs <= existing_dnm:
                item.status = "resolved"
                item.resolved_at = now
                item.resolved_by = reviewer.email[:254]
    by_id = {a.id: a.asset_tag for a in assets}
    audit.record(
        db,
        reviewer.email,
        "create",
        "asset_do_not_merge",
        rule.id,
        f"Marked {by_id[low_id]} and {by_id[high_id]} Do not merge: {clean_reason[:200]}",
        changes={"asset_low": [None, by_id[low_id]], "asset_high": [None, by_id[high_id]], "reason": [None, clean_reason[:500]]},
    )
    db.commit()
    return rule, decision


def delete_do_not_merge(db: Session, *, company_id: int, rule_id: int, reviewer: User) -> bool:
    rule = (
        db.query(AssetDoNotMerge)
        .filter(AssetDoNotMerge.id == rule_id, AssetDoNotMerge.company_id == company_id)
        .one_or_none()
    )
    if rule is None:
        return False
    low_id, high_id, old_reason = rule.asset_low_id, rule.asset_high_id, rule.reason
    db.delete(rule)
    audit.record(
        db,
        reviewer.email,
        "delete",
        "asset_do_not_merge",
        rule_id,
        f"Removed Do not merge rule between assets #{low_id} and #{high_id}",
        changes={"reason": [old_reason, None]},
    )
    db.commit()
    return True


def resolve_item_by_merge(
    db: Session,
    *,
    company_id: int,
    item_id: int,
    source_asset_id: int,
    target_asset_id: int,
    reason: str,
    reviewer: User,
) -> ReconciliationDecision:
    locked_item = (
        db.query(ReconciliationQueueItem)
        .filter_by(id=item_id, company_id=company_id)
        .with_for_update()
        .one_or_none()
    )
    if locked_item is None:
        raise ReconciliationError("Reconciliation item not found.")
    if locked_item.status != "open":
        raise ReconciliationError("This reconciliation item has already been resolved.")
    detail = get_item_detail(db, company_id, item_id)
    assert detail is not None
    allowed_ids = {a.id for a in detail["candidates"]}
    if source_asset_id not in allowed_ids or target_asset_id not in allowed_ids:
        raise ReconciliationError("Choose two candidate assets from this reconciliation item.")
    if source_asset_id == target_asset_id:
        raise ReconciliationError("Choose a different surviving asset and duplicate asset.")

    source = db.get(Asset, source_asset_id)
    target = db.get(Asset, target_asset_id)
    if source is None or target is None:
        raise ReconciliationError("One of the selected assets no longer exists.")

    pair_comp = compare_assets(db, [source, target], detail["source_records"])
    clean_reason = (reason or "").strip() or f"Resolved reconciliation item #{locked_item.id}"
    try:
        # Execute merge inside the SAME transaction as queue update + immutable decision!
        asset_merge.merge(db, source, target, reviewer, reason=clean_reason, commit=False)
    except asset_merge.MergeError as exc:
        raise ReconciliationError(str(exc)) from None

    remaining = [cid for cid in (locked_item.candidate_asset_ids or ()) if cid != source_asset_id]
    locked_item.candidate_asset_ids = remaining
    if len(remaining) <= 1:
        locked_item.status = "resolved"
        locked_item.resolved_at = utcnow()
        locked_item.resolved_by = reviewer.email[:254]
    decision = record_decision(
        db,
        company_id=company_id,
        decision="merged",
        candidate_asset_ids=[source_asset_id, target_asset_id],
        reviewer=reviewer,
        queue_item_id=locked_item.id,
        surviving_asset_id=target_asset_id,
        merged_asset_id=source_asset_id,
        matching_keys=pair_comp.matching_keys,
        conflicting_keys=pair_comp.conflicting_keys,
        rule_outcome=locked_item.reason,
        reason=clean_reason,
    )
    db.commit()
    return decision


def resolve_item_keep_separate(
    db: Session,
    *,
    company_id: int,
    item_id: int,
    asset_a_id: int | None,
    asset_b_id: int | None,
    reason: str,
    reviewer: User,
) -> ReconciliationDecision:
    detail = get_item_detail(db, company_id, item_id)
    if detail is None:
        raise ReconciliationError("Reconciliation item not found.")
    item: ReconciliationQueueItem = detail["item"]
    if item.status != "open":
        raise ReconciliationError("This reconciliation item has already been resolved.")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ReconciliationError("Provide a short reason for keeping these records separate.")

    allowed_ids = {a.id for a in detail["candidates"]}
    if len(allowed_ids) >= 2:
        if not asset_a_id or not asset_b_id:
            raise ReconciliationError("Choose two candidate assets to mark as Do not merge.")
        if asset_a_id not in allowed_ids or asset_b_id not in allowed_ids:
            raise ReconciliationError("Choose candidate assets from this reconciliation item.")
        pair_assets = [a for a in detail["candidates"] if a.id in (asset_a_id, asset_b_id)]
        pair_comp = compare_assets(db, pair_assets, detail["source_records"])
        _rule, decision = create_do_not_merge(
            db,
            company_id=company_id,
            asset_a_id=asset_a_id,
            asset_b_id=asset_b_id,
            reason=clean_reason,
            reviewer=reviewer,
            queue_item_id=item.id,
            matching_keys=pair_comp.matching_keys,
            conflicting_keys=pair_comp.conflicting_keys,
            rule_outcome=item.reason,
        )
        return decision

    # Single-candidate CSV conflict or dismiss without creating an Asset pair.
    locked_item = (
        db.query(ReconciliationQueueItem)
        .filter_by(id=item_id, company_id=company_id)
        .with_for_update()
        .one_or_none()
    )
    if locked_item is None or locked_item.status != "open":
        raise ReconciliationError("This reconciliation item has already been resolved.")
    now = utcnow()
    locked_item.status = "dismissed"
    locked_item.resolved_at = now
    locked_item.resolved_by = reviewer.email[:254]
    comp: KeyComparison = detail["comparison"]
    decision = record_decision(
        db,
        company_id=company_id,
        decision="kept_separate",
        candidate_asset_ids=list(allowed_ids),
        reviewer=reviewer,
        queue_item_id=locked_item.id,
        matching_keys=comp.matching_keys,
        conflicting_keys=comp.conflicting_keys,
        rule_outcome=locked_item.reason,
        reason=clean_reason,
    )
    audit.record(
        db,
        reviewer.email,
        "update",
        "reconciliation_queue_item",
        locked_item.id,
        f"Kept reconciliation item #{locked_item.id} separate: {clean_reason[:200]}",
    )
    db.commit()
    return decision


def defer_item(
    db: Session,
    *,
    company_id: int,
    item_id: int,
    reason: str,
    reviewer: User,
) -> ReconciliationDecision:
    locked_item = (
        db.query(ReconciliationQueueItem)
        .filter_by(id=item_id, company_id=company_id)
        .with_for_update()
        .one_or_none()
    )
    if locked_item is None:
        raise ReconciliationError("Reconciliation item not found.")
    if locked_item.status != "open":
        raise ReconciliationError("Only open reconciliation items can be deferred.")
    detail = get_item_detail(db, company_id, item_id)
    assert detail is not None
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ReconciliationError("Provide a short reason for deferring this item.")
    comp: KeyComparison = detail["comparison"]
    decision = record_decision(
        db,
        company_id=company_id,
        decision="deferred",
        candidate_asset_ids=[a.id for a in detail["candidates"]],
        reviewer=reviewer,
        queue_item_id=locked_item.id,
        matching_keys=comp.matching_keys,
        conflicting_keys=comp.conflicting_keys,
        rule_outcome=locked_item.reason,
        reason=clean_reason,
    )
    audit.record(
        db,
        reviewer.email,
        "update",
        "reconciliation_queue_item",
        locked_item.id,
        f"Deferred reconciliation item #{locked_item.id}: {clean_reason[:200]}",
    )
    db.commit()
    return decision


def has_do_not_merge(db: Session, company_id: int, asset_a_id: int, asset_b_id: int) -> AssetDoNotMerge | None:
    if asset_a_id == asset_b_id:
        return None
    low_id, high_id = (asset_a_id, asset_b_id) if asset_a_id < asset_b_id else (asset_b_id, asset_a_id)
    return (
        db.query(AssetDoNotMerge)
        .filter_by(company_id=company_id, asset_low_id=low_id, asset_high_id=high_id)
        .one_or_none()
    )


def has_any_dnm_for_asset(db: Session, company_id: int, asset_id: int) -> list[AssetDoNotMerge]:
    return (
        db.query(AssetDoNotMerge)
        .filter(
            AssetDoNotMerge.company_id == company_id,
            or_(AssetDoNotMerge.asset_low_id == asset_id, AssetDoNotMerge.asset_high_id == asset_id),
        )
        .order_by(AssetDoNotMerge.id.asc())
        .all()
    )
