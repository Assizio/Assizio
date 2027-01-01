"""Merging a duplicate asset into the one that survives (3.13.0, #537; docs/ASSET-MERGE-SPEC.md).

``merge(db, source, target, user)`` moves everything that points at ``source`` to ``target`` in ONE transaction: it
commits when every step worked and rolls everything back when any step fails. ``source`` is then kept, retired, with
``merged_into_asset_id`` set, so a printed QR label (``/a/<tag>``), an old link and its audit history still resolve.

Rules (``problems`` states each in plain words, ``check`` raises the first as a ``MergeError``):
- two different assets of the same company, neither merged already (the survivor is never a merged-away asset);
- the person may edit both and see both under their tag limit (``records.can_write``, the one place that decides);
- two open check-outs are not merged: only one person holds a device at a time, so one must be returned first.

Every foreign key to ``assets.id`` is handled explicitly: ``RULES`` (a plain move, or a move that first drops the
rows the survivor already has under the table's unique key) and ``SPECIAL`` (handled in code below).
``tests/test_asset_merge.py`` reads the models and fails when a new foreign key to ``assets.id`` is in neither.
References with no foreign key (the relationship graph's ``entity_links`` and the governance inbox's
``suggestions``) are moved by their own functions. Audit events stay with the record they were written for.

``preview`` says what would move (counts per kind) and which blank fields would be filled, without changing anything.
Fields the survivor already has are never overwritten (``FILL_FIELDS`` and the custom fields it lacks only).
The debounced ``links.register`` refresh (app/connectors/services/graph_refresh.py) is queued by the commit itself:
the retired asset and every moved link row are watched records of their company.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
from dataclasses import dataclass, field

from sqlalchemy import and_, delete, exists, func, literal, or_, select, update
from sqlalchemy.orm import Session

from app.constants import INACTIVE_STAGES
from app.db import Base
from app.models import (Asset, AssetCheckout, AssetDoNotMerge, AssetLink, AssetMove, AssetRepair, EntityLink,
                        ObservedConnection, Suggestion, User)
from app.platform.services import access, audit

log = logging.getLogger(__name__)

MAX_HOPS = 5  # a chain of merges is followed at most this far
ASSET_TYPES = ("asset", "certificate")  # a certificate is an Asset in the certificate category (entity_registry)
ACTION = "merge"


class ChangedPair(Exception):
    """The preview is out of date."""


class MergeError(Exception):
    """A rule of the merge refused it. The message is plain words for the person."""


@dataclass(frozen=True)
class Rule:
    """One foreign key to ``assets.id`` that is moved as it stands.

    ``keys`` is None when no unique key of the table involves the asset: every source row simply moves. Otherwise the
    columns that, with the asset, make a row unique: a source row the survivor already has (same values in ``keys``,
    null-safe; ``()`` for one row per asset) is deleted first, or, with ``on_conflict="null"``, has its asset cleared.
    The survivor's row always wins."""

    table: str
    column: str
    label: str  # the kind, as the confirm page counts it
    keys: tuple[str, ...] | None = None
    on_conflict: str = "delete"
    mover: object | None = None  # optional callable(db, source, target, user) -> int for extension-specific move rules


RULES: tuple[Rule, ...] = (
    Rule("source_records", "asset_id", "Connector records"),
    Rule("device_security", "asset_id", "Security counts", ("source", "integration_id")),
    Rule("device_security_history", "asset_id", "Security counts"),
    Rule("device_software_posture", "asset_id", "Software posture", ("source_system", "integration_id")),
    Rule("device_software_posture_history", "asset_id", "Software posture"),
    Rule("contract_assets", "asset_id", "Contract links", ("contract_id",)),
    Rule("business_application_assets", "asset_id", "Business application links", ("application_id",)),
    Rule("asset_tags", "asset_id", "Access tags", ("tag_id", "rule_id")),
    Rule("comments", "asset_id", "Comments"),
    Rule("record_follows", "asset_id", "Followers", ("user_id",)),
    Rule("notifications", "asset_id", "Notifications"),
    Rule("service_request_items", "asset_id", "Service desk request items"),
    Rule("asset_confirmations", "asset_id", "Confirmations"),
    Rule("stock_take_items", "asset_id", "Stock-take scans", ("stock_take_id",)),
    Rule("stock_take_results", "asset_id", "Stock-take results", ("stock_take_id",)),
    Rule("asset_daily_facts", "asset_id", "Trend history", ("day",)),
    Rule("directory_apps", "asset_id", "Microsoft 365 records", (), "null"),
    Rule("sharepoint_sites", "asset_id", "Microsoft 365 records", (), "null"),
    Rule("mailboxes", "asset_id", "Microsoft 365 records", (), "null"),
    # Both holding an open check-out is refused first (see problems()); the history of either moves as it stands.
    Rule("asset_checkouts", "asset_id", "Check-outs"),
    # 3.13.0 (#204, #205, #206). Both holding an open repair or a move in transit is refused first (see problems()).
    Rule("disposal_evidence_items", "asset_id", "Disposal evidence"),
    Rule("asset_repairs", "asset_id", "Repairs"),
    Rule("asset_moves", "asset_id", "Moves"),
)

# Foreign keys moved by code of their own, below: (table, column) -> what is done.
SPECIAL = {
    ("asset_links", "from_asset_id"): "moved by _move_asset_links: a duplicate or self link is dropped",
    ("asset_links", "to_asset_id"): "moved by _move_asset_links: a duplicate or self link is dropped",
    ("assets", "merged_into_asset_id"): "an asset merged into the source now points at the survivor",
    # 3.13.0 (#201): the source is kept (retired), and its stage history is its own, so it stays with it.
    ("asset_stage_changes", "asset_id"): "kept: the source's own stage history stays with the retired source",
    # 3.13.0 (#185): aggregates the next Defender or collector run rebuilds for the survivor; dropped here.
    ("observed_connections", "source_asset_id"): "deleted: rebuilt for the survivor by the next observation run",
    ("observed_connections", "target_asset_id"): "deleted: rebuilt for the survivor by the next observation run",
    # Wave 13 (#638): Do-Not-Merge pairs repoint to survivor (canonical low < high); immutable decision history stays.
    ("asset_do_not_merge", "asset_low_id"): "moved by _move_do_not_merge: repointed preserving low < high, duplicates dropped",
    ("asset_do_not_merge", "asset_high_id"): "moved by _move_do_not_merge: repointed preserving low < high, duplicates dropped",
    ("reconciliation_decisions", "surviving_asset_id"): "kept: immutable reconciliation decision history stays as recorded",
    ("reconciliation_decisions", "merged_asset_id"): "kept: immutable reconciliation decision history stays as recorded",
}
# Of SPECIAL, the foreign keys whose rows stay on the source after a merge.
KEPT = {
    ("asset_stage_changes", "asset_id"),
    ("reconciliation_decisions", "surviving_asset_id"),
    ("reconciliation_decisions", "merged_asset_id"),
}

# Fields of the survivor filled from the duplicate when blank (None, an empty text or an empty list). Never the name,
# the category, the lifecycle, the company, the source or the disposal fields.
FILL_FIELDS: tuple[tuple[str, str], ...] = (
    ("subtype", "Subtype"), ("description", "Description"), ("owner_id", "Owner"), ("owner_group", "Owner group"),
    ("custodian_id", "Custodian"), ("assigned_user_id", "Assigned user"), ("department", "Department"),
    ("classification", "Classification"), ("criticality", "Criticality"), ("confidentiality", "Confidentiality"),
    ("integrity", "Integrity"), ("availability", "Availability"), ("location_id", "Location"),
    ("supplier_id", "Supplier"), ("purchase_date", "Purchase date"), ("purchase_cost", "Purchase cost"),
    ("purchase_order", "Purchase order"), ("deployed_date", "Deployed date"), ("warranty_start", "Warranty start"),
    ("warranty_end", "Warranty end"), ("support_end", "Support end"), ("end_of_life", "End of life"),
    ("next_review", "Next review"), ("last_reviewed", "Last reviewed"),
    ("confirm_every_months", "Confirmation interval"), ("serial_number", "Serial number"),
    ("hostname", "Host name"), ("entra_device_id", "Entra device ID"), ("mac_addresses", "MAC addresses"),
    ("ip_addresses", "IP addresses"), ("manufacturer", "Manufacturer"), ("model", "Model"),
    ("os_name", "Operating system"), ("os_version", "OS version"), ("notes", "Notes"), ("tags", "Labels"),
    ("last_seen", "Last seen"),
)
FILL_LABELS = dict(FILL_FIELDS)


def _blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        return len(value) == 0
    return False


@dataclass
class Preview:
    counts: dict[str, int] = field(default_factory=dict)  # kind -> rows that move (zero kinds left out)
    fills: list[tuple[str, str, object]] = field(default_factory=list)  # (field, label, the duplicate's value)
    custom_fills: list[str] = field(default_factory=list)  # custom field keys the survivor lacks
    problems: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.counts.values())


# ------------------------------------------------------------------ the rules

def _can_write(db: Session, user: User, asset: Asset) -> bool:
    from app.collaboration.services import records

    return records.can_write(db, user, "asset", asset.id)


def problems(db: Session, source: Asset, target: Asset, user: User | None) -> list[str]:
    """Every rule the pair breaks, in plain words (an empty list when the merge may go ahead)."""
    if source.id == target.id:
        return ["An asset cannot be merged into itself."]
    out: list[str] = []
    if source.company_id != target.company_id:
        out.append("Both assets must belong to the same company.")
    if user is not None and source.company_id != user.company_id:
        out.append("The source is outside your company.")
    if source.merged_into_asset_id is not None:
        out.append(f"{source.asset_tag} has already been merged into another asset.")
    if target.merged_into_asset_id is not None:
        out.append(f"{target.asset_tag} has already been merged into another asset, so it cannot be the one that stays.")
    if user is None or not _can_write(db, user, source) or not _can_write(db, user, target):
        out.append("You need to be able to edit both assets, and see both, to merge them.")
    low_id, high_id = (source.id, target.id) if source.id < target.id else (target.id, source.id)
    dnm = db.scalar(
        select(AssetDoNotMerge).where(
            AssetDoNotMerge.company_id == source.company_id,
            AssetDoNotMerge.asset_low_id == low_id,
            AssetDoNotMerge.asset_high_id == high_id,
        )
    )
    if dnm is not None:
        out.append(
            f"These assets are marked Do not merge ({dnm.reason}). "
            "Remove the Do not merge rule in Reconciliation before merging."
        )
    with access.unlimited(db):
        held = dict(db.query(AssetCheckout.asset_id, AssetCheckout.user_id).filter(
            AssetCheckout.asset_id.in_([source.id, target.id]), AssetCheckout.returned_at.is_(None)).all())
    if len(held) == 2:
        out.append("Both assets are checked out. Return one of them first.")
    elif source.id in held:  # the loan would move: the survivor must be able to hold it
        if target.lifecycle_stage in INACTIVE_STAGES:
            out.append(f"{source.asset_tag} is checked out and {target.asset_tag} is retired, disposed of or lost. "
                       "Record the return first.")
        elif target.assigned_user_id is not None and target.assigned_user_id != held[source.id]:
            out.append(f"{source.asset_tag} is checked out and {target.asset_tag} is assigned to someone else. "
                       "Record the return first.")
    with access.unlimited(db):
        repairing = {row[0] for row in db.query(AssetRepair.asset_id).filter(
            AssetRepair.asset_id.in_([source.id, target.id]), AssetRepair.closed_at.is_(None)).all()}
        moving = {row[0] for row in db.query(AssetMove.asset_id).filter(
            AssetMove.asset_id.in_([source.id, target.id]), AssetMove.status == "in_transit").all()}
    if len(repairing) == 2:
        out.append("Both assets have an open repair. Close one of them first.")
    if len(moving) == 2:
        out.append("Both assets are in transit. Confirm receipt of one of them first.")
    return out


def check(db: Session, source: Asset, target: Asset, user: User | None) -> None:
    found = problems(db, source, target, user)
    if found:
        raise MergeError(found[0])


# ------------------------------------------------------------------ what would move

def _table(name: str):
    return Base.metadata.tables[name]


def _clash(rule: Rule, target_id: int):
    """SQL: a row of the survivor holds the same key as this row (a correlated EXISTS over an alias)."""
    table = _table(rule.table)
    other = table.alias("survivor_row")
    conditions = [other.c[rule.column] == target_id]
    conditions += [other.c[key].is_not_distinct_from(table.c[key]) for key in (rule.keys or ())]
    return exists(select(literal(1)).select_from(other).where(and_(*conditions)).correlate(table))


def _count(db: Session, rule: Rule, source_id: int) -> int:
    table = _table(rule.table)
    return int(db.execute(select(func.count()).select_from(table).where(table.c[rule.column] == source_id)).scalar() or 0)


def _entity_link_rows(db: Session, asset_id: int) -> list[EntityLink]:
    return list(db.scalars(select(EntityLink).where(or_(
        and_(EntityLink.source_type.in_(ASSET_TYPES), EntityLink.source_id == asset_id),
        and_(EntityLink.target_type.in_(ASSET_TYPES), EntityLink.target_id == asset_id))).order_by(EntityLink.id)))


def _suggestion_rows(db: Session, asset_id: int) -> list[Suggestion]:
    return list(db.scalars(select(Suggestion).where(Suggestion.entity_type.in_(ASSET_TYPES),
                                                    Suggestion.entity_id == asset_id).order_by(Suggestion.id)))


def _asset_link_rows(db: Session, asset_id: int) -> list[AssetLink]:
    return list(db.scalars(select(AssetLink).where(or_(AssetLink.from_asset_id == asset_id,
                                                        AssetLink.to_asset_id == asset_id)).order_by(AssetLink.id)))


def fills_for(source: Asset, target: Asset) -> tuple[list[tuple[str, str, object]], list[str]]:
    """(fields, custom field keys) the survivor is blank in and the duplicate has a value for."""
    fills = [(name, label, getattr(source, name)) for name, label in FILL_FIELDS
             if _blank(getattr(target, name)) and not _blank(getattr(source, name))]
    mine = (target.attributes.get("custom") or {}) if isinstance(target.attributes, dict) else {}
    theirs = (source.attributes.get("custom") or {}) if isinstance(source.attributes, dict) else {}
    custom = [key for key, value in theirs.items() if _blank(mine.get(key)) and not _blank(value)]
    return fills, sorted(custom)


def all_rules() -> tuple[Rule, ...]:
    """Core merge rules plus any extension-registered rules for tables present in ``Base.metadata``."""
    from app.platform import extensions

    extra: list[Rule] = []
    for provider in extensions.load().capabilities("asset_merge.rules"):
        if callable(provider):
            extra.extend(provider())
    return RULES + tuple(rule for rule in extra if rule.table in Base.metadata.tables)


def preview(db: Session, source: Asset, target: Asset, user: User | None = None) -> Preview:
    """What the merge would move and fill. ``problems`` lists every rule the pair breaks."""
    out = Preview(problems=problems(db, source, target, user))
    with access.unlimited(db):
        for rule in all_rules():
            count = _count(db, rule, source.id)
            if count:
                out.counts[rule.label] = out.counts.get(rule.label, 0) + count
        for label, count in (("Asset links", len(_asset_link_rows(db, source.id))),
                             ("Relationship graph links", len(_entity_link_rows(db, source.id))),
                             ("Suggestions", len(_suggestion_rows(db, source.id))),
                             ("Do not merge rules", _count_do_not_merge(db, source.id, target.id))):
            if count:
                out.counts[label] = count
    out.fills, out.custom_fills = fills_for(source, target)
    return out


# ------------------------------------------------------------------ moving

def _move(db: Session, rule: Rule, source_id: int, target_id: int) -> int:
    """Move one table's rows to the survivor (dropping first what the survivor already has). Returns rows moved."""
    table = _table(rule.table)
    column = table.c[rule.column]
    if rule.keys is not None:
        clash = _clash(rule, target_id)
        if rule.on_conflict == "null":
            db.execute(update(table).where(column == source_id, clash).values({rule.column: None}))
        else:
            db.execute(delete(table).where(column == source_id, clash))
    result = db.execute(update(table).where(column == source_id).values({rule.column: target_id}))
    return int(result.rowcount or 0)


def _move_asset_links(db: Session, source_id: int, target_id: int) -> tuple[int, int]:
    """(moved, dropped). A link the survivor already has, and a link between the two (it would join the survivor to
    itself, which the database refuses), is dropped."""
    rows = _asset_link_rows(db, source_id)
    taken = {(r.from_asset_id, r.to_asset_id, r.relation) for r in _asset_link_rows(db, target_id)}
    moved = dropped = 0
    for row in rows:
        new_from = target_id if row.from_asset_id == source_id else row.from_asset_id
        new_to = target_id if row.to_asset_id == source_id else row.to_asset_id
        key = (new_from, new_to, row.relation)
        if new_from == new_to or key in taken:
            db.delete(row)
            dropped += 1
            continue
        row.from_asset_id, row.to_asset_id = new_from, new_to
        taken.add(key)
        moved += 1
    db.flush()
    return moved, dropped


def _move_entity_links(db: Session, source: Asset, target: Asset) -> tuple[int, int]:
    """(moved, dropped), as _move_asset_links, over the unique edge (company, ends, relationship, origin)."""
    from app.platform.services import entity_registry

    target_type = entity_registry.entity_type_for_asset(target.category)

    def key(row) -> tuple:
        return (row.company_id, row.source_type, row.source_id, row.target_type, row.target_id,
                row.relationship_type, row.origin)

    taken = {key(r) for r in _entity_link_rows(db, target.id)}
    moved = dropped = 0
    for row in _entity_link_rows(db, source.id):
        new_source = ((target_type, target.id) if row.source_type in ASSET_TYPES and row.source_id == source.id
                      else (row.source_type, row.source_id))
        new_target = ((target_type, target.id) if row.target_type in ASSET_TYPES and row.target_id == source.id
                      else (row.target_type, row.target_id))
        candidate = (row.company_id, *new_source, *new_target, row.relationship_type, row.origin)
        if new_source == new_target or candidate in taken:
            db.delete(row)
            dropped += 1
            continue
        row.source_type, row.source_id = new_source
        row.target_type, row.target_id = new_target
        taken.add(candidate)
        moved += 1
    db.flush()
    return moved, dropped


def _move_suggestions(db: Session, source: Asset, target: Asset, actor: str) -> tuple[int, int]:
    """(moved, resolved). An open suggestion the survivor already has under the same rule is marked auto-resolved
    (the rules run again and say what is still true); every other row follows the asset, fingerprint included."""
    from app.collaboration.models import SUGGESTION_OPEN_STATUSES
    from app.collaboration.services import suggestion_rules
    from app.models.common import utcnow
    from app.platform.services import entity_registry

    target_type = entity_registry.entity_type_for_asset(target.category)
    open_here = {(row.company_id, row.fingerprint) for row in db.scalars(
        select(Suggestion).where(Suggestion.entity_type.in_(ASSET_TYPES), Suggestion.entity_id == target.id,
                                 Suggestion.status.in_(SUGGESTION_OPEN_STATUSES)))}
    moved = resolved = 0
    for row in _suggestion_rows(db, source.id):
        if row.rule_key == "security_exposure":
            # Distinct findings on a device have distinct approvals and resolution evidence.
            row.entity_type, row.entity_id = target_type, target.id
            moved += 1
            continue
        fingerprint = suggestion_rules.fingerprint(row.rule_key, target_type, target.id, row.subject_key)
        if row.status in SUGGESTION_OPEN_STATUSES:
            if (row.company_id, fingerprint) in open_here:
                row.status, row.resolved_by, row.resolved_at = "auto_resolved", actor[:254], utcnow()
                resolved += 1
            else:
                open_here.add((row.company_id, fingerprint))
        row.entity_type, row.entity_id, row.fingerprint = target_type, target.id, fingerprint
        moved += 1
    db.flush()
    return moved, resolved


def _fill(source: Asset, target: Asset) -> dict[str, list]:
    """Fill the survivor's blank fields from the duplicate, never overwriting one that is set. Returns the audit
    diff ({field: [old, new]})."""
    changes: dict[str, list] = {}
    fills, custom = fills_for(source, target)
    for name, _label, value in fills:
        setattr(target, name, copy.deepcopy(value))
        changes[name] = [None, audit._as_storable(value)]
    if "owner_id" in changes:
        from app.register.services.assets import clear_synced_owner_marks

        clear_synced_owner_marks(target)
    if custom:
        attributes = copy.deepcopy(target.attributes) if isinstance(target.attributes, dict) else {}
        merged = dict(attributes.get("custom") or {})
        for key in custom:
            merged[key] = copy.deepcopy(source.attributes["custom"][key])
            changes[f"custom.{key}"] = [None, merged[key]]
        attributes["custom"] = merged
        target.attributes = attributes  # a new object: the JSON column notices the change
    return changes


def comparison(db, source, target, user, plan):
    """The same blank-fill decisions as the write, restricted to readable fields."""
    from app.register.services import custom_fields
    from app.register.services.search_scope import scope_for

    scope = scope_for(user)
    take = {key for key, _, _ in plan.fills}
    people = {"owner_id", "custodian_id", "assigned_user_id"}
    ids = {getattr(a, k) for a in (source, target) for k in people} - {None}
    names = {}
    if ids and scope.allows("person"):
        names = {key: name or email for key, name, email in
                 db.query(User.id, User.display_name, User.email).filter(User.id.in_(ids),
                                                                         User.company_id == source.company_id)}
    rows = []

    def add(label, old, current, fill, person=False):
        if (_blank(old) and _blank(current)) or (person and not scope.allows("person")):
            return
        reason = ("Fill blank" if fill else "Same value" if old == current else
                  "Keep existing" if _blank(old) else "Conflict. Keep existing")

        def show(value):
            if _blank(value):
                return "Empty"
            return names.get(value, "Unavailable") if person else str(value)

        rows.append((label, show(old), show(current), show(old if fill else current), reason))

    for key, label in (("name", "Name"), ("category", "Category"), ("lifecycle_stage", "Stage"), *FILL_FIELDS):
        if key != "tags" and (key != "supplier_id" or scope.allows("supplier")):
            add(label, getattr(source, key), getattr(target, key), key in take, key in people)
    old, new = custom_fields.values_of(source), custom_fields.values_of(target)
    for custom in custom_fields.active_fields(db):
        add(custom.label, old.get(custom.key), new.get(custom.key), custom.key in plan.custom_fills,
            custom.type == "person")
    return rows


def separation(db, asset, user):
    """Explain the existing connector note. A note alone never authorises a candidate link."""
    from app.register.services.search_scope import scope_for

    prefix = f"Created by {asset.source}: "
    if not asset.discovered or not (asset.notes or "").startswith(prefix):
        return None
    note = asset.notes[len(prefix):].splitlines()[0] if asset.notes[len(prefix):] else ""
    if note.startswith("matched more than one existing asset."):
        return {"reason": "More than one existing record matched.", "other": None}
    if not note.startswith("same ") or ", so treated as a different device." not in note:
        return None
    shared, _, mismatch = note.partition(", so treated as a different device.")[0].partition(" but ")
    key, _, tag = shared[5:].partition(" as ")
    if key not in (
        "serial number",
        "host name",
        "MAC address",
        "BIOS UUID",
        "cloud instance ID",
        "EDR agent ID",
    ) or not mismatch or not tag:
        return None
    other = scope_for(user).restrict("asset", db.query(Asset.id, Asset.asset_tag)).filter(
        Asset.asset_tag == tag, Asset.id != asset.id).first()
    return {"reason": f"Same {key}, {mismatch}.", "other": other}


def _source_keys(db, source, target):
    from app.constants import MATCHED_ON_LABELS
    from app.models import Integration, SourceRecord as Record

    records = db.query(Record.asset_id, Record.source, Record.external_id, Record.matched_on, Record.synced_at)
    records = records.outerjoin(Integration, Integration.id == Record.integration_id).filter(
        Record.asset_id.in_([source.id, target.id]),
        or_(Record.integration_id.is_(None), Integration.company_id == target.company_id))
    return [(source.asset_tag if ident == source.id else target.asset_tag, name, external,
             MATCHED_ON_LABELS.get(key, "No recorded match"), stamp)
            for ident, name, external, key, stamp in records.order_by(Record.synced_at.desc(), Record.id).limit(51)]


def source_keys(db, source, target):
    """Keep full source identifiers in the revision check only."""
    from app.connectors.services.asset_matching import falcon_reference

    return [(tag, tool, falcon_reference(target.company_id, f"crowdstrike:{external}")
             if tool == "crowdstrike" else external, key, stamp)
            for tag, tool, external, key, stamp in _source_keys(db, source, target)]


def revision(db, source, target, plan):
    from app.register.services.register_conflicts import asset_etag

    inputs = [asset_etag(source), asset_etag(target), plan.counts, _source_keys(db, source, target)]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest()


def merge(db: Session, source: Asset, target: Asset, user: User, *, expected: str | None = None,
          reason: str = "", commit: bool = True) -> dict[str, int]:
    """Merge ``source`` into ``target`` (committing unless ``commit=False``). Returns the rows moved per kind.
    Raises MergeError when a rule refuses it; any other failure rolls everything back and is raised again."""
    source_id, target_id = source.id, target.id
    source_tag, target_tag = source.asset_tag, target.asset_tag
    try:
        check(db, source, target, user)
        from app.register.services.register_conflicts import check_people, lock_asset

        for ident in sorted((source_id, target_id)):
            lock_asset(db, ident, source.company_id)
        check(db, source, target, user)
        if expected is not None and expected != revision(db, source, target, preview(db, source, target, user)):
            raise ChangedPair()
        moved: dict[str, int] = {}
        with access.unlimited(db):
            for rule in all_rules():
                count = rule.mover(db, source, target, user) if callable(rule.mover) else _move(db, rule, source_id, target_id)
                if count:
                    moved[rule.label] = moved.get(rule.label, 0) + count
            db.execute(delete(ObservedConnection).where(or_(ObservedConnection.source_asset_id == source_id,
                                                            ObservedConnection.target_asset_id == source_id)))
            links_moved, links_dropped = _move_asset_links(db, source_id, target_id)
            if links_moved:
                moved["Asset links"] = links_moved
            graph_moved, graph_dropped = _move_entity_links(db, source, target)
            if graph_moved:
                moved["Relationship graph links"] = graph_moved
            from app.platform import extensions

            move_findings = extensions.load().capability("exposures.move_asset")
            if callable(move_findings):
                move_findings(db, source, target)
            suggestions_moved, suggestions_resolved = _move_suggestions(db, source, target, user.email)
            if suggestions_moved:
                moved["Suggestions"] = suggestions_moved
            # Assets merged into the source earlier now point at the survivor, so a redirect is never a long chain.
            db.execute(update(Asset).where(Asset.merged_into_asset_id == source_id).values(merged_into_asset_id=target_id))
            dnm_moved, _dnm_dropped = _move_do_not_merge(db, source_id, target_id)
            if dnm_moved:
                moved["Do not merge rules"] = dnm_moved
            db.expire(source)
            db.expire(target)
            old_stage = source.lifecycle_stage
            changes = _fill(source, target)
            if errors := check_people(db, target):
                raise MergeError(errors[0])
            if old_stage not in INACTIVE_STAGES:
                from app.register.services import lifecycle

                lifecycle.reason_for_next_flush(db, f"Merged into {target_tag}")  # #201: the history says why
                source.lifecycle_stage = "retired"
            source.merged_into_asset_id = target_id
            db.flush()
            if moved.get("Access tags") or db.scalar(select(_table("asset_tags").c.id).where(
                    _table("asset_tags").c.asset_id == target_id).limit(1)):
                from app.register.services import tags

                tags.refresh_copies(db, [source_id, target_id])
            audit.record(db, user.email, ACTION, "asset", target_id, f"Merged {source_tag} into {target_tag}" + (f". Reason: {reason}" if reason else ""),
                         changes={**changes, "merged_from": [None, source_tag], "related_asset_id": [None, source_id],
                                  "moved": [None, dict(moved)]})
            audit.record(db, user.email, ACTION, "asset", source_id, f"{source_tag} merged into {target_tag}" + (f". Reason: {reason}" if reason else ""),
                         changes={"merged_into": [None, target_tag], "related_asset_id": [None, target_id],
                                  "lifecycle_stage": [old_stage, source.lifecycle_stage],
                                  "dropped_as_duplicates": [None, {"asset links": links_dropped,
                                                                   "graph links": graph_dropped,
                                                                   "suggestions resolved": suggestions_resolved}]})
            _note_graph_refresh(db, source)
            from app.platform.services import webhook_events

            webhook_events.emit(
                db,
                target.company_id,
                "asset.merged",
                {
                    "source_asset_id": source_id,
                    "source_asset_tag": source_tag,
                    "target_asset_id": target_id,
                    "target_asset_tag": target_tag,
                },
            )
        if commit:
            db.commit()
        return moved
    except (MergeError, ChangedPair):
        db.rollback()
        raise
    except Exception:
        db.rollback()
        log.exception("Merging %s into %s failed; nothing was changed", source_tag, target_tag)
        raise


def _count_do_not_merge(db: Session, source_id: int, target_id: int) -> int:
    rows = list(
        db.scalars(
            select(AssetDoNotMerge).where(
                or_(AssetDoNotMerge.asset_low_id == source_id, AssetDoNotMerge.asset_high_id == source_id)
            )
        )
    )
    if not rows:
        return 0
    existing_pairs = {
        (r.company_id, r.asset_low_id, r.asset_high_id)
        for r in db.scalars(
            select(AssetDoNotMerge).where(
                or_(AssetDoNotMerge.asset_low_id == target_id, AssetDoNotMerge.asset_high_id == target_id)
            )
        )
    }
    count = 0
    seen: set[tuple[int, int, int]] = set(existing_pairs)
    for row in rows:
        other = row.asset_high_id if row.asset_low_id == source_id else row.asset_low_id
        if other == target_id:
            continue
        new_low, new_high = (target_id, other) if target_id < other else (other, target_id)
        key = (row.company_id, new_low, new_high)
        if key not in seen:
            seen.add(key)
            count += 1
    return count


def _move_do_not_merge(db: Session, source_id: int, target_id: int) -> tuple[int, int]:
    """Repoint ``asset_do_not_merge`` rules from ``source_id`` to ``target_id``, keeping canonical
    ``asset_low_id < asset_high_id`` and locking rows FOR UPDATE in ascending ID order."""
    rows = list(
        db.scalars(
            select(AssetDoNotMerge)
            .where(or_(AssetDoNotMerge.asset_low_id == source_id, AssetDoNotMerge.asset_high_id == source_id))
            .order_by(AssetDoNotMerge.id.asc())
            .with_for_update()
        )
    )
    if not rows:
        return 0, 0
    existing_pairs = {
        (r.company_id, r.asset_low_id, r.asset_high_id)
        for r in db.scalars(
            select(AssetDoNotMerge).where(
                or_(AssetDoNotMerge.asset_low_id == target_id, AssetDoNotMerge.asset_high_id == target_id)
            )
        )
    }
    moved = dropped = 0
    for row in rows:
        other = row.asset_high_id if row.asset_low_id == source_id else row.asset_low_id
        if other == target_id:
            db.delete(row)
            dropped += 1
            continue
        new_low, new_high = (target_id, other) if target_id < other else (other, target_id)
        key = (row.company_id, new_low, new_high)
        if key in existing_pairs:
            db.delete(row)
            dropped += 1
            continue
        existing_pairs.add(key)
        row.asset_low_id, row.asset_high_id = new_low, new_high
        moved += 1
    db.flush()
    return moved, dropped


def _note_graph_refresh(db: Session, asset: Asset) -> None:
    """The commit queues the debounced ``links.register`` refresh itself when Intelligence is installed;
    this notes the company too, so the refresh is queued even if the flush saw nothing new."""
    from app.platform import extensions

    note = extensions.load().capability("links.note_graph_refresh")
    if callable(note):
        note(db, int(asset.company_id))


# ------------------------------------------------------------------ redirects

def survivor(db: Session, asset: Asset) -> Asset:
    """The asset that took ``asset``'s place: follows ``merged_into_asset_id`` at most MAX_HOPS times and stops at a
    loop. Returns ``asset`` itself when it was never merged. Reads with no tag limit: the caller checks visibility."""
    seen = {asset.id}
    current = asset
    with access.unlimited(db):
        for _ in range(MAX_HOPS):
            if current.merged_into_asset_id is None or current.merged_into_asset_id in seen:
                break
            nxt = db.get(Asset, current.merged_into_asset_id)
            if nxt is None:
                break
            seen.add(nxt.id)
            current = nxt
    return current


def visible_survivor(db: Session, asset: Asset) -> Asset | None:
    """The survivor of a merged ``asset`` when the reader may see it under their tag limit, else None (also None for
    an asset that was never merged). A fresh SELECT, so the limit applies even when the row is already loaded."""
    if asset.merged_into_asset_id is None:
        return None
    went = survivor(db, asset)
    if went.id == asset.id or went.company_id != asset.company_id:
        return None
    return went if db.scalar(select(Asset.id).where(Asset.id == went.id)) is not None else None
