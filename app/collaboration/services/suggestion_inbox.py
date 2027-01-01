"""The unified governance inbox store (3.12.0 #522; unified in 4.17.0 Wave 17, Item 15).

Every finding — security, coverage policy, compound risk, identity review, leavers, asset lifecycle,
software usage, and AI proposals — lives as one stored ``Suggestion`` row with uniform ownership,
dismissal/snooze/resolution, on-demand per-rule recheck, and three-valued safe auto-closure.

Lifecycle per company and fingerprint (``<rule>:<entity type>:<id>`` or ``<rule>:subject:<key>``):
- Found and no row yet, or the last row was auto-resolved: a new ``pending`` row.
- Found and the open row is ``pending``: title, rationale, severity, ``evidence_json``, and recheck
  provenance are refreshed in place (partial unique index forbids duplicates).
- Found and the open row is ``snoozed``: kept snoozed until ``snoozed_until`` passes or the
  underlying exposure clears and recurs, then returned to ``pending``.
- Found and the last row is ``dismissed`` or ``accepted``: left alone while the risk is no worse
  and underlying facts have not changed; a new ``pending`` row opens when severity rises,
  ``evidence_json["facts"]`` changes, the condition cleared (``cleared_at``) and returned, or a
  rule's ``dismiss_days`` elapsed.
- Not found: checked against three-valued feed completeness. If the relevant feed/import is
  incomplete, failed, or stale, open rows stay open with ``evidence_completeness`` set to
  ``incomplete_feed`` or ``stale_feed`` and ``recheck_outcome`` set to ``kept_open_incomplete`` or
  ``kept_open_stale`` (and dismissed/accepted rows do not receive ``cleared_at``). Only complete
  evidence auto-resolves open rows (with ``auto_close_policy == 'safe_when_complete'``).
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import batched

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.collaboration.services import suggestion_rules as tier1
from app.collaboration.services.suggestion_rules import SEVERITY_RANK, Candidate, Run
from app.ids import MAX_ID
from app.models import Company, Suggestion, today_utc, utcnow
from app.platform.services import audit, entity_registry, webhook_events
from app.platform.services.lock_ids import SUGGESTIONS_EVALUATE_LOCK_ID

TIERS = ("deterministic", "ai_enrichment")
STATUSES = ("pending", "accepted", "dismissed", "snoozed", "auto_resolved")
OPEN_STATUSES = ("pending", "snoozed")
EVALUATOR = "system:suggestion-evaluator"
MAX_LIMIT = 50
DEFAULT_LIMIT = 25
_CASE_BATCH = 500

# Default freshness window (hours) for connector feeds when checking drift / unseen auto-closure.
CONNECTOR_STALE_HOURS = 72


class SuggestionQueryError(ValueError):
    """A refused ``list_suggestions`` argument; the message is safe to show (and to hand to an assistant)."""


@dataclass
class EvaluationResult:
    created: int = 0
    updated: int = 0
    resurfaced: int = 0
    suppressed: int = 0
    auto_resolved: int = 0
    kept_open_incomplete: int = 0
    skipped: int = 0  # candidates whose entity is not in the company

    def add(self, other: EvaluationResult) -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))


@dataclass(frozen=True)
class RecheckResult:
    outcome: str           # still_open | cleared | kept_open_incomplete | kept_open_stale | not_supported
    completeness: str      # complete | incomplete_feed | stale_feed
    message: str
    candidate: Candidate | None = None


# ------------------------------------------------------------------ three-valued feed completeness
def _latest_connector_runs(run: Run, company_id: int) -> dict[str, list[tuple[str, datetime | None, str]]]:
    """Per-connector-kind list of ``(status, finished_or_started_at, label)`` across enabled integrations.

    Uses PostgreSQL ``SELECT DISTINCT ON (integration_id)`` (one statement per company, cached on ``run``)
    with fallback to ``Integration.last_status`` / ``Integration.last_run_at`` when runs were pruned.
    """
    def _compute() -> dict[str, list[tuple[str, datetime | None, str]]]:
        from app.connectors.services import sightings
        from app.models import Integration, IntegrationRun

        integrations = run.db.execute(
            select(Integration.id, Integration.kind, Integration.last_status, Integration.last_run_at)
            .where(Integration.company_id == company_id, Integration.enabled.is_(True))
        ).all()
        if not integrations:
            return {}
        ids = [int(i.id) for i in integrations]
        latest_runs = run.db.execute(
            select(
                IntegrationRun.integration_id,
                IntegrationRun.status,
                IntegrationRun.finished_at,
                IntegrationRun.started_at,
            )
            .where(IntegrationRun.integration_id.in_(ids))
            .distinct(IntegrationRun.integration_id)
            .order_by(IntegrationRun.integration_id, IntegrationRun.started_at.desc(), IntegrationRun.id.desc())
        ).all()
        by_id: dict[int, tuple[str, datetime | None]] = {
            int(iid): (str(status or ""), finished_at or started_at)
            for iid, status, finished_at, started_at in latest_runs
        }
        out: dict[str, list[tuple[str, datetime | None, str]]] = defaultdict(list)
        for iid, kind, last_status, last_synced_at in integrations:
            label = sightings.TOOL_LABELS.get(kind, kind)
            info = by_id.get(int(iid))
            if info is not None:
                out[kind].append((info[0], info[1], label))
            elif last_status or last_synced_at is not None:
                out[kind].append((str(last_status or ""), last_synced_at, label))
            else:
                out[kind].append(("", None, label))
        return dict(out)

    return run.cached(f"connector_runs:{company_id}", _compute)


def _connector_kind_state(
    run: Run, company_id: int, kind: str, *, stale_hours: int = CONNECTOR_STALE_HOURS,
) -> tuple[str, str]:
    """Three-valued feed completeness for one connector kind. Requires ``status == 'ok'`` (partial is incomplete)."""
    entries = _latest_connector_runs(run, company_id).get(kind)
    if not entries:
        return "complete", ""
    stale_cutoff = run.now - timedelta(hours=stale_hours)
    worst: tuple[str, str] = ("complete", "")
    for status, at, label in entries:
        if not status and at is None:
            return "incomplete_feed", f"Kept open — {label} has not completed a sync yet."
        if status != "ok":
            return "incomplete_feed", f"Kept open — latest {label} sync was incomplete ({status or 'failed'})."
        if at is None or at < stale_cutoff:
            worst = ("stale_feed", f"Kept open — latest {label} sync is stale.")
    return worst


def _any_connector_healthy(
    run: Run, company_id: int, kinds: list[str], *, stale_hours: int,
) -> tuple[str, str]:
    """For inventory sources (``seen_by_inventory``): at least one listed enabled kind must be ``ok`` & fresh."""
    all_runs = _latest_connector_runs(run, company_id)
    enabled_kinds = [k for k in kinds if k in all_runs]
    if not enabled_kinds:
        return "incomplete_feed", "Kept open — no enabled inventory source is available to confirm this finding."
    first_problem: tuple[str, str] | None = None
    for kind in enabled_kinds:
        comp, note = _connector_kind_state(run, company_id, kind, stale_hours=stale_hours)
        if comp == "complete":
            return "complete", ""
        if first_problem is None or (comp == "incomplete_feed" and first_problem[0] != "incomplete_feed"):
            first_problem = (comp, note)
    return first_problem or ("incomplete_feed", "Kept open — latest inventory sync is incomplete or stale.")


def _identity_feed_state(run: Run, rule_key: str) -> tuple[str, str]:
    from app.platform import extensions

    def _compute() -> tuple[str, str]:
        fn = extensions.load().capability("identity.feed_completeness")
        if callable(fn):
            res = fn(run.db, rule_key, run.now)
            if isinstance(res, tuple) and len(res) == 2:
                return str(res[0]), str(res[1])
        return "complete", ""

    return run.cached(f"identity_feed:{rule_key}", _compute)


def _withheld_policies_for(run: Run, company_id: int) -> dict[int, str]:
    cached = getattr(run, "_withheld_policy_states", None)
    if isinstance(cached, dict) and company_id in cached:
        return cached[company_id]

    def _compute() -> dict[int, str]:
        from app.platform import extensions

        withheld_fn = extensions.load().capability("coverage.withheld_policy_states")
        return (withheld_fn(run.db, company_id, run.now) or {}) if callable(withheld_fn) else {}

    return run.cached(f"withheld_policies:{company_id}", _compute)


def _asset_is_active(run: Run, company_id: int, asset_id: int) -> bool:
    from app import constants
    from app.models import Asset

    row = run.db.execute(
        select(Asset.lifecycle_stage, Asset.merged_into_asset_id)
        .where(Asset.company_id == company_id, Asset.id == asset_id)
    ).first()
    if row is None:
        return False
    return row[0] not in constants.INACTIVE_STAGES and row[1] is None


def _completeness_for_unmatched_row(
    run: Run,
    company_id: int,
    row: Suggestion,
    *,
    unverified_sec: dict[int, dict[str, str]] | None = None,
    stale_posture_assets: set[int] | None = None,
    guard_assets: dict[int, tuple[str | None, int | None, bool]] | None = None,
    withheld_policies: dict[int, str] | None = None,
    active_policy_gap_assets: set[int] | None = None,
    asset_info: dict[int, tuple[bool, datetime | None]] | None = None,
) -> tuple[str, str, str | None]:
    """Return ``(completeness, note, blocked_code)`` for a row whose rule did not re-emit a candidate.

    ``completeness`` is ``"complete"``, ``"incomplete_feed"``, or ``"stale_feed"``.
    When not ``"complete"``, auto-closure MUST be withheld.
    """
    from app import constants
    from app.collaboration.services import suggestions as legacy_checks
    from app.connectors.services import device_security
    from app.platform.services import modules

    rk = row.rule_key
    ev = row.evidence_json or {}

    if rk == "security_exposure":
        from app.platform import extensions

        resolved = extensions.load().capability("exposures.resolved")
        confirmed = run.cached(f"resolved_exposures:{company_id}",
                               lambda: resolved(run.db, company_id, run.now) if callable(resolved) else set())
        if ev.get("exposure_id") in confirmed:
            return "complete", "", None
        return "incomplete_feed", "No dated remediation has been confirmed.", "incomplete_feed"

    def _is_active(aid: int) -> bool:
        if asset_info is not None and aid in asset_info:
            return asset_info[aid][0]
        return _asset_is_active(run, company_id, aid)

    # 1. Coverage policy gaps (#632)
    if rk == "coverage_policy_gap":
        pid = ev.get("policy_id")
        aid = int(row.entity_id) if row.entity_type == "asset" and row.entity_id is not None else None
        policies = withheld_policies if withheld_policies is not None else _withheld_policies_for(run, company_id)
        asset_active = (
            aid is None
            or (aid in active_policy_gap_assets if active_policy_gap_assets is not None else _is_active(aid))
        )
        if isinstance(pid, int) and pid in policies and asset_active:
            state = policies[pid]
            comp = "stale_feed" if state == "stale" else "incomplete_feed"
            label = "stale" if comp == "stale_feed" else "incomplete"
            policy_name = str(ev.get("policy_name") or "coverage policy")
            return comp, f"Kept open — latest sync for {policy_name} is {label}.", state
        return "complete", "", None

    # 2. Coverage drift: BOTH missing security controls (72h) AND inventory sources (24h DRIFT_RECENT_HOURS) must be ok!
    if rk == "coverage_drift":
        aid = int(row.entity_id) if row.entity_type == "asset" and row.entity_id is not None else None
        if aid is not None and not _is_active(aid):
            return "complete", "", None
        missing = list(ev.get("missing_controls") or ())
        for kind in missing:
            comp, note = _connector_kind_state(run, company_id, kind, stale_hours=CONNECTOR_STALE_HOURS)
            if comp != "complete":
                return comp, note, comp
        seen_by = list(ev.get("seen_by_inventory") or ())
        if seen_by:
            recent_hours = int(ev.get("recent_hours") or tier1.DRIFT_RECENT_HOURS)
            comp, note = _any_connector_healthy(run, company_id, seen_by, stale_hours=recent_hours)
            if comp != "complete":
                return comp, note, comp
        return "complete", "", None

    # 3. Software zero usage review
    if rk == "software_zero":
        from app.collaboration.services import evidence_reviews

        if not evidence_reviews.activity_confirmed(run, row):
            return (
                "incomplete_feed",
                "Kept open — measured software activity has not been confirmed for this installation.",
                "unconfirmed_activity",
            )
        return "complete", "", None

    # 4. Vulnerability / EOS posture / compound PII risk (#115)
    sig_keys = set(ev.get("signal_keys") or ())
    sec_sigs = sig_keys & {"critical_vulns", "eos_software"}
    if row.entity_type in ("asset", "certificate") and row.entity_id is not None and (
        sec_sigs or rk in ("critical_vulns", "eos_software") or (rk == "compound_pii_risk" and not sig_keys)
    ):
        aid = int(row.entity_id)
        if guard_assets is not None:
            asset_state = guard_assets.get(aid)
        else:
            from app.models import Asset

            a = run.db.execute(
                select(Asset.lifecycle_stage, Asset.merged_into_asset_id, Asset.contains_personal_data)
                .where(Asset.company_id == company_id, Asset.id == aid)
            ).first()
            asset_state = (a[0], a[1], bool(a[2])) if a is not None else None
        asset_in_scope = (
            asset_state is not None
            and asset_state[0] not in constants.INACTIVE_STAGES
            and asset_state[1] is None
            and (rk != "compound_pii_risk" or asset_state[2])
        )
        if asset_in_scope:
            if unverified_sec is not None:
                by_source = unverified_sec.get(aid, {})
            else:
                by_source = device_security.unverified_by_asset(run.db, [aid], now=run.now).get(aid, {})
            sources_needed: set[str] = set()
            if "critical_vulns" in sec_sigs or rk == "critical_vulns":
                sources_needed.add("tenable")
            if "eos_software" in sec_sigs or rk == "eos_software":
                sources_needed.add("defender")
            blocked_state: str | None = None
            for src, state in by_source.items():
                if sources_needed and src not in sources_needed:
                    continue
                if blocked_state is None or device_security.UNVERIFIED_RANK[state] > device_security.UNVERIFIED_RANK[blocked_state]:
                    blocked_state = state
            if blocked_state is None and ("eos_software" in sec_sigs or rk == "eos_software"):
                if stale_posture_assets is not None:
                    is_stale = aid in stale_posture_assets
                else:
                    from app.models import DeviceSoftwarePosture

                    is_stale = run.db.execute(
                        select(DeviceSoftwarePosture.id).where(
                            DeviceSoftwarePosture.company_id == company_id,
                            DeviceSoftwarePosture.asset_id == aid,
                            DeviceSoftwarePosture.sync_status != "active",
                        ).limit(1)
                    ).scalar() is not None
                if is_stale:
                    blocked_state = device_security.STATE_STALE_OBSERVATION
            if blocked_state is not None:
                comp = "stale_feed" if blocked_state == device_security.STATE_STALE_OBSERVATION else "incomplete_feed"
                label = "stale" if comp == "stale_feed" else "incomplete"
                return comp, f"Kept open — latest security feed observation is {label}.", blocked_state
        return "complete", "", None

    # 5. Microsoft 365 identity checks (4 legacy rules + Wave 24 NHI posture rules)
    check = legacy_checks.CHECKS.get(rk)
    if (check is not None and check.kind == legacy_checks.IDENTITY_KIND) or rk.startswith("nhi_"):
        comp, note = _identity_feed_state(run, rk)
        if comp != "complete":
            return comp, note, comp
        return "complete", "", None

    # 5b. Darktrace model breach signal rule: guard against failed, partial, or stale Darktrace runs.
    if rk == "darktrace_model_breach":
        comp, note = _connector_kind_state(run, company_id, "darktrace", stale_hours=CONNECTOR_STALE_HOURS)
        if comp != "complete":
            return comp, note, comp
        return "complete", "", None

    # 6. Lifecycle rules gated by optional product modules
    # Stage-only repair_overdue findings (no repair_id) still evaluate when repairs module is off.
    if rk == "repair_overdue" and ev.get("repair_id") is not None and not modules.enabled(run.db, "repairs"):
        return "incomplete_feed", "Kept open — the repairs module is currently turned off.", "module_disabled"
    if rk in ("loan_due", "loan_overdue") and not modules.enabled(run.db, "checkouts"):
        return "incomplete_feed", "Kept open — the checkouts module is currently turned off.", "module_disabled"

    # 7. Unseen asset rule: if the asset is still active and its last_seen hasn't improved,
    # guard against an incomplete sync falsely clearing it.
    if rk == "unseen" and row.entity_type in ("asset", "certificate") and row.entity_id is not None:
        aid = int(row.entity_id)
        if _is_active(aid):
            if asset_info is not None and aid in asset_info:
                last_seen = asset_info[aid][1]
            else:
                from app.models import Asset

                last_seen = run.db.scalar(select(Asset.last_seen).where(Asset.company_id == company_id, Asset.id == aid))
            limit_days = run.cached("legacy_thresholds", lambda: legacy_checks.thresholds(run.db))["unseen"]
            if last_seen is not None and last_seen < run.now - timedelta(days=limit_days):
                for kind in _latest_connector_runs(run, company_id):
                    comp, note = _connector_kind_state(run, company_id, kind, stale_hours=CONNECTOR_STALE_HOURS)
                    if comp != "complete":
                        return comp, note, comp

    return "complete", "", None


# ------------------------------------------------------------------ evaluating
def evaluate(db: Session, company_id: int | None = None, *, today: date | None = None, now: datetime | None = None,
             rule_keys: Iterable[str] | None = None, legacy_base: list | None = None) -> EvaluationResult:
    """Run the Tier 1 rules for one company (or every company) and bring its suggestions up to date. Flushes."""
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
            # The exposure bridge needs this sweep's canonical cases, including first observations.
            primary = [key for key in chosen if key != "security_exposure"]
            if primary:
                found = [candidate for key in primary for candidate in every[key].evaluate(run, cid)]
                total.add(_apply(db, run, cid, primary, found, every))
            if "security_exposure" in chosen:
                db.flush()
                cases = every["security_exposure"].evaluate(run, cid)
                total.add(_apply(db, run, cid, ["security_exposure"], cases, every))
        db.flush()
    return total


def evaluate_locked(db: Session, company_id: int | None = None, *, today: date | None = None,
                    now: datetime | None = None) -> EvaluationResult | None:
    """Run ``evaluate`` under a transaction-level PostgreSQL advisory lock so overlapping sweeps skip cleanly."""
    acquired = bool(db.execute(select(func.pg_try_advisory_xact_lock(SUGGESTIONS_EVALUATE_LOCK_ID))).scalar())
    if not acquired:
        return None
    return evaluate(db, company_id=company_id, today=today, now=now)


def _valid(db: Session, company_id: int, found: list[Candidate]) -> tuple[list[Candidate], int]:
    """Check company membership in bounded groups of distinct IDs for each entity type."""
    by_type: dict[str, set[int]] = defaultdict(set)
    for c in found:
        if c.entity_type is not None and c.entity_id is not None:
            by_type[c.entity_type].add(int(c.entity_id))
    exists: dict[str, set[int]] = defaultdict(set)
    for kind, ids in by_type.items():
        if entity_registry.is_entity_type(kind):
            for chunk in batched(ids, _CASE_BATCH):
                exists[kind].update(entity_registry.get(kind).existing_ids(db, chunk, company_id))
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
    if c.rule_key == "security_exposure":
        # Open the exact occurrence's evidence even for an asset with several cases.
        # Never take the destination from a provider-supplied URL.
        key = evidence.get("exposure_id")
        evidence.pop("internal_url", None)
        evidence.pop("page_url", None)
        if type(key) is int and 0 < key <= MAX_ID:
            evidence["page_url"] = f"/exposures?selected={key}"
            evidence["internal_url"] = evidence["page_url"] + "#finding-details"
    elif c.ref is None and evidence.get("page_url"):
        evidence["internal_url"] = evidence["page_url"]
    seen, unique = set(), []
    for link in links:
        if link and link.get("url") and link["url"] not in seen:
            seen.add(link["url"])
            unique.append(dict(link))
    evidence["external_links"] = unique
    evidence.setdefault("signal_keys", [])
    return evidence


def _new_row(company_id: int, c: Candidate, evidence: dict, now: datetime,
             auto_close_policy: str = "safe_when_complete") -> Suggestion:
    return Suggestion(
        company_id=company_id,
        tier="deterministic",
        rule_key=c.rule_key,
        fingerprint=c.fingerprint,
        severity=c.severity,
        entity_type=c.entity_type,
        entity_id=c.entity_id,
        subject_key=c.subject_key,
        title=c.title[:300],
        rationale=c.rationale,
        evidence_json=evidence,
        proposed_changes_json=c.proposed_changes,
        confidence=c.confidence,
        status="pending",
        last_rechecked_at=now,
        recheck_outcome="still_open",
        auto_close_policy=auto_close_policy,
        evidence_completeness="complete",
        created_at=now,
        updated_at=now,
    )


def _exposure_returned(row: Suggestion, evidence: dict) -> bool:
    return row.rule_key == "security_exposure" and (row.evidence_json or {}).get("facts") != evidence.get("facts")


def _end_snooze(row: Suggestion) -> None:
    row.status, row.snoozed_until = "pending", None
    row.resolved_by = row.resolved_at = row.dismiss_reason = None


def _refresh(row: Suggestion, c: Candidate, evidence: dict, now: datetime) -> None:
    if c.rule_key == "security_exposure":
        # A register category change updates the link, not the incident or its owner.
        row.entity_type, row.entity_id = c.entity_type, c.entity_id
        if row.status == "snoozed" and _exposure_returned(row, evidence):
            # Applies to a manual recheck as well as a scheduled sweep.
            _end_snooze(row)
    row.title, row.rationale, row.severity = c.title[:300], c.rationale, c.severity
    row.evidence_json, row.proposed_changes_json, row.confidence = evidence, c.proposed_changes, c.confidence
    row.last_rechecked_at = now
    row.recheck_outcome = "still_open"
    row.evidence_completeness = "complete"
    row.updated_at = now


def _open_exposures(db: Session, company_id: int, rows: list[Suggestion]) -> None:
    """Obtain generated case IDs together. Keep restricted titles and subjects out of deliveries."""
    db.add_all(rows)
    db.flush()
    webhook_events.emit_many(db, company_id, "finding.opened", [
        {"suggestion_id": case.id, "rule_key": case.rule_key, "severity": case.severity} for case in rows
    ])


def _withdrawn_directory_cases(run: Run, rows: list[Suggestion]) -> set[int]:
    """An unrelated successful feed never clears a case whose evidence is no longer in scope."""
    db = run.db
    accounts = tier1.directory_subject_companies(db, (r.subject_key for r in rows))
    people = tier1.directory_people(db, ((r.id, r.rule_key, r.subject_key, r.evidence_json or {}) for r in rows))
    return {r.id for r in rows if (r.rule_key, r.subject_key or "") in run.withheld_directory
            or accounts.get(r.subject_key, r.company_id) != r.company_id
            or people.get(r.id, r.company_id) != r.company_id}


def _apply(db: Session, run: Run, company_id: int, rule_keys: list[str], found: list[Candidate],
           every: dict[str, tier1.Rule] | None = None) -> EvaluationResult:
    result = EvaluationResult()
    every = every or tier1.rules(write=True)
    found, result.skipped = _valid(db, company_id, found)
    if "observed_connection" in rule_keys:
        from app.collaboration.services import relationship_decisions

        pairs = {c.fingerprint: (c.entity_id, c.proposed_changes["observed_link"]["target_asset_id"])
                 for c in found if c.rule_key == "observed_connection"}
        current = relationship_decisions.decisions_for_pairs(db, company_id, pairs.values())
        blocked = {pair for pair, d in current.items() if d.state == "excluded"}
        found = [c for c in found if pairs.get(c.fingerprint) not in blocked]
    wanted = _dedupe(found)
    for refs in batched((c.ref for c in wanted.values() if c.ref is not None), _CASE_BATCH):
        run.hydrate(refs)
    rows = db.execute(select(Suggestion).where(
        Suggestion.company_id == company_id, Suggestion.tier == "deterministic",
        Suggestion.rule_key.in_(rule_keys)).order_by(Suggestion.id).with_for_update()
        .execution_options(populate_existing=True)).scalars().all()
    latest: dict[str, Suggestion] = {}
    for row in rows:
        latest[row.fingerprint] = row  # ordered by id: the newest wins
    now, today = run.now, run.today
    opened_exposures: list[Suggestion] = []
    for fp, c in wanted.items():
        row = latest.get(fp)
        evidence = _evidence(run, c)
        policy = getattr(every.get(c.rule_key), "auto_close_policy", "safe_when_complete")
        if row is None or row.status == "auto_resolved":
            new_row = _new_row(company_id, c, evidence, now, auto_close_policy=policy)
            result.created += 1
            if c.rule_key == "security_exposure":
                opened_exposures.append(new_row)
                if len(opened_exposures) == _CASE_BATCH:
                    _open_exposures(db, company_id, opened_exposures)
                    opened_exposures.clear()
                continue
            db.add(new_row)
            db.flush()

            ev_data = {
                "suggestion_id": new_row.id,
                "rule_key": new_row.rule_key,
                "severity": new_row.severity,
                "title": new_row.title,
                "entity_type": new_row.entity_type,
                "entity_id": new_row.entity_id,
            }
            webhook_events.emit(db, company_id, "finding.opened", ev_data)
            if new_row.rule_key.startswith("coverage_policy"):
                webhook_events.emit(db, company_id, "coverage.gap_opened", ev_data)
        elif row.status == "pending":
            _refresh(row, c, evidence, now)
            result.updated += 1
        elif row.status == "snoozed":
            _refresh(row, c, evidence, now)
            if row.snoozed_until is None or row.snoozed_until <= today:
                if row.status == "pending":
                    from app.collaboration.services import operational_cases

                    operational_cases.record(db, row, EVALUATOR, now, "reopen", "The exposure recurred during the snooze.")
                else:
                    _end_snooze(row)
                result.resurfaced += 1
            else:
                result.suppressed += 1
        else:  # dismissed or accepted
            before = row.evidence_json or {}
            worse = SEVERITY_RANK[c.severity] > SEVERITY_RANK.get(row.severity, 0)
            returned = bool(before.get("cleared_at")) or _exposure_returned(row, evidence)
            old_facts = before.get("facts")
            new_facts = evidence.get("facts")
            facts_changed = bool(
                row.status == "dismissed"
                and isinstance(old_facts, str) and old_facts
                and isinstance(new_facts, str) and new_facts
                and old_facts != new_facts
            )
            days = getattr(every.get(c.rule_key), "dismiss_days", None)
            expired = bool(days and row.status == "dismissed" and row.resolved_at is not None
                           and row.resolved_at <= now - timedelta(days=days))
            if worse or returned or facts_changed or expired:
                reason_code = (
                    "worse" if worse
                    else "returned" if returned
                    else "facts_changed" if facts_changed
                    else "dismissal_ended"
                )
                evidence = {**evidence, "previous_suggestion_id": row.id, "reopened_because": reason_code}
                db.add(_new_row(company_id, c, evidence, now, auto_close_policy=policy))
                result.resurfaced += 1
            else:
                result.suppressed += 1

    if opened_exposures:
        _open_exposures(db, company_id, opened_exposures)

    withdrawn = _withdrawn_directory_cases(run, [row for fp, row in latest.items() if fp not in wanted])
    if withdrawn:
        latest = {fp: row for fp, row in latest.items() if row.id not in withdrawn}

    # Batch prefetch #115 security/posture guards & #632 withheld policies so evaluation never N+1s.
    candidates_for_guard: dict[str, Suggestion] = {}
    policy_gap_asset_ids: set[int] = set()
    for fp, row in latest.items():
        if fp in wanted:
            continue
        needs_transition = row.status in OPEN_STATUSES or (
            row.status in ("dismissed", "accepted") and not (row.evidence_json or {}).get("cleared_at")
        )
        if not needs_transition:
            continue
        if row.rule_key == "coverage_policy_gap" and row.entity_type == "asset" and row.entity_id is not None:
            policy_gap_asset_ids.add(int(row.entity_id))
        if row.entity_type in ("asset", "certificate") and row.entity_id is not None:
            sig_keys = set((row.evidence_json or {}).get("signal_keys") or ())
            sec_sigs = sig_keys & {"critical_vulns", "eos_software"}
            if sec_sigs or row.rule_key in ("critical_vulns", "eos_software") or (
                row.rule_key == "compound_pii_risk" and not sig_keys
            ):
                candidates_for_guard[fp] = row

    unverified_sec: dict[int, dict[str, str]] = {}
    stale_posture_assets: set[int] = set()
    guard_assets: dict[int, tuple[str | None, int | None, bool]] = {}
    if candidates_for_guard:
        from app import constants
        from app.connectors.services import device_security
        from app.models import Asset, DeviceSoftwarePosture

        guard_asset_ids = sorted(
            {int(r.entity_id) for r in candidates_for_guard.values() if r.entity_id is not None}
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

    withheld_policies: dict[int, str] = {}
    active_policy_gap_assets: set[int] = set()
    if policy_gap_asset_ids:
        from app import constants
        from app.models import Asset

        withheld_policies = _withheld_policies_for(run, company_id)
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

    # Batch prefetch active status + last_seen for unmatched coverage_drift & unseen asset rows (no N+1).
    drift_or_unseen_ids = sorted({
        int(row.entity_id)
        for fp, row in latest.items()
        if fp not in wanted
        and row.rule_key in ("coverage_drift", "unseen")
        and row.entity_type in ("asset", "certificate")
        and row.entity_id is not None
        and (row.status in OPEN_STATUSES or (row.status in ("dismissed", "accepted") and not (row.evidence_json or {}).get("cleared_at")))
    })
    asset_info: dict[int, tuple[bool, datetime | None]] = {}
    if drift_or_unseen_ids:
        from app import constants
        from app.models import Asset

        for aid, stage, merged_into, last_seen in db.execute(
            select(Asset.id, Asset.lifecycle_stage, Asset.merged_into_asset_id, Asset.last_seen)
            .where(Asset.company_id == company_id, Asset.id.in_(drift_or_unseen_ids))
        ).all():
            asset_info[int(aid)] = (stage not in constants.INACTIVE_STAGES and merged_into is None, last_seen)

    for fp, row in latest.items():
        if fp in wanted:
            continue
        needs_transition = row.status in OPEN_STATUSES or (
            row.status in ("dismissed", "accepted") and not (row.evidence_json or {}).get("cleared_at")
        )
        if not needs_transition:
            continue

        completeness, note, blocked_code = _completeness_for_unmatched_row(
            run,
            company_id,
            row,
            unverified_sec=unverified_sec,
            stale_posture_assets=stale_posture_assets,
            guard_assets=guard_assets,
            withheld_policies=withheld_policies,
            active_policy_gap_assets=active_policy_gap_assets,
            asset_info=asset_info,
        )
        if completeness != "complete":
            if row.status in OPEN_STATUSES:
                outcome = "kept_open_stale" if completeness == "stale_feed" else "kept_open_incomplete"
                ev = dict(row.evidence_json or {})
                changed = (
                    row.evidence_completeness != completeness
                    or row.recheck_outcome != outcome
                    or ev.get("auto_close_blocked") != (blocked_code or completeness)
                    or ev.get("feed_completeness_note") != note
                )
                row.last_rechecked_at = now
                row.evidence_completeness = completeness
                row.recheck_outcome = outcome
                if changed:
                    ev["auto_close_blocked"] = blocked_code or completeness
                    ev["feed_completeness_note"] = note
                    row.evidence_json = ev
                    row.updated_at = now
                result.kept_open_incomplete += 1
            continue

        if row.status in OPEN_STATUSES:
            if row.auto_close_policy == "manual_confirm_only":
                row.last_rechecked_at = now
                row.recheck_outcome = "cleared"
                row.evidence_completeness = "complete"
                row.updated_at = now
                continue
            ev = dict(row.evidence_json or {})
            ev.pop("auto_close_blocked", None)
            ev.pop("feed_completeness_note", None)
            row.evidence_json = ev
            row.status, row.resolved_by, row.resolved_at, row.updated_at = "auto_resolved", EVALUATOR, now, now
            row.last_rechecked_at = now
            row.recheck_outcome = "cleared"
            row.evidence_completeness = "complete"
            from app.collaboration.services import operational_cases

            if operational_cases.operational(row):
                row.investigating = False
                operational_cases.record(db, row, EVALUATOR, now, "auto_resolve",
                                         "The rule no longer found this exception during evaluation.")
            result.auto_resolved += 1
        elif row.status in ("dismissed", "accepted") and not (row.evidence_json or {}).get("cleared_at"):
            row.evidence_json = {**(row.evidence_json or {}), "cleared_at": today.isoformat()}
            row.last_rechecked_at = now
            row.recheck_outcome = "cleared"
            row.evidence_completeness = "complete"
            row.updated_at = now
    db.flush()
    return result


# ------------------------------------------------------------------ on-demand per-rule recheck
def recheck_row(db: Session, row: Suggestion, *, today: date | None = None,
                now: datetime | None = None) -> RecheckResult:
    """Evaluate the single rule behind ``row`` and return a three-valued ``RecheckResult`` without mutating ``row``."""
    from app.platform.services import access

    today, now = today or today_utc(), now or utcnow()
    if row.tier != "deterministic":
        return RecheckResult(
            "not_supported",
            "complete",
            "AI proposals require human review rather than an automated recheck.",
        )
    every = tier1.rules(write=True)
    rule = every.get(row.rule_key)
    if rule is None:
        return RecheckResult(
            "not_supported",
            "incomplete_feed",
            "This rule is not active on this installation, so the finding could not be rechecked.",
        )
    with access.unlimited(db):
        run = Run(db, today, now)
        candidates = rule.evaluate(run, row.company_id)
        valid_candidates, _ = _valid(db, row.company_id, candidates)
        if row.rule_key == "observed_connection":
            from app.collaboration.services import relationship_decisions

            pairs = {
                c.fingerprint: (c.entity_id, c.proposed_changes["observed_link"]["target_asset_id"])
                for c in valid_candidates
                if c.rule_key == "observed_connection" and isinstance(c.proposed_changes, dict)
            }
            current = relationship_decisions.decisions_for_pairs(db, row.company_id, pairs.values())
            blocked = {pair for pair, d in current.items() if d.state == "excluded"}
            valid_candidates = [c for c in valid_candidates if pairs.get(c.fingerprint) not in blocked]
        matched = _dedupe(valid_candidates).get(row.fingerprint)
        if matched is not None:
            return RecheckResult(
                "still_open",
                "complete",
                "Recheck complete: the finding is still present.",
                candidate=matched,
            )
        if _withdrawn_directory_cases(run, [row]):
            return RecheckResult("kept_open_incomplete", "incomplete_feed", "The original directory scope is unavailable.")
        completeness, note, _blocked_code = _completeness_for_unmatched_row(run, row.company_id, row)
        if completeness != "complete":
            outcome = "kept_open_stale" if completeness == "stale_feed" else "kept_open_incomplete"
            return RecheckResult(outcome, completeness, note)
        return RecheckResult(
            "cleared",
            "complete",
            "Recheck verified: the finding has cleared.",
        )


def recheck_suggestion(db: Session, suggestion_id: int, actor, *, company_ids=None,
                       today: date | None = None, now: datetime | None = None) -> tuple[Suggestion, RecheckResult]:
    """Run an on-demand recheck for one stored finding. Enforces visibility, RBAC, and module write access.

    Updates ``last_rechecked_at``, ``recheck_outcome``, and ``evidence_completeness``. Auto-resolves open
    findings ONLY when ``result.outcome == "cleared"`` and ``auto_close_policy == "safe_when_complete"``;
    keeps findings open with a clear explanation when the relevant feed is incomplete or stale.
    Records a ``CaseEvent`` and an ``AuditEvent``. Flushes.
    """
    from app.collaboration.services import operational_cases, suggestion_actions
    from app.platform.services import access

    today, now = today or today_utc(), now or utcnow()
    who = suggestion_actions._actor(actor)
    row = suggestion_actions._load_for_action(db, suggestion_id, actor, company_ids)
    if row.status not in OPEN_STATUSES:
        raise suggestion_actions.SuggestionConflict("Only open or snoozed findings can be rechecked.")

    res = recheck_row(db, row, today=today, now=now)
    row.last_rechecked_at = now
    row.recheck_outcome = res.outcome
    row.evidence_completeness = res.completeness
    row.updated_at = now

    if res.outcome == "cleared":
        ev = dict(row.evidence_json or {})
        ev.pop("auto_close_blocked", None)
        ev.pop("feed_completeness_note", None)
        row.evidence_json = ev
        if row.auto_close_policy == "safe_when_complete":
            before = row.status
            row.status = "auto_resolved"
            row.snoozed_until = None
            row.resolved_by = who
            row.resolved_at = now
            row.investigating = False
            if operational_cases.operational(row):
                operational_cases.record(db, row, who, now, "recheck", res.message)
            audit.record(
                db, who, "recheck", "suggestion", row.id,
                f"Rechecked and resolved: {row.title}"[:500],
                changes={"status": [before, "auto_resolved"], "recheck_outcome": [None, "cleared"]},
            )
        else:
            if operational_cases.operational(row):
                operational_cases.record(db, row, who, now, "recheck", res.message)
            audit.record(
                db, who, "recheck", "suggestion", row.id,
                f"Rechecked (manual confirmation required): {row.title}"[:500],
                changes={"recheck_outcome": [None, "cleared"]},
            )
    elif res.outcome == "still_open":
        if res.candidate is not None:
            with access.unlimited(db):
                run = Run(db, today, now)
                ev = _evidence(run, res.candidate)
            ev.pop("auto_close_blocked", None)
            ev.pop("feed_completeness_note", None)
            _refresh(row, res.candidate, ev, now)
        if operational_cases.operational(row):
            operational_cases.record(db, row, who, now, "recheck", res.message)
        audit.record(
            db, who, "recheck", "suggestion", row.id,
            f"Rechecked (still open): {row.title}"[:500],
            changes={"recheck_outcome": [None, "still_open"]},
        )
    elif res.outcome in ("kept_open_incomplete", "kept_open_stale"):
        ev = dict(row.evidence_json or {})
        ev["auto_close_blocked"] = res.completeness
        ev["feed_completeness_note"] = res.message
        row.evidence_json = ev
        if operational_cases.operational(row):
            operational_cases.record(db, row, who, now, "recheck", res.message)
        audit.record(
            db, who, "recheck", "suggestion", row.id,
            f"Rechecked (kept open — {res.completeness}): {row.title}"[:500],
            changes={"recheck_outcome": [None, res.outcome], "evidence_completeness": [None, res.completeness]},
        )
    else:
        if operational_cases.operational(row):
            operational_cases.record(db, row, who, now, "recheck", res.message)
        audit.record(
            db, who, "recheck", "suggestion", row.id,
            f"Rechecked ({res.outcome}): {row.title}"[:500],
            changes={"recheck_outcome": [None, res.outcome]},
        )

    db.flush()
    return row, res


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
        "case_owner_id": row.case_owner_id,
        "confidence": row.confidence, "internal_url": evidence.get("internal_url"),
        "explorer_url": evidence.get("explorer_url"), "external_links": evidence.get("external_links", []),
        "signal_keys": evidence.get("signal_keys", []), "evidence": evidence,
        "proposed_changes": row.proposed_changes_json,
        "snoozed_until": row.snoozed_until.isoformat() if row.snoozed_until else None,
        "resolved_by": row.resolved_by, "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        "dismiss_reason": row.dismiss_reason,
        "last_rechecked_at": row.last_rechecked_at.isoformat() if row.last_rechecked_at else None,
        "recheck_outcome": row.recheck_outcome,
        "auto_close_policy": row.auto_close_policy,
        "evidence_completeness": row.evidence_completeness,
        "feed_completeness_note": evidence.get("feed_completeness_note") or "",
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def list_suggestions(db: Session, company_id: int | Iterable[int], *, status: str | None = "pending",
                     tier: str | None = None, severity: str | None = None, entity_type: str | None = None,
                     rule_key: str | None = None, limit: int = DEFAULT_LIMIT, offset: int = 0,
                     today: date | None = None) -> dict:
    """The suggestions of one company (or several), most severe first, newest first within a severity."""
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


__all__ = ["EvaluationResult", "RecheckResult", "SuggestionQueryError", "as_dict", "evaluate",
           "evaluate_locked", "list_suggestions", "recheck_row", "recheck_suggestion"]
