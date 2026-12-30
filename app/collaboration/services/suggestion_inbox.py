"""The governance inbox store (3.12.0, #522 Phase 3, Slice 3B): the idempotent evaluator and the read helper.

``evaluate`` runs the Tier 1 rules (app/collaboration/services/suggestion_rules.py) for each company and keeps the
``suggestions`` table in step with what they find. ``list_suggestions`` is the one read the Phase 3 MCP tool
(Slice 3A) and the inbox (Slice 3C) call.

The lifecycle, per company and fingerprint (``<rule>:<entity type>:<id>``, #522 invariant 5):
- Found and no row yet, or the last row was auto-resolved: a new ``pending`` row.
- Found and the open row is ``pending``: its title, rationale, severity and ``evidence_json`` are refreshed in place.
  A re-run never adds a second row (and a partial unique index refuses one).
- Found and the open row is ``snoozed``: kept snoozed (evidence refreshed) until ``snoozed_until`` has passed, then
  back to ``pending``.
- Found and the last row is ``dismissed`` or ``accepted``: left alone while the risk is no worse; a new ``pending``
  row opens when the severity rises above the one dismissed, or when the condition had cleared (``evidence_json``
  ``cleared_at``) and has come back.
- Not found: an open (``pending`` or ``snoozed``) row turns ``auto_resolved``; a dismissed or accepted row is marked
  ``cleared_at`` so a later return counts as new.
- The eight legacy checks keep their dismissals in ``suggestion_dismissals`` (the suggestions page writes them): while
  one suppresses a check, its row is ``dismissed`` or ``snoozed`` with that reason; once it no longer does (facts
  changed, snooze ended, brought back), the row opens again, as the page shows it again.

Only the rules that ran are touched, and only ``tier = "deterministic"`` rows; AI proposals (Slice 3C) never are.
Every entity is checked against the entity registry in the company (supplier, team and location are shared) before a
row is written, so a rule can never file a suggestion in the wrong tenant.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.collaboration.services import suggestion_rules as tier1
from app.collaboration.services.suggestion_rules import SEVERITY_RANK, Candidate, Run
from app.models import Company, Suggestion, today_utc, utcnow
from app.platform.services import entity_registry

TIERS = ("deterministic", "ai_enrichment")
STATUSES = ("pending", "accepted", "dismissed", "snoozed", "auto_resolved")
OPEN_STATUSES = ("pending", "snoozed")
EVALUATOR = "system:suggestion-evaluator"
MAX_LIMIT = 50
DEFAULT_LIMIT = 25


class SuggestionQueryError(ValueError):
    """A refused ``list_suggestions`` argument; the message is safe to show (and to hand to an assistant)."""


@dataclass
class EvaluationResult:
    created: int = 0
    updated: int = 0
    resurfaced: int = 0
    suppressed: int = 0
    auto_resolved: int = 0
    skipped: int = 0  # candidates whose entity is not in the company

    def add(self, other: EvaluationResult) -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))


# ------------------------------------------------------------------ evaluating
def evaluate(db: Session, company_id: int | None = None, *, today: date | None = None, now: datetime | None = None,
             rule_keys: Iterable[str] | None = None, legacy_base: list | None = None) -> EvaluationResult:
    """Run the Tier 1 rules for one company (or every company) and bring its suggestions up to date. Flushes.
    ``legacy_base`` is the legacy checks' estate-wide list when the caller has already worked it out (the weekly
    digest), so it is not worked out twice."""
    from app.platform.services import access

    today, now = today or today_utc(), now or utcnow()
    every = tier1.rules(write=True)
    chosen = list(every) if rule_keys is None else list(rule_keys)
    unknown = [k for k in chosen if k not in every]
    if unknown:
        raise KeyError(f"unknown suggestion rules: {unknown}")
    with access.unlimited(db):
        companies = ([int(company_id)] if company_id is not None
                     else list(db.execute(select(Company.id).order_by(Company.id)).scalars()))
        run = Run(db, today, now, legacy_base=legacy_base)
        total = EvaluationResult()
        for cid in companies:
            found: list[Candidate] = []
            for key in chosen:
                found += every[key].evaluate(run, cid)
            total.add(_apply(db, run, cid, chosen, found))
        db.flush()
    return total


def _valid(db: Session, company_id: int, found: list[Candidate]) -> tuple[list[Candidate], int]:
    """The candidates whose entity is a registry type that exists in the company: one query per type."""
    by_type: dict[str, set[int]] = defaultdict(set)
    for c in found:
        if c.entity_type is not None and c.entity_id is not None:
            by_type[c.entity_type].add(int(c.entity_id))
    exists = {t: entity_registry.get(t).existing_ids(db, ids, company_id) if entity_registry.is_entity_type(t) else set()
              for t, ids in by_type.items()}
    ok = [c for c in found if (c.entity_type is None and c.subject_key) or
          (c.entity_type is not None and c.entity_id is not None
           and int(c.entity_id) in exists.get(c.entity_type, ()))]
    return ok, len(found) - len(ok)


def _dedupe(found: list[Candidate]) -> dict[str, Candidate]:
    out: dict[str, Candidate] = {}
    for c in found:
        prev = out.get(c.fingerprint)
        if prev is None or SEVERITY_RANK[c.severity] > SEVERITY_RANK[prev.severity]:
            out[c.fingerprint] = c
    return out


def _evidence(run: Run, c: Candidate) -> dict:
    """The candidate's evidence plus the links every suggestion carries (#522 invariant 4)."""
    from app.platform import extensions

    evidence = dict(c.evidence)
    links = list(evidence.pop("external_links", []))
    if c.ref is not None:
        info = run.hydrate([c.ref]).get(c.ref)
        evidence["entity_label"] = info.label if info is not None else None
        evidence["internal_url"] = entity_registry.detail_url(*c.ref)
        ref_links_fn = extensions.load().capability("explorer.ref_links")
        if callable(ref_links_fn):
            evidence.update(ref_links_fn(c.ref))
        links += list(info.external_links) if info is not None else []
    elif evidence.get("page_url"):
        evidence["internal_url"] = evidence["page_url"]
    seen, unique = set(), []
    for link in links:
        if link and link.get("url") and link["url"] not in seen:
            seen.add(link["url"])
            unique.append(dict(link))
    evidence["external_links"] = unique
    evidence.setdefault("signal_keys", [])
    return evidence


def _new_row(company_id: int, c: Candidate, evidence: dict, now: datetime) -> Suggestion:
    return Suggestion(company_id=company_id, tier="deterministic", rule_key=c.rule_key, fingerprint=c.fingerprint,
                      severity=c.severity, entity_type=c.entity_type, entity_id=c.entity_id,
                      subject_key=c.subject_key, title=c.title[:300], rationale=c.rationale, evidence_json=evidence,
                      proposed_changes_json=c.proposed_changes, confidence=c.confidence, status="pending",
                      created_at=now, updated_at=now)


def _refresh(row: Suggestion, c: Candidate, evidence: dict, now: datetime) -> None:
    row.title, row.rationale, row.severity = c.title[:300], c.rationale, c.severity
    row.evidence_json, row.proposed_changes_json, row.confidence = evidence, c.proposed_changes, c.confidence
    row.updated_at = now


def _set_legacy_state(row: Suggestion, c: Candidate, evidence: dict, now: datetime) -> None:
    state = c.legacy_state
    _refresh(row, c, {**evidence, "legacy_dismissal_id": state.dismissal_id}, now)
    row.status, row.snoozed_until = state.status, state.until
    row.dismiss_reason, row.resolved_by, row.resolved_at = state.reason[:300], state.by[:254] or None, state.at


def _from_legacy(row: Suggestion) -> bool:
    return bool((row.evidence_json or {}).get("legacy_dismissal_id"))


def _apply(db: Session, run: Run, company_id: int, rule_keys: list[str], found: list[Candidate]) -> EvaluationResult:
    result = EvaluationResult()
    found, result.skipped = _valid(db, company_id, found)
    if "observed_connection" in rule_keys:
        from app.collaboration.services import relationship_decisions

        pairs = {c.fingerprint: (c.entity_id, c.proposed_changes["observed_link"]["target_asset_id"])
                 for c in found if c.rule_key == "observed_connection"}
        current = relationship_decisions.decisions_for_pairs(db, company_id, pairs.values())
        blocked = {pair for pair, d in current.items() if d.state == "excluded"}
        found = [c for c in found if pairs.get(c.fingerprint) not in blocked]
    wanted = _dedupe(found)
    run.hydrate([c.ref for c in wanted.values() if c.ref is not None])
    rows = db.execute(select(Suggestion).where(
        Suggestion.company_id == company_id, Suggestion.tier == "deterministic",
        Suggestion.rule_key.in_(rule_keys)).order_by(Suggestion.id).with_for_update()
        .execution_options(populate_existing=True)).scalars().all()
    latest: dict[str, Suggestion] = {}
    for row in rows:
        latest[row.fingerprint] = row  # ordered by id: the newest wins
    now, today = run.now, run.today
    for fp, c in wanted.items():
        row = latest.get(fp)
        evidence = _evidence(run, c)
        if c.legacy_state is not None:  # the suggestions page holds a dismissal that still applies
            if row is not None and row.status in ("pending", "snoozed", "dismissed"):
                _set_legacy_state(row, c, evidence, now)
                result.suppressed += 1
            else:
                row = _new_row(company_id, c, evidence, now)
                _set_legacy_state(row, c, evidence, now)
                db.add(row)
                result.created += 1
            continue
        if row is None or row.status == "auto_resolved":
            db.add(_new_row(company_id, c, evidence, now))
            result.created += 1
        elif row.status == "pending":
            _refresh(row, c, evidence, now)
            result.updated += 1
        elif row.status == "snoozed":
            if (c.legacy and _from_legacy(row)) or row.snoozed_until is None or row.snoozed_until <= today:
                _refresh(row, c, evidence, now)
                row.status, row.snoozed_until = "pending", None
                row.resolved_by = row.resolved_at = row.dismiss_reason = None
                result.resurfaced += 1
            else:
                _refresh(row, c, {**evidence, **{k: v for k, v in (row.evidence_json or {}).items()
                                                 if k == "legacy_dismissal_id"}}, now)
                result.suppressed += 1
        else:  # dismissed or accepted
            before = row.evidence_json or {}
            worse = SEVERITY_RANK[c.severity] > SEVERITY_RANK.get(row.severity, 0)
            returned = bool(before.get("cleared_at"))
            lifted = c.legacy and row.status == "dismissed" and _from_legacy(row)
            # 3.13.0 (#185): a rule may say a dismissal lasts a set number of days (observed connections: 90).
            days = getattr(tier1.rules().get(c.rule_key), "dismiss_days", None)
            expired = bool(days and row.status == "dismissed" and row.resolved_at is not None
                           and row.resolved_at <= now - timedelta(days=days))
            if worse or returned or lifted or expired:
                evidence = {**evidence, "previous_suggestion_id": row.id,
                            "reopened_because": "worse" if worse else "returned" if returned
                            else "dismissal_lifted" if lifted else "dismissal_ended"}
                db.add(_new_row(company_id, c, evidence, now))
                result.resurfaced += 1
            else:
                result.suppressed += 1
    # #115: prefetch unverified security & stale software posture states in two batched queries (never N+1)
    # so open vulnerability/posture suggestions never auto-close when source evidence is missing, incomplete, or stale.
    candidates_for_guard: dict[str, tuple[Suggestion, set[str]]] = {}
    for fp, row in latest.items():
        if fp in wanted:
            continue
        needs_transition = row.status in OPEN_STATUSES or (
            row.status in ("dismissed", "accepted") and not (row.evidence_json or {}).get("cleared_at")
        )
        if not needs_transition or row.entity_type not in ("asset", "certificate") or row.entity_id is None:
            continue
        sig_keys = set((row.evidence_json or {}).get("signal_keys") or ())
        sec_sigs = sig_keys & {"critical_vulns", "eos_software"}
        if sec_sigs or row.rule_key in ("critical_vulns", "eos_software") or (
            row.rule_key == "compound_pii_risk" and not sig_keys
        ):
            candidates_for_guard[fp] = (row, sec_sigs)

    unverified_sec: dict[int, dict[str, str]] = {}
    stale_posture_assets: set[int] = set()
    guard_assets: dict[int, tuple[str | None, int | None, bool]] = {}
    if candidates_for_guard:
        from app import constants
        from app.connectors.services import device_security
        from app.models import Asset, DeviceSoftwarePosture

        guard_asset_ids = sorted(
            {int(row.entity_id) for row, _ in candidates_for_guard.values() if row.entity_id is not None}
        )
        for aid, stage, merged_into, has_pii in db.execute(
            select(Asset.id, Asset.lifecycle_stage, Asset.merged_into_asset_id, Asset.contains_personal_data).where(
                Asset.company_id == company_id,
                Asset.id.in_(guard_asset_ids),
            )
        ).all():
            guard_assets[int(aid)] = (stage, merged_into, bool(has_pii))
        active_guard_ids = [
            aid
            for aid, (stage, merged_into, _has_pii) in guard_assets.items()
            if stage not in constants.INACTIVE_STAGES and merged_into is None
        ]
        if active_guard_ids:
            unverified_sec = device_security.unverified_by_asset(db, active_guard_ids, now=now)
            stale_posture_assets = {
                int(aid)
                for (aid,) in db.execute(
                    select(DeviceSoftwarePosture.asset_id)
                    .where(
                        DeviceSoftwarePosture.company_id == company_id,
                        DeviceSoftwarePosture.asset_id.in_(sorted(active_guard_ids)),
                        DeviceSoftwarePosture.sync_status != "active",
                    )
                    .distinct()
                ).all()
            }

    # #632: never auto-close open coverage_policy_gap cases OR stamp cleared_at on dismissed/accepted ones
    # while that policy's feed is withholding conclusions (unless the asset itself was retired or merged).
    withheld_policies: dict[int, str] = {}
    policy_gap_asset_ids: set[int] = set()
    for fp, row in latest.items():
        if fp in wanted or row.rule_key != "coverage_policy_gap":
            continue
        if row.status in OPEN_STATUSES or (
            row.status in ("dismissed", "accepted") and not (row.evidence_json or {}).get("cleared_at")
        ):
            if row.entity_type == "asset" and row.entity_id is not None:
                policy_gap_asset_ids.add(int(row.entity_id))
    active_policy_gap_assets: set[int] = set()
    if policy_gap_asset_ids:
        from app import constants
        from app.models import Asset

        cached = getattr(run, "_withheld_policy_states", None)
        if isinstance(cached, dict) and company_id in cached:
            withheld_policies = cached[company_id]
        else:
            from app.platform import extensions

            withheld_fn = extensions.load().capability("coverage.withheld_policy_states")
            if callable(withheld_fn):
                withheld_policies = withheld_fn(db, company_id, now) or {}
        if withheld_policies:
            active_policy_gap_assets = {
                int(aid)
                for (aid,) in db.execute(
                    select(Asset.id).where(
                        Asset.company_id == company_id,
                        Asset.id.in_(sorted(policy_gap_asset_ids)),
                        Asset.lifecycle_stage.notin_(constants.INACTIVE_STAGES),
                        Asset.merged_into_asset_id.is_(None),
                    )
                ).all()
            }

    for fp, row in latest.items():
        if fp in wanted:
            continue
        if row.rule_key == "coverage_policy_gap" and (
            row.status in OPEN_STATUSES
            or (row.status in ("dismissed", "accepted") and not (row.evidence_json or {}).get("cleared_at"))
        ):
            pid = (row.evidence_json or {}).get("policy_id")
            aid = int(row.entity_id) if row.entity_type == "asset" and row.entity_id is not None else None
            if isinstance(pid, int) and pid in withheld_policies and (aid is None or aid in active_policy_gap_assets):
                if row.status in OPEN_STATUSES:
                    blocked = withheld_policies[pid]
                    ev = dict(row.evidence_json or {})
                    if ev.get("auto_close_blocked") != blocked:
                        ev["auto_close_blocked"] = blocked
                        row.evidence_json = ev
                        row.updated_at = now
                continue
        if row.rule_key == "software_zero":
            from app.collaboration.services import evidence_reviews
            if not evidence_reviews.activity_confirmed(run, row):
                continue
        if fp in candidates_for_guard:
            from app import constants
            from app.connectors.services import device_security

            _r, sec_sigs = candidates_for_guard[fp]
            aid = int(row.entity_id)  # type: ignore[arg-type]
            asset_state = guard_assets.get(aid)
            asset_in_scope = (
                asset_state is not None
                and asset_state[0] not in constants.INACTIVE_STAGES
                and asset_state[1] is None
                and (row.rule_key != "compound_pii_risk" or asset_state[2])
            )
            by_source = unverified_sec.get(aid, {}) if asset_in_scope else {}
            sources_needed: set[str] = set()
            if "critical_vulns" in sec_sigs or row.rule_key == "critical_vulns":
                sources_needed.add("tenable")
            if "eos_software" in sec_sigs or row.rule_key == "eos_software":
                sources_needed.add("defender")
            blocked_state: str | None = None
            for src, state in by_source.items():
                if sources_needed and src not in sources_needed:
                    continue
                if blocked_state is None or device_security.UNVERIFIED_RANK[state] > device_security.UNVERIFIED_RANK[blocked_state]:
                    blocked_state = state
            if asset_in_scope and blocked_state is None and ("eos_software" in sec_sigs or row.rule_key == "eos_software"):
                if aid in stale_posture_assets:
                    blocked_state = device_security.STATE_STALE_OBSERVATION
            if blocked_state is not None:
                if row.status in OPEN_STATUSES:
                    ev = dict(row.evidence_json or {})
                    if ev.get("auto_close_blocked") != blocked_state:
                        ev["auto_close_blocked"] = blocked_state
                        row.evidence_json = ev
                        row.updated_at = now
                continue
        if row.status in OPEN_STATUSES:
            ev = dict(row.evidence_json or {})
            if "auto_close_blocked" in ev:
                ev.pop("auto_close_blocked", None)
                row.evidence_json = ev
            row.status, row.resolved_by, row.resolved_at, row.updated_at = "auto_resolved", EVALUATOR, now, now
            from app.collaboration.services import operational_cases
            if operational_cases.operational(row):
                row.investigating = False
                operational_cases.record(db, row, EVALUATOR, now, "auto_resolve",
                                         "The rule no longer found this exception during evaluation.")
            result.auto_resolved += 1
        elif row.status in ("dismissed", "accepted") and not (row.evidence_json or {}).get("cleared_at"):
            row.evidence_json = {**(row.evidence_json or {}), "cleared_at": today.isoformat()}
            row.updated_at = now
    db.flush()
    return result


# ------------------------------------------------------------------ reading
SEVERITY_ORDER = case({s: SEVERITY_RANK[s] for s in tier1.SEVERITIES}, value=Suggestion.severity, else_=0)


def _company_ids(company_id: object) -> list[int]:
    if isinstance(company_id, bool) or company_id is None:
        raise SuggestionQueryError("company_id is required.")
    values = [company_id] if isinstance(company_id, int) else list(company_id) if isinstance(company_id, (list, tuple, set, frozenset)) else None
    if not values or any(isinstance(v, bool) or not isinstance(v, int) for v in values):
        raise SuggestionQueryError("company_id must be a company id or a list of them.")
    return sorted(set(values))


def _choice(name: str, value: object, allowed: tuple[str, ...]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise SuggestionQueryError(f"{name} must be one of: {', '.join(allowed)}.")
    return value


def as_dict(row: Suggestion) -> dict:
    """One suggestion as the MCP tool and the inbox show it."""
    evidence = dict(row.evidence_json or {})
    return {
        "id": row.id, "company_id": row.company_id, "tier": row.tier, "rule_key": row.rule_key,
        "rule_label": tier1.rule_label(row.rule_key), "severity": row.severity, "status": row.status,
        "title": row.title, "rationale": row.rationale, "entity_type": row.entity_type, "entity_id": row.entity_id,
        "entity_label": evidence.get("entity_label"), "subject_key": row.subject_key,
        "confidence": row.confidence, "internal_url": evidence.get("internal_url"),
        "explorer_url": evidence.get("explorer_url"), "external_links": evidence.get("external_links", []),
        "signal_keys": evidence.get("signal_keys", []), "evidence": evidence,
        "proposed_changes": row.proposed_changes_json,
        "snoozed_until": row.snoozed_until.isoformat() if row.snoozed_until else None,
        "resolved_by": row.resolved_by, "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        "dismiss_reason": row.dismiss_reason,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def list_suggestions(db: Session, company_id: int | Iterable[int], *, status: str | None = "pending",
                     tier: str | None = None, severity: str | None = None, entity_type: str | None = None,
                     rule_key: str | None = None, limit: int = DEFAULT_LIMIT, offset: int = 0,
                     today: date | None = None) -> dict:
    """The suggestions of one company (or several), most severe first, newest first within a severity.

    ``company_id`` is required: the caller decides the tenant (the MCP tool passes the reader's companies).
    ``status`` None means any status; "pending" also counts a snooze that has ended (the next evaluation re-opens
    it). ``limit`` is 1 to 50. Returns ``{items, total_count, truncated, limit, offset}``; a bad argument raises
    SuggestionQueryError, never a database error."""
    companies = _company_ids(company_id)
    status = _choice("status", status, STATUSES)
    tier = _choice("tier", tier, TIERS)
    severity = _choice("severity", severity, tier1.SEVERITIES)
    entity_type = _choice("entity_type", entity_type, tuple(entity_registry.REGISTRY))
    if rule_key is not None and (not isinstance(rule_key, str) or not 0 < len(rule_key) <= 40):
        raise SuggestionQueryError("rule_key must be a rule name.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise SuggestionQueryError(f"limit must be a whole number from 1 to {MAX_LIMIT}.")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise SuggestionQueryError("offset must be a whole number of 0 or more.")
    today = today or today_utc()
    where = [Suggestion.company_id.in_(companies)]
    if status == "pending":
        where.append(or_(Suggestion.status == "pending",
                         (Suggestion.status == "snoozed") & (Suggestion.snoozed_until <= today)))
    elif status == "snoozed":
        where.append((Suggestion.status == "snoozed") & or_(Suggestion.snoozed_until.is_(None),
                                                            Suggestion.snoozed_until > today))
    elif status is not None:
        where.append(Suggestion.status == status)
    for column, value in ((Suggestion.tier, tier), (Suggestion.severity, severity),
                          (Suggestion.entity_type, entity_type), (Suggestion.rule_key, rule_key)):
        if value is not None:
            where.append(column == value)
    total = db.execute(select(func.count(Suggestion.id)).where(*where)).scalar_one()
    rows = db.execute(select(Suggestion).where(*where)
                      .order_by(SEVERITY_ORDER.desc(), Suggestion.created_at.desc(), Suggestion.id.desc())
                      .limit(limit).offset(offset)).scalars().all()
    items = [as_dict(r) for r in rows]
    return {"items": items, "total_count": total, "truncated": offset + len(items) < total, "limit": limit,
            "offset": offset}


__all__ = ["EvaluationResult", "SuggestionQueryError", "as_dict", "evaluate", "list_suggestions"]
