"""What an asset's page may show of the records linked to it (#903; docs/TENANTS-ROLES-SPEC.md "Linked records on an
asset's page").

A contract, software request, repair, move or mailbox shows only to someone who may
view that kind of record AND that record. Anything else leaves no name, count or link behind. The rows pass the same
rules as the lists they come from (``register_lists.apply``, ``SearchScope``, the Mailboxes page), so an asset's page
never says more than the list would. No user, or an asset out of the reader's reach, gets nothing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import String, and_, case, cast, func, not_, or_, select
from sqlalchemy.orm import Query, Session, aliased, contains_eager

from app.m365.services import listing_guard
from app.models import Asset, AssetLink, AuditEvent, Contract, ContractAsset, Mailbox, SoftwareRequest, User
from app.platform.services import modules, permissions
from app.register.services import asset_merge, lifecycle, register_lists
from app.register.services.search_scope import LEVEL_REGISTER, SearchScope, scope_for


@dataclass(frozen=True)
class Access:
    """The kinds of linked record this reader may view on this asset."""

    contracts: bool = False
    requests: bool = False
    operations: bool = False  # repairs and moves, which sit in the register beside their asset
    microsoft: bool = False   # mailboxes
    people: bool = False      # the people a move or repair names
    suppliers: bool = False   # who repaired it


NOTHING = Access()
OBSERVED_SOURCE = "observed_connection"  # as suggestion_actions.OBSERVED_SOURCE, which a test compares


def access(db: Session, user: User | None, asset: Asset) -> Access:
    """The kinds ``user`` may view, or none at all when the asset itself is out of their company or tag limit."""
    scope = scope_for(user)
    if scope.level != LEVEL_REGISTER:
        return NOTHING
    if scope.restrict("asset", db.query(Asset.id)).filter(Asset.id == asset.id).first() is None:
        return NOTHING
    return Access(
        contracts=scope.allows("contract"),
        requests=scope.allows("request") and modules.enabled(db, "software_requests"),
        operations=True,
        microsoft=permissions.can(db, user, "apps"),
        people=scope.allows("person"),
        suppliers=scope.allows("supplier"),
    )


def contracts(db: Session, user: User | None, asset: Asset, allowed: Access) -> list[Contract]:
    """The asset's contracts the reader's own list has, soonest end date first and those without one last."""
    if not allowed.contracts:
        return []
    linked = select(ContractAsset.contract_id).where(ContractAsset.asset_id == asset.id)
    return (register_lists.apply(db, scope_for(user), "contracts", {}, db.query(Contract))
            .filter(Contract.id.in_(linked))
            .order_by(Contract.end_date.is_(None), Contract.end_date, Contract.id).all())


def requests(db: Session, user: User | None, asset: Asset, allowed: Access) -> list[SoftwareRequest]:
    """The software requests this asset came from, as the reader's own list has them."""
    if not allowed.requests:
        return []
    return (register_lists.apply(db, scope_for(user), "requests", {}, db.query(SoftwareRequest))
            .filter(SoftwareRequest.asset_id == asset.id).order_by(SoftwareRequest.id).all())


def asset_links(db: Session, user: User | None, asset: Asset,
                allowed: Access) -> tuple[list[AssetLink], list[AssetLink]]:
    """The links from and to this asset whose other end the reader may open. An asset moved to another company keeps the
    links it had, so the other end is not always in the same company."""
    if not allowed.operations:
        return [], []

    def rows(here, other):
        return (db.query(AssetLink).join(other).options(contains_eager(other))
                .filter(here == asset.id, scope_for(user).asset_clause()).order_by(AssetLink.id).all())

    return rows(AssetLink.from_asset_id, AssetLink.to_asset), rows(AssetLink.to_asset_id, AssetLink.from_asset)


def mailbox_panel(db: Session, user: User | None, asset: Asset, allowed: Access, panels: dict[str, Any]) -> dict[str, Any]:
    """``panels`` without its mailbox keys, unless the Mailboxes page would list this mailbox for the reader. A mailbox
    is its tenant's company's, which an asset moved to another company no longer is."""
    if panels.get("mailbox") is None:
        return panels
    if allowed.microsoft and db.query(Mailbox.id).filter(
            Mailbox.asset_id == asset.id, listing_guard.tenant(db, user, Mailbox.tenant_id)).first() is not None:
        if allowed.people:
            return panels
        return {**panels, "mailbox_person": None, "mailbox_delegates": {}}  # no links to people they cannot open
    return {**{key: value for key, value in panels.items() if not key.startswith("mailbox")}, "mailbox": None}


# ------------------------------------------------------------------ what the asset's own words say of them
# The sentence collaboration/services/requests.asset_from_request writes in the notes, and the audit summary of the
# same moment (collaboration/routes/requests.create_asset). Both name the request.
_NOTE = re.compile(r"Created from software request [^\n]*?\.(?=\s|\Z)[ \t]*\n?")
_CREATED = re.compile(r"\A(Created \S+) from software request .*\Z", re.DOTALL)
# asset_merge.RULES labels: the counts a merge event keeps of what it moved.
_MOVED_PERSON = re.compile(r"[:;] person .*\Z", re.DOTALL)  # the end of a move's summary (moves._summary)
_MOVED_LABELS = {"contracts": ("Contract links",), "requests": ("Software requests",),
                 "microsoft": ("Microsoft 365 records",)}


def notes(asset: Asset, allowed: Access) -> str:
    """The asset's notes, without the sentence naming its software request for someone who may not view requests."""
    text = asset.notes or ""
    return text if allowed.requests else _NOTE.sub("", text).strip()


@dataclass(frozen=True)
class HistoryEvent:
    """An audit event as the History tab shows it (the fields _timeline.html reads), so the stored one never changes."""

    at: datetime
    actor: str
    action: str
    summary: str
    changes: dict | None


def history(events: list, allowed: Access) -> list:
    """The asset's events, without the request's reference, the counts of restricted records, or the people and
    repairers the Moves and Repairs lists leave out."""
    hidden = {label for kind, labels in _MOVED_LABELS.items() if not getattr(allowed, kind) for label in labels}
    return [_event(event, allowed, hidden) for event in events]


def _event(event, allowed: Access, hidden: set[str]):
    shown = HistoryEvent(event.at, event.actor, event.action, event.summary, event.changes)
    changes = dict(event.changes or {})
    moved = changes.get("moved")
    if event.action == "merge" and isinstance(moved, list) and moved and isinstance(moved[-1], dict):
        kept = {label: count for label, count in moved[-1].items() if label not in hidden}
        changes["moved"] = [moved[0], kept]
        if not kept:
            del changes["moved"]
    linked = changes.get("links")  # an accepted suggestion's, such as "covered_by contract 12"
    if not allowed.contracts and isinstance(linked, list) and linked and isinstance(linked[-1], list):
        changes["links"] = [linked[0], [link for link in linked[-1] if " contract " not in str(link)]]
        if not changes["links"][1]:
            del changes["links"]
    if event.action == "move" and not allowed.people:
        shown = replace(shown, summary=_MOVED_PERSON.sub("", event.summary or ""))
    if event.action == "repair_update" and not allowed.suppliers:
        changes.pop("repaired_by", None)
        changes.pop("supplier_id", None)
    if not allowed.requests:
        shown = replace(shown, summary=_CREATED.sub(r"\1", shown.summary or ""))
        if isinstance(changes.get("notes"), list):
            changes["notes"] = [_NOTE.sub("", value).strip() or None if isinstance(value, str) else value
                                for value in changes["notes"]]
            if changes["notes"] == [None, None]:
                del changes["notes"]
    return replace(shown, changes=changes or None)


@dataclass(frozen=True)
class StageChange:
    """A row of the stage history as _asset_lifecycle.html reads it."""

    changed_at: datetime
    from_stage: str | None
    to_stage: str
    reason: str | None
    changed_by: str


def stage_history(rows: list, moves_card: dict[str, Any] | None, allowed: Access) -> list:
    """The stage history. A move in transit with no reason of its own wrote "Sent to" and a place or a person's name:
    without People, only a place this asset's moves know is repeated, since a name may have changed or been erased."""
    if allowed.people:
        return rows
    sent = [moves_card["open"], *moves_card["history"]] if moves_card else []
    places = {lifecycle.clean_reason(f"Sent to {m.to_location_name}") for m in sent if m is not None and m.to_location_name}
    return [StageChange(r.changed_at, r.from_stage, r.to_stage, "Sent in transit", r.changed_by)
            if (r.reason or "").startswith("Sent to ") and r.reason not in places else r for r in rows]


def visible_history(query: Query, asset: Asset, scope: SearchScope) -> Query:
    """``query`` (the asset's audit events) without those naming another asset the reader may not open: a link, a merge
    or an accepted dependency. The related asset is read from its id, never from the summary, whose tags may change."""
    changes = AuditEvent.changes
    observed = and_(AuditEvent.action == "update", func.coalesce(changes["source"][1].as_string(), "") == OBSERVED_SOURCE)
    related = case((observed, func.substring(changes["links"][1][0].as_string(), "[0-9]+$")),
                   else_=changes["related_asset_id"][1].as_string())
    names_an_asset = or_(AuditEvent.action.in_(("link_add", "link_delete", asset_merge.ACTION)), observed)
    visible = related.in_(select(cast(Asset.id, String)).where(scope.asset_clause()))
    if scope.tag_limit is not None:
        return query.filter(or_(not_(names_an_asset), visible))
    # Within the company, an event about a deleted asset, or from before 3.19.0 with no id, stays. From before this
    # asset changed company it may name an asset of the company it left, so only one the reader may open does.
    moved = aliased(AuditEvent)
    last_move = (select(func.coalesce(func.max(moved.id), 0))
                 .where(moved.entity_type == "asset", moved.entity_id == asset.id, moved.action == "update",
                        moved.changes["company"][1].as_string().is_not(None)).scalar_subquery())
    elsewhere = related.in_(select(cast(Asset.id, String)).where(not_(scope.asset_clause())))
    unknown = or_(related.is_(None), not_(elsewhere))
    return query.filter(or_(not_(names_an_asset), visible, and_(AuditEvent.id > last_move, unknown)))
