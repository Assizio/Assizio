"""What the Suggestions inbox page shows (3.12.0, #522 Phase 3, Slice 3C): the stored suggestions a reader may see,
split into the four tabs, with the diff, evidence and links each card needs.

Reads only. The tabs:
- ``open``: every open suggestion (pending, or snoozed with the snooze over), both tiers.
- ``critical``: open Tier 1 risks of critical or high severity.
- ``ai``: open Tier 2 AI enrichment proposals.
- ``resolved``: accepted, dismissed and auto-resolved in the last ``RESOLVED_DAYS`` days, and snoozes still running.

Visibility follows the Suggestions page (app/collaboration/services/suggestions.py ``can_view``): access findings
need the identity view, records need the assets view, and a person limited by tag sees only the assets their limit
allows (and no other records' suggestions).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app import constants
from app.collaboration.services import suggestion_actions, suggestions
from app.collaboration.services.suggestion_inbox import SEVERITY_ORDER, as_dict
from app.collaboration.services.suggestion_rules import (
    directory_people, directory_subject_companies, rule_label, source_module,
)
from app.ids import MAX_ID
from app.models import Asset, BusinessApplication, BusinessApplicationAsset, Suggestion, Team, User
from app.platform.services import access, entitlements

VIEWS = (("open", "All open"), ("critical", "Critical risks"), ("ai", "AI proposals"),
         ("resolved", "Resolved / snoozed"))
RESOLVED_DAYS = 90
FETCH_CAP = 1000
PAGE_CAP = 100
MAX_OWNER_CHOICES = 300
WITHHELD = "This finding also involves records outside your access, so its details are not shown here."
SEVERITY_BADGE = {"critical": "bad", "high": "warn", "medium": "info", "low": "muted", "info": "muted"}
SEVERITY_LABEL = {"critical": "Critical", "high": "High", "medium": "Medium", "low": "Low", "info": "Info"}
STATUS_LABEL = {"pending": "Open", "snoozed": "Snoozed", "accepted": "Accepted", "dismissed": "Dismissed",
                "auto_resolved": "Resolved on its own"}
FIELD_LABEL = {"owner_team": "Owner team", "owner_id": "Owner", "criticality": "Criticality",
               "data_classification": "Classification", "processes_pii": "Personal data",
               "suggested_business_app_id": "Business application"}
EVIDENCE_SKIP = {"internal_url", "explorer_url", "explore_page_url", "external_links", "entity_label", "signal_keys",
                 "field_confidence", "current", "accepted", "legacy_dismissal_id", "migrated_from_dismissal_id",
                 "page_url", "model_discarded", "feed_completeness_note", "auto_close_blocked", "step",
                 "service_desk_template", "directory_tenants", "directory_assets"}

RECHECK_OUTCOME_LABEL = {
    "still_open": "Still open",
    "cleared": "Cleared",
    "kept_open_incomplete": "Kept open — incomplete feed",
    "kept_open_stale": "Kept open — stale feed",
    "not_supported": "Manual review required",
}


def _is_open(row: Suggestion, today: date) -> bool:
    return row.status == "pending" or (row.status == "snoozed" and row.snoozed_until is not None
                                       and row.snoozed_until <= today)


def view_of(row: Suggestion, today: date) -> set[str]:
    if not _is_open(row, today):
        return {"resolved"}
    out = {"open"}
    if row.tier == "ai_enrichment":
        out.add("ai")
    if row.severity in ("critical", "high"):
        out.add("critical")
    return out


def observed_target(row):
    link = (row.proposed_changes_json or {}).get("observed_link")
    target = link.get("target_asset_id") if isinstance(link, dict) else None
    return target if type(target) is int and 0 < target <= 2147483647 else None


def visible_exposure_cases(db: Session, user: User, links: dict[int, Any]) -> set[int]:
    """Map stored case IDs to live finding access, for both Inbox rows and assistant results."""
    from app.platform import extensions

    valid = {case: key for case, key in links.items() if type(key) is int and 0 < key <= MAX_ID}
    if not valid or not entitlements.active_can_read(entitlements.INTELLIGENCE):
        return set()
    visible_exposures = extensions.load().capability("exposures.visible")
    if not callable(visible_exposures):
        return set()
    allowed = visible_exposures(db, user, set(valid.values()))
    return {case for case, key in valid.items() if key in allowed}


def _visible(db: Session, user: User, rows: list[Suggestion]) -> list[Suggestion]:
    from app.platform.services import entity_hydrators, permissions
    from app.register.services.search_scope import scope_for

    scope = scope_for(user)
    see_identity = suggestions.can_view(db, user, suggestions.IDENTITY_KIND)
    see_dpa = permissions.can(db, user, "suppliers", "edit")
    installed, limit = access.installed_for(db, user)
    if not installed:
        limit = access.limit_for(db, user)
    if limit == frozenset():
        return []
    rows = [r for r in rows if r.company_id == user.company_id
            and (not (module := source_module(r.rule_key, r.tier)) or entitlements.active_can_read(module))]
    people = directory_people(db, ((r.id, r.rule_key, r.subject_key, r.evidence_json or {}) for r in rows))
    if people:
        rows = [r for r in rows if people.get(r.id, r.company_id) == r.company_id]
    accounts = directory_subject_companies(db, (r.subject_key for r in rows))
    if accounts:
        rows = [r for r in rows if accounts.get(r.subject_key, r.company_id) == r.company_id]
    links = {r.id: (r.evidence_json or {}).get("exposure_id") for r in rows if r.rule_key == suggestion_actions.EXPOSURE_RULE}
    if links:
        allowed = visible_exposure_cases(db, user, links)
        rows = [r for r in rows if r.id not in links or r.id in allowed]
    asset_ids = {r.entity_id for r in rows if r.entity_type in ("asset", "certificate") and r.entity_id is not None}
    targets = {r.id: observed_target(r) for r in rows if r.rule_key == suggestion_actions.OBSERVED_RULE}
    asset_ids.update(i for i in targets.values() if i is not None)
    query = select(Asset.id).where(Asset.company_id == user.company_id, Asset.id.in_(asset_ids))
    if limit is not None:
        query = query.where(access.asset_clause(limit))
    shown_assets = set(db.scalars(query)) if asset_ids else set()
    out = []
    for r in rows:
        signals = set((r.evidence_json or {}).get("signal_keys") or [])
        if r.id in targets and targets[r.id] not in shown_assets:
            continue
        if r.entity_type is None:
            if r.rule_key == suggestion_actions.EXPOSURE_RULE or source_module(r.rule_key, r.tier) == entitlements.IDENTITY:
                if limit is None and see_identity:
                    out.append(r)
            elif limit is None and permissions.can(db, user, "assets", "view"):
                out.append(r)
            continue
        if source_module(r.rule_key, r.tier) == entitlements.IDENTITY and not see_identity:
            continue
        if "dpa_missing" in signals and not see_dpa:
            continue
        if not entity_hydrators.type_visible(scope, r.entity_type):
            continue
        if r.entity_type in ("asset", "certificate"):
            if r.entity_id in shown_assets:
                out.append(r)
        elif limit is None:
            out.append(r)
    return out


def visible(db: Session, user: User, row: Suggestion) -> bool:
    """Whether the list would show ``user`` this suggestion: the check for a page or action on one case."""
    return bool(_visible(db, user, [row]))


def fetch(db: Session, user: User, today: date, now: datetime, *, ai=False, open_only=False, stream=False):
    since = now - timedelta(days=RESOLVED_DAYS)
    query = select(Suggestion).where(Suggestion.company_id == user.company_id)
    if not ai or not entitlements.active_can_read(entitlements.INTELLIGENCE):
        query = query.where(Suggestion.tier == "deterministic")
    if open_only:
        query = query.where(or_(Suggestion.status == "pending", (Suggestion.status == "snoozed")
                                & (Suggestion.snoozed_until <= today)))
    else:
        query = query.where(or_(Suggestion.status.in_(("pending", "snoozed")), Suggestion.resolved_at >= since))
    query = query.order_by(SEVERITY_ORDER.desc(), Suggestion.created_at.desc(), Suggestion.id.desc())
    # Hidden records must never truncate the viewer's list.
    def shown():
        with db.scalars(query.execution_options(yield_per=FETCH_CAP)) as rows:
            for batch in rows.partitions(FETCH_CAP):
                yield from _visible(db, user, list(batch))

    return shown() if stream else list(shown())


# ------------------------------------------------------------------ the cards
class Choices:
    """The values Edit & Accept offers, worked out once per page."""

    def __init__(self, db: Session, rows: list[Suggestion], user: User | None = None):
        from app.platform.services import permissions
        from app.register.services import classification

        self.db = db
        self.teams = [t.name for t in db.execute(select(Team).order_by(Team.name)).scalars()]
        self.classifications = classification.active_names(db)
        if user is not None and not permissions.can(db, user, "people", "view"):
            self.people: list[tuple[int, str]] = []
        else:
            wanted_owners = {int(v) for r in rows for k, v in (r.proposed_changes_json or {}).items()
                             if k == "owner_id" and isinstance(v, int) and not isinstance(v, bool)}
            people = db.execute(select(User).where(User.is_active.is_(True))
                                .order_by(User.display_name, User.email).limit(MAX_OWNER_CHOICES)).scalars().unique().all()
            listed = {u.id for u in people}
            extra = sorted(wanted_owners - listed)
            if extra:
                people = list(people) + list(db.execute(select(User).where(User.id.in_(extra))).scalars().unique())
            self.people = [(u.id, u.display_name or u.email) for u in people]
        self._apps: dict[int, list[tuple[int, str]]] = {}

    def apps(self, company_id: int) -> list[tuple[int, str]]:
        if company_id not in self._apps:
            self._apps[company_id] = [(a.id, a.name) for a in self.db.execute(
                select(BusinessApplication).where(BusinessApplication.company_id == company_id,
                                                  BusinessApplication.status != "decommissioned")
                .order_by(BusinessApplication.name)).scalars()]
        return self._apps[company_id]

    def options(self, name: str, company_id: int) -> list[tuple[str, str]]:
        if name == "owner_team":
            return [(t, t) for t in self.teams]
        if name == "owner_id":
            return [(str(i), label) for i, label in self.people]
        if name == "criticality":
            return [(str(k), v) for k, v in constants.RATING_LABELS.items()]
        if name == "data_classification":
            return [(c, c) for c in self.classifications]
        if name == "processes_pii":
            return [("yes", "Yes"), ("no", "No")]
        if name == "suggested_business_app_id":
            return [(str(i), label) for i, label in self.apps(company_id)]
        return []


def _text(db: Session, name: str, value: Any, names: dict[int, str]) -> str:
    if value is None or value == "" or value == []:
        return "Not set"
    if name == "owner_id":
        return names.get(int(value), f"Person {value}")
    if name == "criticality":
        return constants.RATING_LABELS.get(int(value), str(value)) if str(value).isdigit() else str(value)
    if name == "processes_pii":
        return "Yes" if value else "No"
    if name == "suggested_business_app_id":
        if isinstance(value, list):
            return ", ".join(value) if value else "Not set"
        app = db.get(BusinessApplication, int(value))
        return app.name if app is not None else f"Application {value}"
    return str(value)


def _current(db: Session, row: Suggestion) -> dict[str, Any]:
    """The record's values now, for the fields a proposal covers."""
    if row.entity_type == "asset":
        e = db.get(Asset, row.entity_id)
        if e is None:
            return {}
        apps = [n for (n,) in db.execute(select(BusinessApplication.name).join(
            BusinessApplicationAsset, BusinessApplicationAsset.application_id == BusinessApplication.id)
            .where(BusinessApplicationAsset.asset_id == e.id).order_by(BusinessApplication.name))]
        return {"owner_id": e.owner_id, "owner_team": e.owner_group, "criticality": e.criticality,
                "data_classification": e.classification, "processes_pii": bool(e.contains_personal_data),
                "suggested_business_app_id": apps}
    if row.entity_type == "business_app":
        e = db.get(BusinessApplication, row.entity_id)
        if e is None:
            return {}
        team = db.get(Team, e.owner_team_id) if e.owner_team_id else None
        return {"owner_id": e.owner_id, "owner_team": team.name if team else None, "criticality": e.criticality,
                "data_classification": e.data_classification, "processes_pii": bool(e.processes_pii)}
    return {}


def _selected(name: str, value: Any) -> str:
    if name == "processes_pii":
        return "yes" if value else "no"
    return "" if value is None else str(value)


def _evidence(item: dict) -> list[tuple[str, str]]:
    out = []
    for key, value in (item.get("evidence") or {}).items():
        if key in EVIDENCE_SKIP or value in (None, "", [], {}):
            continue
        if isinstance(value, (list, tuple)):
            if not all(isinstance(v, (str, int, float)) for v in value):
                continue
            value = ", ".join(str(v) for v in value[:12])
        elif isinstance(value, dict):
            if not all(isinstance(v, (str, int, float, bool)) for v in value.values()):
                continue
            value = ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in list(value.items())[:12])
        elif isinstance(value, bool):
            value = "Yes" if value else "No"
        out.append((key.replace("_", " ").capitalize(), str(value)[:300]))
    return out


def card(db: Session, user: User, row: Suggestion, today: date, choices: Choices, names: dict[int, str],
         may_send: bool = False) -> dict:
    item = as_dict(row)
    evidence = item.get("evidence") or {}
    is_open = _is_open(row, today)
    try:
        suggestion_actions._may_change(db, user, row)
        may_edit = True
        may_act = is_open
    except suggestion_actions.SuggestionActionError:
        may_edit = may_act = False
    proposed = {k: v for k, v in (row.proposed_changes_json or {}).items() if k != "suggested_links"}
    applies = row.entity_type in suggestion_actions.GOVERNANCE_FIELDS and bool(row.proposed_changes_json)
    confidences = evidence.get("field_confidence") or {}
    current = _current(db, row) if proposed and is_open else (evidence.get("current") or {})
    diff = []
    for name, value in proposed.items():
        if name not in FIELD_LABEL:
            continue
        conf = confidences.get(name)
        diff.append({"name": name, "label": FIELD_LABEL[name],
                     "current": _text(db, name, current.get(name), names),
                     "proposed": _text(db, name, value, names),
                     "confidence": int(round(conf * 100)) if isinstance(conf, (int, float)) else None,
                     "options": choices.options(name, row.company_id) if may_act else [],
                     "selected": _selected(name, value)})
    links = []
    for index, link in enumerate((row.proposed_changes_json or {}).get("suggested_links") or []):
        if isinstance(link, dict):
            conf = link.get("confidence")
            links.append({"index": index, "text": f"{str(link.get('relationship_type', '')).replace('_', ' ')} "
                                                  f"{str(link.get('target_type', '')).replace('_', ' ')} "
                                                  f"{link.get('target_id')}",
                          "confidence": int(round(conf * 100)) if isinstance(conf, (int, float)) else None})
    def _safe_href(raw: object) -> str | None:
        if not isinstance(raw, str):
            return None
        if raw.startswith("https://") or (raw.startswith("/") and not raw.startswith("//")):
            # Evidence stored while a commercial module was licensed can name a page it no longer serves (#1006).
            return raw if raw.startswith("https://") or entitlements.active_path_allowed(raw) else None
        return None

    explore = _safe_href(evidence.get("explore_page_url"))
    completeness = row.evidence_completeness or "complete"
    feed_note = str(evidence.get("feed_completeness_note") or "")
    if not feed_note and completeness != "complete":
        feed_note = (
            "Kept open — latest sync is stale. Finding will not auto-close until fresh data arrives."
            if completeness == "stale_feed"
            else "Kept open — latest sync was incomplete. Finding will not auto-close until complete evidence arrives."
        )
    return {
        "may_edit": may_edit,
        "observed": row.rule_key == suggestion_actions.OBSERVED_RULE,
        "version": row.updated_at.isoformat(),
        "acceptance_revision": ((row.proposed_changes_json or {}).get("observed_link") or {}).get("acceptance_revision"),
        "id": row.id, "rule_key": row.rule_key, "title": row.title, "rationale": row.rationale, "tier": row.tier,
        "is_ai": row.tier == "ai_enrichment", "rule_label": "AI proposal" if row.tier == "ai_enrichment"
        else rule_label(row.rule_key), "severity": row.severity, "severity_label": SEVERITY_LABEL.get(row.severity,
                                                                                                  row.severity),
        "severity_badge": SEVERITY_BADGE.get(row.severity, "muted"), "status": row.status,
        "status_label": STATUS_LABEL.get(row.status, row.status),
        "confidence": int(round(row.confidence * 100)) if row.tier == "ai_enrichment" and row.confidence is not None
        else None,
        "entity_label": item.get("entity_label") or (f"{row.entity_type} {row.entity_id}" if row.entity_type else ""),
        "internal_url": _safe_href(item.get("internal_url")), "explore_url": explore,
        "external_links": [x for x in item.get("external_links") or []
                           if isinstance(x, dict) and _safe_href(x.get("url"))][:6],
        "signal_keys": item.get("signal_keys") or [], "evidence": _evidence(item), "diff": diff, "links": links,
        "is_open": is_open, "may_act": may_act, "can_accept": may_act and applies,
        "can_recheck": may_act and row.tier == "deterministic",
        "last_rechecked_at": row.last_rechecked_at,
        "recheck_outcome": row.recheck_outcome or "",
        "recheck_outcome_label": RECHECK_OUTCOME_LABEL.get(row.recheck_outcome or "", ""),
        "auto_close_policy": row.auto_close_policy or "safe_when_complete",
        "evidence_completeness": completeness,
        "feed_completeness_note": feed_note,
        # 3.13.0 (#218) + Wave 17: any open deterministic asset finding can go to the service desk when may_send is granted.
        "send_template": (str(evidence.get("service_desk_template") or "review") if may_send and is_open
                          and row.tier == "deterministic" and row.entity_type == "asset" else ""),
        "entity_id": row.entity_id,
        "snoozed_until": row.snoozed_until.isoformat() if row.snoozed_until else "",
        "resolved_by": row.resolved_by or "", "resolved_at": row.resolved_at, "dismiss_reason": row.dismiss_reason or "",
    }


def build(db: Session, user: User, view: str, today: date, now: datetime, tier: str = "",
          severity: str = "") -> dict:
    view = view if view in dict(VIEWS) else "open"
    rows = fetch(db, user, today, now)
    counts = {key: 0 for key, _ in VIEWS}
    chosen = []
    for row in rows:
        views = view_of(row, today)
        for key in views:
            counts[key] += 1
        if view in views and (not tier or row.tier == tier) and (not severity or row.severity == severity):
            chosen.append(row)
    return cards_for(db, user, today, chosen) | {"view": view, "views": VIEWS, "counts": counts}


def withheld_row_ids(db: Session, user: User, rows: list[Suggestion]) -> set[int]:
    """#1009: row IDs whose stored rationale/text names a related record outside ``user``'s tag limit."""
    if not rows:
        return set()
    installed, limit = access.installed_for(db, user)
    if not installed:
        limit = access.limit_for(db, user)
    if limit is None:
        return set()
    related = {row.id: {(x.get("entity_type"), x.get("entity_id")) for x in (row.evidence_json or {}).get("related") or []
                        if isinstance(x, dict)} for row in rows}
    ids = {i for refs in related.values() for kind, i in refs if kind in ("asset", "certificate") and isinstance(i, int)}
    seen = access.visible_among(db, limit, ids) if ids else set()
    return {
        row.id
        for row in rows
        if any(kind not in ("asset", "certificate") or i not in seen for kind, i in related[row.id])
    }


def _withhold_names(db: Session, user: User, rows: list[Suggestion], cards: list[dict]) -> None:
    """#1009: replace stored rationale with WITHHELD when any related record is hidden from ``user``."""
    hidden = withheld_row_ids(db, user, rows)
    if not hidden:
        return
    for row, item in zip(rows, cards):
        if row.id in hidden:
            item["rationale"] = WITHHELD


def cards_for(db, user, today, chosen, offset=0, *, include_owner_choices: bool = False):
    shown = chosen[offset:offset + PAGE_CAP]
    choices = Choices(db, shown, user=user)
    names = dict(choices.people)
    from app.platform.services import permissions

    may_send = permissions.may_send_records(db, user)
    from app.collaboration.services import operational_cases

    cards = [card(db, user, r, today, choices, names, may_send) for r in shown]
    from app.collaboration.services import evidence_reviews

    _withhold_names(db, user, shown, cards)
    operational_cases.decorate(db, user, shown, cards, include_owner_choices=include_owner_choices)
    evidence_reviews.decorate(db, user, today, shown, cards)
    return {"total": len(chosen), "shown": len(shown), "cards": cards, "may_link": may_send}


__all__ = ["VIEWS", "build", "card", "fetch", "view_of", "visible"]
