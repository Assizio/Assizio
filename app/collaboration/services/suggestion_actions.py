"""Accept, dismiss and snooze a suggestion in the governance inbox (3.12.0, #522 Phase 3, Slice 3C).

This is the only place a suggestion changes a record, and only when a person asks (#522 invariant 1: zero silent AI
mutations). ``accept_suggestion`` applies a proposal, as it is or with the person's edits, to an asset or a business
application:

- **Allowlist (invariant 2).** Only the Assizio-owned governance fields in ``GOVERNANCE_FIELDS`` may change. Any
  other field, above all one a connector or Freshservice owns (``READ_ONLY_FIELDS``: the Thin Mirror contract fields
  and the connector-refreshed asset fields), and any target that is not an asset or a business application (a
  contract is a read-only mirror), is refused with ``SuggestionForbidden``, which a route answers with 403. Nothing
  is changed when anything is refused.
- **One transaction.** The field changes, the business application link, the accepted graph links, the suggestion's
  new status and the audit entries are written in one savepoint; a refused or invalid value undoes all of it. The
  caller commits.
- **Links.** Accepted ``suggested_links`` are written as ``EntityLink`` rows with ``origin = "manual"`` (the origin
  connectors never reconcile or retire; the column's CHECK allows only ``manual`` and ``connector:*``), with
  ``metadata_json.source = "ai_suggestion"`` and the suggestion's id.
- **Audit.** The record's change is audited as an ``update`` with the field diff and ``source: [null,
  "ai_suggestion"]``; the suggestion gets an ``accept`` entry naming who accepted it. ``resolved_by`` and
  ``resolved_at`` record the same on the row.
- **Tenancy.** ``company_ids``, when given, are the companies the caller may act in; a suggestion outside them, or
  whose record is not in the suggestion's company, is ``SuggestionNotFound`` (never a hint that it exists). A person
  limited by tag sees only the assets their limit allows.

``dismiss_suggestion`` and ``snooze_suggestion`` close or hide an open suggestion; the evaluator
(app/collaboration/services/suggestion_inbox.py) and the enrichment run (ee/intelligence/ai/services/enrichment.py) leave a
dismissed one alone, so it is not filed again. The eight legacy checks keep their dismissals on the Suggestions page
(``SuggestionError`` here points there), so the two pages never disagree.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import constants
from app.models import (
    Asset,
    Company,
    BusinessApplication,
    EntityLink,
    Suggestion,
    User,
    today_utc,
    utcnow,
)
from app.platform.services import audit, entity_registry

SOURCE = "ai_suggestion"
OPEN = ("pending", "snoozed")
MAX_SNOOZE_DAYS = 365
DEFAULT_SNOOZE_DAYS = 30
# The governance fields a suggestion may change, by entity type (the proposal's field name -> the column it sets).
GOVERNANCE_FIELDS: dict[str, dict[str, str]] = {
    "asset": {"owner_id": "owner_id", "owner_team": "owner_group", "criticality": "criticality",
              "data_classification": "classification", "processes_pii": "contains_personal_data",
              "suggested_business_app_id": "business_app_link"},
    "business_app": {"owner_id": "owner_id", "owner_team": "owner_team_id", "criticality": "criticality",
                     "data_classification": "data_classification", "processes_pii": "processes_pii"},
}
LINKS_KEY = "suggested_links"
# Fields a connector or Freshservice owns: named so the refusal says why. Anything else outside the allowlist is
# refused too.
READ_ONLY_FIELDS = frozenset({
    *constants.CONNECTOR_REFRESH_FIELDS, *constants.MAKER_REFRESH_FIELDS, "name", "hostname", "serial_number",
    "asset_tag", "source", "external_id", "entra_device_id", "entra_app_id", "company_id", "last_seen", "discovered",
    # Contracts are read-only mirrors of Freshservice (3.10.0, Slice 1B).
    "start_date", "end_date", "notice_date", "value", "currency", "contract_number", "status", "supplier_id",
})
AUDIT_TYPE = {"asset": "asset", "business_app": "business_application"}


class SuggestionActionError(Exception):
    """A refused action; the message is safe to show. ``status`` is the HTTP status a route answers with."""
    status = 400


class SuggestionNotFound(SuggestionActionError):
    status = 404


class SuggestionForbidden(SuggestionActionError):
    status = 403


class SuggestionConflict(SuggestionActionError):
    status = 409


# ------------------------------------------------------------------ shared
def _actor(actor: User | str) -> str:
    text = actor if isinstance(actor, str) else (getattr(actor, "email", "") or "")
    if not text:
        raise SuggestionForbidden("You may not change suggestions.")
    return text[:254]


def _load(db: Session, suggestion_id: object, company_ids) -> Suggestion:
    if isinstance(suggestion_id, bool) or not isinstance(suggestion_id, int):
        raise SuggestionNotFound("That suggestion does not exist.")
    row = db.get(Suggestion, suggestion_id, populate_existing=True, with_for_update=True)
    if row is None or (company_ids is not None and row.company_id not in set(company_ids)):
        raise SuggestionNotFound("That suggestion does not exist.")
    return row


def _is_legacy(row: Suggestion) -> bool:
    from app.collaboration.services import suggestions

    return row.tier == "deterministic" and row.rule_key in suggestions.CHECKS


def _may_change(db: Session, actor: User | str, row: Suggestion) -> None:
    """A person may act on a suggestion they may see and whose area they may edit; a system actor always may."""
    if isinstance(actor, str):
        return
    from app.collaboration.services import suggestions
    from app.platform.services import entity_hydrators, permissions
    from app.collaboration.services.suggestion_rules import source_module
    from app.platform.services import entitlements

    if actor.company_id != row.company_id:
        raise SuggestionNotFound("That suggestion does not exist.")
    module = source_module(row.rule_key, row.tier)
    if module and not entitlements.active_can_write(module):
        raise SuggestionForbidden("You may not change this suggestion.")
    signals = set((row.evidence_json or {}).get("signal_keys") or [])
    if row.entity_type is None or module == entitlements.IDENTITY:
        allowed = suggestions.can_dismiss(db, actor, suggestions.IDENTITY_KIND)
    else:
        area = entity_hydrators.ENTITY_AREAS.get(row.entity_type)
        allowed = bool(area and permissions.can(db, actor, area, "edit"))
        if allowed and "dpa_missing" in signals:
            allowed = permissions.can(db, actor, "suppliers", "edit")
    if not allowed:
        raise SuggestionForbidden("You may not change this suggestion.")


def _check_visible(db: Session, actor: User | str, row: Suggestion) -> None:
    """Enforce tag-limit visibility on polymorphic suggestions (matching inbox_view._visible)."""
    if isinstance(actor, str):
        return
    from app.collaboration.services import inbox_view

    if not inbox_view.visible(db, actor, row):
        raise SuggestionNotFound("That suggestion does not exist.")


def _load_for_action(db: Session, suggestion_id: int, actor: User | str, company_ids) -> Suggestion:
    """Check access before any action reports the suggestion's state or proposal."""
    row = _load(db, suggestion_id, company_ids)
    _check_visible(db, actor, row)
    _may_change(db, actor, row)
    return row


def _lock_entity(db: Session, row: Suggestion):
    """Lock the visible suggestion's record and recheck its company and type."""
    if row.entity_type not in GOVERNANCE_FIELDS:
        raise SuggestionForbidden("Only an asset or a business application can be changed from a suggestion; "
                                  "contracts and connector records are read-only here.")
    model = Asset if row.entity_type == "asset" else BusinessApplication
    entity = db.get(model, row.entity_id, populate_existing=True, with_for_update=True) if row.entity_id is not None else None
    if entity is None or entity.company_id != row.company_id:
        raise SuggestionNotFound("The record this suggestion is about no longer exists.")
    if row.entity_type == "asset":
        if entity_registry.entity_type_for_asset(entity.category) != "asset":
            raise SuggestionNotFound("The record this suggestion is about no longer exists.")
    return entity


def _close(row: Suggestion, status: str, actor: str, now: datetime, reason: str | None = None,
           until: date | None = None) -> str:
    before = row.status
    row.status, row.resolved_by, row.resolved_at, row.updated_at = status, actor, now, now
    row.snoozed_until = until
    if status == "dismissed":
        row.dismiss_reason = (reason or "").strip()[:300] or None
    return before


# ------------------------------------------------------------------ validating values
def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("1", "yes", "true", "on"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("0", "no", "false", "off"):
        return False
    return None


def _value(db: Session, entity_type: str, entity, name: str, raw: object) -> Any:
    """The value to store for one allowlisted field; SuggestionActionError when it is not a valid one."""
    from app.register.services import classification, teams

    if name == "owner_team":
        team = teams.find(db, raw) if isinstance(raw, str) else None
        if team is None:
            raise SuggestionActionError("That owner team does not exist.")
        return team.name if entity_type == "asset" else team.id
    if name == "owner_id":
        user_id = _int(raw)
        user = (db.get(User, user_id, populate_existing=True, with_for_update={"read": True, "of": User})
                if user_id is not None else None)
        if user is None or not user.is_active or user.company_id != entity.company_id:
            raise SuggestionActionError("That owner is not an active person in this company.")
        return user.id
    if name == "criticality":
        level = _int(raw)
        if level is None:
            by_label = {v.lower(): k for k, v in constants.RATING_LABELS.items()}
            level = by_label.get(raw.strip().lower()) if isinstance(raw, str) else None
        if level not in constants.RATING_LABELS:
            raise SuggestionActionError("Criticality must be Low, Medium, High or Critical.")
        return level
    if name == "data_classification":
        current = entity.classification if entity_type == "asset" else entity.data_classification
        text = raw.strip() if isinstance(raw, str) else ""
        if not text or classification.problem(db, text, current):
            raise SuggestionActionError(classification.problem(db, text, current) or "Choose a classification.")
        return text
    if name == "processes_pii":
        flag = _bool(raw)
        if flag is None:
            raise SuggestionActionError("Personal data must be yes or no.")
        return flag
    if name == "suggested_business_app_id":
        app_id = _int(raw)
        app = db.get(BusinessApplication, app_id) if app_id is not None else None
        if app is None or app.company_id != entity.company_id:
            raise SuggestionActionError("That business application does not exist in this company.")
        return app
    raise SuggestionForbidden(f"{name} cannot be changed from a suggestion.")


def _links(db: Session, row: Suggestion, chosen: object) -> list[dict]:
    """The accepted links, each one of those proposed, to a record in the suggestion's company."""
    proposed = [dict(x) for x in ((row.proposed_changes_json or {}).get(LINKS_KEY) or []) if isinstance(x, dict)]
    if chosen is None:
        picked = proposed
    elif isinstance(chosen, list):
        picked = []
        for item in chosen:
            index = _int(item)
            if index is None or not 0 <= index < len(proposed):
                raise SuggestionActionError("That link was not proposed.")
            picked.append(proposed[index])
    else:
        raise SuggestionActionError("That link was not proposed.")
    out = []
    for link in picked:
        target_type, target_id, rel = link.get("target_type"), _int(link.get("target_id")), link.get("relationship_type")
        if target_type == "person" or not entity_registry.is_entity_type(target_type or "") or target_id is None \
                or rel not in constants.EDGE_RELATIONSHIPS:
            raise SuggestionActionError("A proposed link is not valid.")
        if target_id not in entity_registry.get(target_type).existing_ids(db, {target_id}, row.company_id):
            raise SuggestionActionError("A proposed link points at a record that no longer exists in this company.")
        out.append({"target_type": target_type, "target_id": target_id, "relationship_type": rel,
                    "confidence": link.get("confidence")})
    return out


def check_fields(entity_type: str | None, names) -> None:
    """Refuse (403) any field outside the governance allowlist for the entity type."""
    allowed = GOVERNANCE_FIELDS.get(entity_type or "")
    if allowed is None:
        raise SuggestionForbidden("Only an asset or a business application can be changed from a suggestion; "
                                  "contracts and connector records are read-only here.")
    for name in names:
        if name == LINKS_KEY:
            continue
        if name in READ_ONLY_FIELDS:
            raise SuggestionForbidden(f"{name} is kept by a connector or Freshservice and is read-only here.")
        if name not in allowed:
            raise SuggestionForbidden(f"{name} cannot be changed from a suggestion.")


# ------------------------------------------------------------------ the actions
def _snapshot(entity_type: str, entity) -> dict:
    fields = [c for c in GOVERNANCE_FIELDS[entity_type].values() if c != "business_app_link"]
    return {c: getattr(entity, c) for c in fields}


def accept_suggestion(db: Session, suggestion_id: int, actor: User | str, overrides: dict | None = None, *,
                      company_ids=None, now: datetime | None = None, revision=None) -> Suggestion:
    """Apply a pending proposal (with ``overrides`` from Edit & Accept) to its record. Flushes; the caller commits.

    ``overrides`` maps a proposal field to the value the person chose; a blank value (None or "") leaves that field
    out. ``overrides["suggested_links"]`` is the list of proposed link indexes the person kept. Fields the person
    adds must be in the allowlist too."""
    now = now or utcnow()
    who = _actor(actor)
    if (isinstance(actor, User) and type(suggestion_id) is int
            and db.scalar(select(Suggestion.rule_key).where(Suggestion.id == suggestion_id)) == OBSERVED_RULE):
        db.execute(select(Company.id).where(Company.id == actor.company_id).with_for_update()).scalar_one()
    row = _load_for_action(db, suggestion_id, actor, company_ids)
    if _is_legacy(row):
        raise SuggestionConflict("This check has no proposed changes to accept.")
    if row.status not in OPEN:
        raise SuggestionConflict("This suggestion has already been dealt with.")
    if not row.proposed_changes_json:
        raise SuggestionActionError("This suggestion carries no proposed changes to accept.")
    if overrides is not None and not isinstance(overrides, dict):
        raise SuggestionActionError("The changes could not be read.")
    if row.rule_key == OBSERVED_RULE:
        return _accept_observed(db, row, actor, who, overrides, now, revision)
    proposed = {k: v for k, v in (row.proposed_changes_json or {}).items() if k != LINKS_KEY}
    overrides = dict(overrides or {})
    check_fields(row.entity_type, list(proposed) + list(overrides))
    entity = _lock_entity(db, row)
    chosen = {**proposed, **{k: v for k, v in overrides.items() if k != LINKS_KEY}}
    chosen = {k: v for k, v in chosen.items() if v is not None and v != ""}
    links_choice = overrides.get(LINKS_KEY) if LINKS_KEY in overrides else None
    if not chosen and not (row.proposed_changes_json or {}).get(LINKS_KEY):
        raise SuggestionActionError("There is nothing to accept: choose at least one value.")
    with db.begin_nested():
        values = {name: _value(db, row.entity_type, entity, name, raw) for name, raw in chosen.items()}
        links = _links(db, row, links_choice)
        if not values and not links:
            raise SuggestionActionError("There is nothing to accept: choose at least one value.")
        before = _snapshot(row.entity_type, entity)
        had_asset_owner = (
            row.entity_type == "asset"
            and bool(getattr(entity, "owner_id", None) is not None or (getattr(entity, "owner_group", None) or "").strip())
        )
        linked_app = None
        for name, value in values.items():
            column = GOVERNANCE_FIELDS[row.entity_type][name]
            if column == "business_app_link":
                linked_app = value
            else:
                setattr(entity, column, value)
        if row.entity_type == "asset" and "owner_id" in values and entity.owner_id != before.get("owner_id"):
            from app.register.services import assets as asset_service

            asset_service.clear_synced_owner_marks(entity)
        if row.entity_type == "asset" and not had_asset_owner:
            from app.collaboration.services import confirmations

            confirmations.apply_initial_grace(db, entity)
        if linked_app is not None:
            from app.register.services import business_apps

            business_apps.link_asset(db, linked_app, entity)
        for link in links:
            db.execute(pg_insert(EntityLink).values(
                company_id=row.company_id, source_type=row.entity_type, source_id=entity.id,
                target_type=link["target_type"], target_id=link["target_id"],
                relationship_type=link["relationship_type"], origin=constants.EDGE_ORIGIN_MANUAL, confidence=1.0,
                metadata_json={"source": SOURCE, "suggestion_id": row.id, "accepted_by": who,
                               "model_confidence": link["confidence"]},
                first_seen_at=now, last_seen_at=now, status="active",
            ).on_conflict_do_nothing(constraint="uq_entity_links_edge"))
        db.flush()
        changes = audit.diff(before, _snapshot(row.entity_type, entity))
        if linked_app is not None:
            changes["business_application"] = [None, linked_app.name]
        if links:
            changes["links"] = [None, [f"{x['relationship_type']} {x['target_type']} {x['target_id']}" for x in links]]
        changes["source"] = [None, SOURCE]
        label = getattr(entity, "name", "") or f"#{entity.id}"
        audit.record(db, who, "update", AUDIT_TYPE[row.entity_type], entity.id,
                     f"Accepted suggestion {row.id} for {label}", changes=changes)
        edited = sorted(k for k in overrides if k != LINKS_KEY and overrides[k] not in (None, "")
                        and overrides[k] != proposed.get(k))
        status_before = _close(row, "accepted", who, now)
        row.evidence_json = {**(row.evidence_json or {}),
                             "accepted": {"fields": sorted(values), "edited": edited, "links": len(links)}}
        audit.record(db, who, "accept", "suggestion", row.id, f"Accepted: {row.title}"[:500],
                     changes={"status": [status_before, "accepted"], "source": [None, SOURCE],
                              **({"edited": [None, edited]} if edited else {})})
    db.flush()
    return row


OBSERVED_RULE = "observed_connection"
OBSERVED_SOURCE = "observed_connection"


def _accept_observed(db: Session, row: Suggestion, actor: User | str, who: str, overrides: dict | None,
                     now: datetime, revision) -> Suggestion:
    """3.13.0 (#185): accept an observed connection as ``source depends_on target`` with origin ``observed:<origin>``.

    Nothing of the stored proposal is trusted: the pair, its ports, days and origin are read again from the aggregates
    (``observed_connections``) of the suggestion's own company, both assets must be live assets of that company, and
    the actor must be allowed to see both (a tag limit hides what it hides). An existing active dependency between the
    two refuses the accept (409). The edge, the suggestion's status and the audit entries are one savepoint."""
    from app.collaboration.services import relationship_decisions as decisions
    from app.platform import extensions
    from app.platform.services import access, entitlements

    if not entitlements.active_can_write(entitlements.INTELLIGENCE):
        raise SuggestionForbidden("Assizio Intelligence write access is required to accept observed connections.")
    ext = extensions.load()
    pairs_fn = ext.capability("observed.pairs")
    evidence_fn = ext.capability("observed.link_evidence")
    noise_fn = ext.capability("observed.noise_list")
    if not (callable(pairs_fn) and callable(evidence_fn) and callable(noise_fn)):
        raise SuggestionConflict("Observed connections are not available on this installation.")
    if not isinstance(actor, User) or not actor.is_active:
        raise SuggestionForbidden("A reviewer must verify this direction.")
    if overrides:
        raise SuggestionActionError("An observed connection is accepted as it is; there is nothing to edit.")
    link = (row.proposed_changes_json or {}).get("observed_link")
    target_id = _int(link.get("target_asset_id")) if isinstance(link, dict) else None
    if target_id is None or link.get("relationship_type") != "depends_on":
        raise SuggestionActionError("This suggestion carries no proposed link to accept.")
    source = _lock_entity(db, row)
    target = db.get(Asset, target_id)
    if target is None or target.company_id != row.company_id or target.merged_into_asset_id is not None \
            or source.merged_into_asset_id is not None or source.id == target.id \
            or entity_registry.entity_type_for_asset(target.category) != "asset":
        raise SuggestionNotFound("The record this suggestion is about no longer exists.")
    if not isinstance(actor, str):
        limit = access.limit_for(db, actor)
        if limit is not None and target.id not in access.visible_among(db, limit, {target.id}):
            raise SuggestionNotFound("The record this suggestion is about no longer exists.")
    today = today_utc()
    decision = decisions.authorise(db, actor, row, link, (source.id, target.id), today, revision)
    entry = pairs_fn(db, row.company_id, today).get((source.id, target.id))
    if entry is None:
        raise SuggestionConflict("This connection has not been seen in the last 14 days, so there is nothing to accept.")
    info = evidence_fn(entry)
    if (source.lifecycle_stage in constants.INACTIVE_STAGES or target.lifecycle_stage in constants.INACTIVE_STAGES
            or info["days_seen"] < decision.threshold or any(noise_fn(db).drops(p) for p in info["ports"])
            or any(link.get(k) != info[k] for k in ("ports", "origins", "days_seen", "last_seen", "first_seen"))
            or entry.get("acceptance_revision") != link.get("acceptance_revision")):
        raise SuggestionConflict("This observation has changed. Review the proposal again.")
    origin = constants.EDGE_ORIGIN_OBSERVED_PREFIX + info["origin"]
    if info["origin"] not in constants.OBSERVED_CONNECTION_ORIGINS:
        raise SuggestionActionError("This suggestion carries no proposed link to accept.")
    with db.begin_nested():
        clash = db.query(EntityLink).filter(
            EntityLink.company_id == row.company_id, EntityLink.relationship_type == "depends_on",
            EntityLink.source_type == "asset", EntityLink.target_type == "asset", EntityLink.status == "active",
            ((EntityLink.source_id == source.id) & (EntityLink.target_id == target.id))
            | ((EntityLink.source_id == target.id) & (EntityLink.target_id == source.id))).first()
        if clash is not None:
            raise SuggestionConflict("A dependency between these two already exists.")
        decisions.save(db, decision, "accepted", actor_id=actor.id, action="accept",
                       snapshot={"suggestion_id": row.id})
        metadata = {"decision_state": "accepted", "reviewed_origins": info["origins"],
                    "source": OBSERVED_SOURCE, "suggestion_id": row.id, "accepted_by": who, "origin": info["origin"],
                    "band": info["band"], "ports": info["ports"], "processes": info["processes"],
                    "days_seen": info["days_seen"], "window_days": 14, "first_seen": info["first_seen"],
                    "last_seen": info["last_seen"], "last_observed": info["last_seen"], "connections": info["connections"],
                    "fading": False}
        edge = db.query(EntityLink).filter_by(
            company_id=row.company_id, source_type="asset", source_id=source.id, target_type="asset",
            target_id=target.id, relationship_type="depends_on", origin=origin).first()
        if edge is None:
            db.add(EntityLink(company_id=row.company_id, source_type="asset", source_id=source.id, target_type="asset",
                              target_id=target.id, relationship_type="depends_on", origin=origin,
                              confidence=info["confidence"], metadata_json=metadata, first_seen_at=now,
                              last_seen_at=now, status="active"))
        else:  # a stale edge of an earlier acceptance that the connection has revived
            edge.status, edge.confidence, edge.metadata_json, edge.last_seen_at, edge.miss_count = (
                "active", info["confidence"], metadata, now, 0)
        db.flush()
        source_label = getattr(source, "name", "") or f"#{source.id}"
        target_label = getattr(target, "name", "") or f"#{target.id}"
        audit.record(db, who, "update", "asset", source.id, f"Accepted suggestion {row.id}: {source_label} depends on "
                     f"{target_label} (observed)",
                     changes={"links": [None, [f"depends_on asset {target.id}"]], "source": [None, OBSERVED_SOURCE],
                              "origin": [None, origin]})
        before = _close(row, "accepted", who, now)
        row.evidence_json = {**(row.evidence_json or {}), "accepted": {"fields": [], "edited": [], "links": 1}}
        audit.record(db, who, "accept", "suggestion", row.id, f"Accepted: {row.title}"[:500],
                     changes={"status": [before, "accepted"], "source": [None, OBSERVED_SOURCE]})
    db.flush()
    return row


def dismiss_suggestion(db: Session, suggestion_id: int, actor: User | str, reason: str | None = None, *,
                       company_ids=None, revision=None, now: datetime | None = None) -> Suggestion:
    """Dismiss an open suggestion. It is not filed again unless the risk gets worse or clears and comes back
    (a dismissed AI proposal is never asked again). Flushes."""
    now = now or utcnow()
    who = _actor(actor)
    row = _load_for_action(db, suggestion_id, actor, company_ids)
    if revision is not None and str(row.case_revision) != str(revision):
        raise SuggestionConflict("This case has changed. Review it again.")
    if _is_legacy(row):
        raise SuggestionConflict("Dismiss this one on the Suggestions page, where its check lives.")
    if row.status not in OPEN:
        raise SuggestionConflict("This suggestion has already been dealt with.")
    before = _close(row, "dismissed", who, now, reason=reason)
    from app.collaboration.services import operational_cases

    if operational_cases.operational(row):
        operational_cases.record(db, row, who, now, "dismiss", row.dismiss_reason or "Dismissed by reviewer.")
    audit.record(db, who, "dismiss", "suggestion", row.id, f"Dismissed: {row.title}"[:500],
                 changes={"status": [before, "dismissed"], **({"reason": [None, row.dismiss_reason]}
                                                               if row.dismiss_reason else {})})
    db.flush()
    return row


def snooze_suggestion(db: Session, suggestion_id: int, actor: User | str, days: int = DEFAULT_SNOOZE_DAYS, *,
                      company_ids=None, revision=None, today: date | None = None, now: datetime | None = None) -> Suggestion:
    """Hide an open suggestion for ``days`` (1 to 365); it comes back on its own afterwards. Flushes."""
    now, today = now or utcnow(), today or today_utc()
    who = _actor(actor)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_SNOOZE_DAYS:
        raise SuggestionActionError(f"Snooze for 1 to {MAX_SNOOZE_DAYS} days.")
    row = _load_for_action(db, suggestion_id, actor, company_ids)
    if revision is not None and str(row.case_revision) != str(revision):
        raise SuggestionConflict("This case has changed. Review it again.")
    if _is_legacy(row):
        raise SuggestionConflict("Snooze this one on the Suggestions page, where its check lives.")
    if row.status not in OPEN:
        raise SuggestionConflict("This suggestion has already been dealt with.")
    until = today + timedelta(days=days)
    before = _close(row, "snoozed", who, now, until=until)
    from app.collaboration.services import operational_cases

    if operational_cases.operational(row):
        operational_cases.record(db, row, who, now, "snooze", f"Reminder deferred until {until.isoformat()}.")
    audit.record(db, who, "snooze", "suggestion", row.id, f"Snoozed until {until.isoformat()}: {row.title}"[:500],
                 changes={"status": [before, "snoozed"], "snoozed_until": [None, until.isoformat()]})
    db.flush()
    return row


__all__ = ["GOVERNANCE_FIELDS", "READ_ONLY_FIELDS", "SuggestionActionError", "SuggestionConflict",
           "SuggestionForbidden", "SuggestionNotFound", "accept_suggestion", "check_fields", "dismiss_suggestion",
           "snooze_suggestion"]
