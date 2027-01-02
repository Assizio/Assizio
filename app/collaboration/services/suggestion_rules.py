"""The Tier 1 suggestion rules (3.12.0, #522 Phase 3, Slice 3B): deterministic, zero LLM cost, one registry.

Each rule is a ``Rule`` in ``RULES`` that, given one company, returns ``Candidate`` records; the evaluator
(app/collaboration/services/suggestion_inbox.py) turns them into ``Suggestion`` rows idempotently. Adding a rule is
adding an entry here, nothing else.

Rules:
- No risk math here. A risk that is a governance signal comes from app/platform/services/signals.py
  (``GovernanceSignalRegistry``); a relationship comes from the graph (``EntityLink``, active edges in the company);
  whether a tool is an inventory source or a security control comes from its ``ConnectorCapabilities.coverage_role``
  (app/reporting/services/coverage_gaps.py), never from a vendor name; criticality and personal data come from the
  entity registry's risk hydrators (app/register/services/explorer.py), loaded once per run and cached.
- A rule reads in a fixed number of statements per company, however many entities it finds.
- The eight register & identity checks (``leaver``, ``warranty``, ``unseen``, ``end_of_support``, ``dormant_admin``,
  ``leaver_access``, ``risky_app``, ``guest_privilege``) are first-class stored rules in the unified Governance Inbox
  (Wave 17, Item 15): their dismissals, snoozes, owners, rechecks, and history live directly in ``suggestions`` and
  ``case_events``.

The five compound rules:
- ``coverage_drift``: an active asset older than DRIFT_ABSENT_DAYS that an inventory source listed within
  DRIFT_RECENT_HOURS, missing for more than DRIFT_ABSENT_DAYS from at least one switched-on security control.
- ``compound_pii_risk``: an asset or business application holding personal data with ``critical_vulns``,
  ``eos_software``, ``dpa_missing`` or ``owner_unconfirmed``.
- ``renewal_risk``: a synced contract ending within RENEWAL_WINDOW_DAYS, linked in the graph to a critical or
  personal-data application or asset, whose supplier (the contract's, or the linked record's) has ``dpa_missing`` or a
  supplier review past its date (ISO 27001 A.5.19 to A.5.22).
- ``leaver_exposure``: a person with ``inactive_leaver`` still at one end of an active ``used_by``, ``administers``
  or ``owned_by`` edge.
- ``critical_cert_expiry``: a certificate with ``expiring_cert`` (within signals.CERT_WINDOW_DAYS, 30) that has an
  active ``secures`` edge to a critical or personal-data application or asset.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app import constants
from app.platform.services import entity_registry, signals

Ref = tuple[str, int]

SEVERITIES = ("critical", "high", "medium", "low", "info")
SEVERITY_RANK = {name: len(SEVERITIES) - i for i, name in enumerate(SEVERITIES)}  # critical 5 ... info 1

DRIFT_RECENT_HOURS = 24
DRIFT_ABSENT_DAYS = 14
RENEWAL_WINDOW_DAYS = 60
LEAVER_EDGES = ("used_by", "administers", "owned_by")
CRITICAL_PATH_TYPES = ("asset", "business_app")
SUPPLIER_REVIEW_CONTROLS = ("ISO27001:A.5.19", "ISO27001:A.5.20", "ISO27001:A.5.21", "ISO27001:A.5.22")
MAX_RELATED = 25  # related records kept in one suggestion's evidence

# The legacy checks' severities (the checks themselves carry none). An ended warranty or support is one step worse.
LEGACY_SEVERITY = {"leaver": "high", "warranty": "low", "unseen": "medium", "end_of_support": "medium",
                   "dormant_admin": "high", "leaver_access": "high", "risky_app": "high", "guest_privilege": "medium"}
LEGACY_WORSE_WHEN_PAST = {"warranty": "medium", "end_of_support": "high"}


# ------------------------------------------------------------------ records
@dataclass
class Candidate:
    rule_key: str
    company_id: int
    severity: str
    title: str
    rationale: str
    entity_type: str | None = None
    entity_id: int | None = None
    subject_key: str | None = None
    evidence: dict = field(default_factory=dict)
    proposed_changes: dict | None = None
    confidence: float = 1.0
    # 3.13.0 (#185): a rule that files several suggestions about one entity (observed connections: one per target) adds
    # this to the fingerprint, so each keeps its own identity.
    fingerprint_key: str | None = None

    @property
    def ref(self) -> Ref | None:
        return (self.entity_type, int(self.entity_id)) if self.entity_type and self.entity_id is not None else None

    @property
    def fingerprint(self) -> str:
        if self.rule_key == "security_exposure" and self.fingerprint_key:
            return f"{self.rule_key}:{self.fingerprint_key}"[:200]
        if self.fingerprint_key and self.entity_type and self.entity_id is not None:
            return f"{self.rule_key}:{self.entity_type}:{int(self.entity_id)}:{self.fingerprint_key}"[:200]
        return fingerprint(self.rule_key, self.entity_type, self.entity_id, self.subject_key)


def fingerprint(rule_key: str, entity_type: str | None, entity_id: int | None, subject_key: str | None) -> str:
    """The stable per-company identity of a suggestion (#522 invariant 5)."""
    if entity_type and entity_id is not None:
        return f"{rule_key}:{entity_type}:{int(entity_id)}"
    return f"{rule_key}:subject:{subject_key}"[:200]


class Run:
    """One evaluation: the day, and what the rules share (the legacy checks, hydrated nodes, signals)."""

    def __init__(self, db: Session, today: date, now: datetime, legacy_base: list | None = None):
        self.db, self.today, self.now = db, today, now
        self.legacy_base = legacy_base  # the legacy checks' list, when the caller already has it
        self.withheld_directory: set[tuple[str, str]] = set()
        self._cache: dict[str, Any] = {}
        self._nodes: dict[Ref, Any] = {}

    def cached(self, key: str, make: Callable[[], Any]) -> Any:
        if key not in self._cache:
            self._cache[key] = make()
        return self._cache[key]

    def hydrate(self, refs: Iterable[Ref]) -> dict[Ref, Any]:
        """Each ref's NodeInfo (label, criticality, has_pii, external_links), one statement per type."""
        import app.platform.services.entity_hydrators  # noqa: F401 - registers the hydrators on the entity registry
        from app.register.services.search_scope import LEVEL_REGISTER, SearchScope

        scope = SearchScope(LEVEL_REGISTER, role="admin", every_company=True)  # a background run reads as the register itself
        wanted: dict[str, set[int]] = defaultdict(set)
        for ref in refs:
            if ref not in self._nodes and entity_registry.is_entity_type(ref[0]):
                wanted[ref[0]].add(int(ref[1]))
        for entity_type, ids in wanted.items():
            hydrator = entity_registry.get(entity_type).risk_hydrator
            found = hydrator(self.db, sorted(ids), scope, self.today) if hydrator else {}
            for i in ids:
                self._nodes[(entity_type, i)] = found.get(i)
        return {ref: self._nodes.get(ref) for ref in refs}

    def is_critical_or_pii(self, ref: Ref) -> bool:
        info = self.hydrate([ref]).get(ref)
        return bool(info is not None and (info.criticality == "critical" or info.has_pii))

    def signals(self, keys: tuple[str, ...], refs: Iterable[Ref]) -> dict[Ref, list[signals.GovernanceSignal]]:
        refs = list(refs)
        return signals.GovernanceSignalRegistry(keys).by_entity(self.db, refs, self.today) if refs else {}


@dataclass(frozen=True)
class Rule:
    key: str
    label: str
    evaluate: Callable[[Run, int], list[Candidate]]
    # 3.13.0 (#185): a dismissed suggestion of this rule is filed again after this many days (None: only when the risk
    # gets worse, facts change, or clears and returns, as for every other rule).
    dismiss_days: int | None = None
    # Wave 17 (Item 15): safe_when_complete auto-closes once complete evidence confirms clearance;
    # manual_confirm_only requires a human decision.
    auto_close_policy: str = "safe_when_complete"


# ------------------------------------------------------------------ helpers
def _criteria(entity_type: str, company_id: int) -> list:
    return entity_registry.get(entity_type).criteria(company_id)


def _signal_evidence(found: Iterable[signals.GovernanceSignal]) -> dict:
    found = list(found)
    return {"signal_keys": sorted({s.signal_key for s in found}),
            "signals": [{"signal_key": s.signal_key, "severity": s.severity, "reason": s.reason,
                         "framework_controls": list(s.framework_controls), "metrics": dict(s.metrics)}
                        for s in found],
            "external_links": [dict(link) for s in found for link in s.deep_links if link.get("source") != "assizio"]}


def _related(refs: Iterable[tuple[str, int, str]]) -> list[dict]:
    return [{"entity_type": t, "entity_id": int(i), "relationship": rel,
             "internal_url": entity_registry.detail_url(t, i)} for t, i, rel in list(refs)[:MAX_RELATED]]


def _label(run: Run, ref: Ref) -> str:
    info = run.hydrate([ref]).get(ref)
    return info.label if info is not None and info.label else f"{entity_registry.get(ref[0]).label} {ref[1]}"


def _active_edges(run: Run, company_id: int, relationships: tuple[str, ...], *ends: Any) -> list[tuple]:
    from app.models import EntityLink

    query = select(EntityLink.source_type, EntityLink.source_id, EntityLink.target_type, EntityLink.target_id,
                   EntityLink.relationship_type).where(
        EntityLink.company_id == company_id, EntityLink.status == "active",
        EntityLink.relationship_type.in_(relationships), or_(*ends))
    return list(run.db.execute(query).all())


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# ------------------------------------------------------------------ the eight register & identity checks
def directory_subject_companies(db: Session, subjects: Iterable[str | None]) -> dict[str, int | None]:
    """Recheck tenant and asset ownership for new and historical directory cases."""
    from itertools import batched

    from app.ids import parse_id
    from app.models import Asset, Company, DirectoryApp
    from app.register.services import teams

    keys = {s for s in subjects if s and s.startswith(("account:", "app:"))}
    if not keys:
        return {}
    bindings = dict(db.execute(select(teams.directory_bindings())).all())
    fallback = None
    if not bindings:
        companies = list(db.scalars(select(Company.id).limit(2)))
        if len(companies) == 1:
            fallback = companies[0]

    result: dict[str, int | None] = dict.fromkeys(keys)
    apps = []
    for subject in keys:
        kind, _, rest = subject.partition(":")
        if kind == "account":
            result[subject] = bindings.get(rest.partition(":")[0].lower(), fallback)
        elif (app_id := parse_id(rest)) is not None:
            apps.append(app_id)
    # A provider's publisher tenant is unrelated to the customer's directory.
    # Withhold the case if an asset is still linked to another company.
    for batch in batched(apps, 500):
        query = (select(DirectoryApp.id, DirectoryApp.tenant_id, DirectoryApp.asset_id, Asset.company_id)
                 .outerjoin(Asset, Asset.id == DirectoryApp.asset_id).where(DirectoryApp.id.in_(batch)))
        for key, tenant, asset, asset_company in db.execute(query):
            company = bindings.get(tenant.lower(), fallback)
            if asset is None or asset_company == company:
                result[f"app:{key}"] = company
    return result


DIRECTORY_PERSON_RULES = frozenset({"dormant_admin", "guest_privilege", "leaver_access"})


def directory_people(db: Session, cases: Iterable[tuple[int, str, str | None, dict]]) -> dict[int, int | None]:
    """Check the person, tenants and assets contributing to each case, including delegation by email."""
    from itertools import batched

    from app.ids import MAX_ID, parse_id
    from app.models import Asset, Company, User
    from app.register.services import teams

    pending = {}
    for key, rule, subject, evidence in cases:
        if rule not in DIRECTORY_PERSON_RULES or not subject:
            continue
        tenants = evidence.get("directory_tenants")
        assets = evidence.get("directory_assets")
        kind, _, rest = subject.partition(":")
        if kind == "person":
            pending[key] = (parse_id(rest), None, tenants, assets)
        elif kind == "account":
            tenant = rest.partition(":")[0]
            # An account with roles alone is already covered by directory_subject_companies.
            if tenants != [tenant] or assets != []:
                pending[key] = (None, tenant, tenants, assets)
    if not pending:
        return {}
    people = {}
    for batch in batched({pid for pid, _, _, _ in pending.values() if pid}, 500):
        people.update(db.execute(select(User.id, User.company_id).where(User.id.in_(batch))).all())

    owners = {}
    asset_ids = {aid for _, _, _, ids in pending.values() if isinstance(ids, list)
                 for aid in ids if type(aid) is int and 0 < aid <= MAX_ID}
    for batch in batched(asset_ids, 500):
        owners.update(db.execute(select(Asset.id, Asset.company_id).where(Asset.id.in_(batch))).all())
    bindings = dict(db.execute(select(teams.directory_bindings())).all())
    companies = [] if bindings else list(db.scalars(select(Company.id).limit(2)))
    standalone = companies[0] if len(companies) == 1 else None
    result: dict[int, int | None] = dict.fromkeys(pending)
    for key, (pid, tenant, tenants, assets) in pending.items():
        company = bindings.get(tenant.lower(), standalone) if tenant else people.get(pid)
        if not company:
            continue
        # Old cases without sources need fresh evidence in a mapped or multi-company register.
        if standalone:
            result[key] = company
        elif (isinstance(tenants, list) and tenants and isinstance(assets, list)
              and all(isinstance(t, str) and bindings.get(t.lower()) == company for t in tenants)
              and all(type(aid) is int and owners.get(aid) == company for aid in assets)):
            result[key] = company
    return result


def _legacy_all(run: Run) -> list[Candidate]:
    from app.collaboration.services import suggestions as legacy
    from app.models import Asset

    db = run.db
    found = (list(run.legacy_base) if run.legacy_base is not None
             else legacy._all(db, run.today, run.now, legacy.thresholds(db), None))
    sources = {}
    for idx, s in enumerate(found):
        if s.kind != legacy.IDENTITY_KIND or getattr(s.record, "directory_tenants", None) is None:
            continue
        tenants = set(s.record.directory_tenants)
        tenants.update(i.tenant_id for i in s.record.items if i.tenant_id)
        sources[idx] = {"directory_tenants": sorted(tenants), "directory_assets": sorted(s.record.asset_ids())}
    people = directory_people(db, ((idx, s.check, s.extra.get("subject"), sources.get(idx, {}))
                                   for idx, s in enumerate(found) if s.kind == legacy.IDENTITY_KIND))
    accounts = directory_subject_companies(db, (s.extra.get("subject") for s in found if s.kind == legacy.IDENTITY_KIND))
    default_company = db.execute(select(func.first_company_id())).scalar()
    out = []
    for idx, s in enumerate(found):
        check = legacy.CHECKS[s.check]
        severity = LEGACY_SEVERITY.get(s.check, "medium")
        if s.due is not None and s.due < run.today and s.check in LEGACY_WORSE_WHEN_PAST:
            severity = LEGACY_WORSE_WHEN_PAST[s.check]
        entity_type = entity_id = subject = None
        company = s.company_id
        if s.kind == "asset":
            record = s.record if isinstance(s.record, Asset) else None
            entity_type = entity_registry.entity_type_for_asset(record.category if record is not None else None)
            entity_id = s.record_id
        elif s.kind == legacy.IDENTITY_KIND:
            subject = str(s.extra.get("subject", ""))[:120]
            kind, _, rest = subject.partition(":")
            if kind == "person":
                company = people.get(idx)
                if not company:
                    run.withheld_directory.add((s.check, subject))
                    continue
                entity_type, entity_id = "person", int(rest)
            elif kind in ("account", "app"):
                company = accounts.get(subject)
                if company is None:
                    run.withheld_directory.add((s.check, subject))
                    continue
                if idx in people and people[idx] != company:
                    run.withheld_directory.add((s.check, subject))
                    continue
        else:
            continue  # no other record kind is left (#418)
        title = f"{check.label}: {s.name}" if s.name else check.label
        out.append(Candidate(
            rule_key=s.check, company_id=int(company or default_company), severity=severity, title=title[:300],
            rationale=f"{s.why} {check.step}".strip(), entity_type=entity_type, entity_id=entity_id,
            subject_key=subject,
            evidence={**sources.get(idx, {}), "facts": s.fingerprint, "record_name": s.name, "due": s.due.isoformat() if s.due else None,
                      "step": check.step, "service_desk_template": check.template, "page_url": s.link,
                      "signal_keys": []}))
    return out


def _legacy_rule(check_key: str) -> Callable[[Run, int], list[Candidate]]:
    def evaluate(run: Run, company_id: int) -> list[Candidate]:
        return [c for c in run.cached("legacy", lambda: _legacy_all(run))
                if c.rule_key == check_key and c.company_id == company_id]
    return evaluate


# ------------------------------------------------------------------ coverage_drift
def _coverage_drift(run: Run, company_id: int) -> list[Candidate]:
    from app.connectors import registry
    from app.connectors.services import sightings
    from app.models import Asset, Integration
    from app.platform.services import entitlements

    if not entitlements.active_can_write(entitlements.INTELLIGENCE):
        return []
    ent = entitlements.active()
    db = run.db
    on = {
        k
        for k in db.execute(select(Integration.kind).where(Integration.company_id == company_id,
                                                           Integration.enabled.is_(True))).scalars()
        if ent is None or entitlements.connector_allowed(ent, k, write=True)
    }
    inventory = [k for k in constants.CONNECTOR_KINDS if k in on and registry.capabilities(k).coverage_role == "inventory_source"]
    security = [k for k in constants.CONNECTOR_KINDS if k in on and registry.capabilities(k).coverage_role == "security_control"]
    if not inventory or not security:
        return []
    recent = run.now - timedelta(hours=DRIFT_RECENT_HOURS)
    absent = run.now - timedelta(days=DRIFT_ABSENT_DAYS)
    rows = db.execute(select(
        Asset.id,
        *(sightings.seen_clause(k, recent).label(f"inv_{k}") for k in inventory),
        *(sightings.seen_clause(k, absent).label(f"sec_{k}") for k in security),
    ).where(*_criteria("asset", company_id), Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
            Asset.created_at <= absent, or_(*(sightings.seen_clause(k, recent) for k in inventory)),
            or_(*(~sightings.seen_clause(k, absent) for k in security)))).all()
    if not rows:
        return []
    from app.platform import extensions

    exempt_fn = extensions.load().capability("coverage.exempt_asset_ids")
    exempt_by_tool: dict[str, set[int]] = (
        exempt_fn(db, company_id=company_id, tool_kinds=security, now=run.now)
        if callable(exempt_fn)
        else {}
    )
    refs = [("asset", r[0]) for r in rows]
    run.hydrate(refs)
    gaps = run.signals(("coverage_gap",), refs)
    out = []
    for row in rows:
        asset_id = row[0]
        seen_by = [k for i, k in enumerate(inventory) if row[1 + i]]
        missing = [
            k
            for i, k in enumerate(security)
            if not row[1 + len(inventory) + i] and int(asset_id) not in exempt_by_tool.get(k, ())
        ]
        if not missing:
            continue
        ref = ("asset", asset_id)
        labels = [sightings.TOOL_LABELS.get(k, k) for k in missing]
        evidence = _signal_evidence(gaps.get(ref, ()))
        evidence.update({"seen_by_inventory": seen_by, "missing_controls": missing,
                         "recent_hours": DRIFT_RECENT_HOURS, "absent_days": DRIFT_ABSENT_DAYS})
        out.append(Candidate(
            "coverage_drift", company_id, "high" if run.is_critical_or_pii(ref) else "medium",
            f"Coverage drift: {_label(run, ref)}",
            f"Listed by {', '.join(sightings.TOOL_LABELS.get(k, k) for k in seen_by)} in the last "
            f"{DRIFT_RECENT_HOURS} hours, but not seen by {', '.join(labels)} for more than {DRIFT_ABSENT_DAYS} days. "
            "Check the security agent is installed and reporting.",
            "asset", asset_id, evidence=evidence))
    return out


# ------------------------------------------------------------------ compound_pii_risk
PII_RISK_SIGNALS = ("critical_vulns", "eos_software", "dpa_missing", "owner_unconfirmed")


def _compound_pii_risk(run: Run, company_id: int) -> list[Candidate]:
    from app.models import Asset, BusinessApplication

    db = run.db
    assets = db.execute(select(Asset.id).where(*_criteria("asset", company_id), Asset.contains_personal_data.is_(True),
                                               Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES))).scalars()
    apps = db.execute(select(BusinessApplication.id).where(
        *_criteria("business_app", company_id), BusinessApplication.processes_pii.is_(True),
        BusinessApplication.status != "decommissioned")).scalars()
    refs = [("asset", i) for i in assets] + [("business_app", i) for i in apps]
    found = run.signals(PII_RISK_SIGNALS, refs)
    if not found:
        return []
    run.hydrate(found)
    out = []
    for ref, sigs in sorted(found.items()):
        keys = {s.signal_key for s in sigs}
        severity = "critical" if "critical_vulns" in keys else "high"
        reasons = " ".join(s.reason for s in sigs)
        out.append(Candidate(
            "compound_pii_risk", company_id, severity, f"Personal data at compound risk: {_label(run, ref)}",
            f"Holds personal data and: {reasons} Fix these first; together they put personal data at risk.",
            ref[0], ref[1], evidence=_signal_evidence(sigs)))
    return out


# ------------------------------------------------------------------ renewal_risk
def _supplier_review_overdue(run: Run, supplier_ids: Iterable[int]) -> dict[int, date]:
    """Suppliers whose register review date has passed (no governance signal covers it yet)."""
    from app.models import Supplier

    ids = sorted(set(supplier_ids))
    if not ids:
        return {}
    return dict(run.db.execute(select(Supplier.id, Supplier.next_review_date).where(
        Supplier.id.in_(ids), Supplier.next_review_date.isnot(None), Supplier.next_review_date < run.today)).all())


def _renewal_risk(run: Run, company_id: int) -> list[Candidate]:
    from app.models import Asset, BusinessApplication, Contract, EntityLink

    db = run.db
    contracts = dict(db.execute(select(Contract.id, Contract.supplier_id).where(
        *_criteria("contract", company_id), Contract.source_system != "manual", Contract.sync_status != "stale",
        Contract.end_date.isnot(None), Contract.end_date >= run.today,
        Contract.end_date <= run.today + timedelta(days=RENEWAL_WINDOW_DAYS),
        Contract.status.not_in(signals.CLOSED_CONTRACT_STATUSES))).all())
    if not contracts:
        return []
    ids = sorted(contracts)
    edges = _active_edges(run, company_id, tuple(constants.EDGE_RELATIONSHIPS), and_(
        EntityLink.source_type == "contract", EntityLink.source_id.in_(ids),
        EntityLink.target_type.in_(CRITICAL_PATH_TYPES)), and_(
        EntityLink.target_type == "contract", EntityLink.target_id.in_(ids),
        EntityLink.source_type.in_(CRITICAL_PATH_TYPES)))
    linked: dict[int, set[tuple[str, int, str]]] = defaultdict(set)
    for s_type, s_id, t_type, t_id, rel in edges:
        if s_type == "contract":
            linked[s_id].add((t_type, t_id, rel))
        else:
            linked[t_id].add((s_type, s_id, rel))
    run.hydrate({(t, i) for refs in linked.values() for t, i, _ in refs})
    hot = {cid: sorted(r for r in refs if run.is_critical_or_pii((r[0], r[1]))) for cid, refs in linked.items()}
    hot = {cid: refs for cid, refs in hot.items() if refs}
    if not hot:
        return []
    app_ids = {i for refs in hot.values() for t, i, _ in refs if t == "business_app"}
    asset_ids = {i for refs in hot.values() for t, i, _ in refs if t == "asset"}
    record_supplier: dict[Ref, int] = {}
    if app_ids:
        record_supplier.update({("business_app", i): s for i, s in db.execute(select(
            BusinessApplication.id, BusinessApplication.supplier_id).where(
            BusinessApplication.id.in_(sorted(app_ids)), BusinessApplication.supplier_id.isnot(None))).all()})
    if asset_ids:
        record_supplier.update({("asset", i): s for i, s in db.execute(select(Asset.id, Asset.supplier_id).where(
            Asset.id.in_(sorted(asset_ids)), Asset.supplier_id.isnot(None))).all()})
    suppliers_of = {cid: sorted({contracts[cid]} - {None} | {record_supplier[(t, i)] for t, i, _ in refs
                                                           if (t, i) in record_supplier})
                    for cid, refs in hot.items()}
    every_supplier = {s for sids in suppliers_of.values() for s in sids}
    dpa = run.signals(("dpa_missing",), [("supplier", s) for s in every_supplier])
    overdue = _supplier_review_overdue(run, every_supplier)
    end_dates = dict(db.execute(select(Contract.id, Contract.end_date).where(Contract.id.in_(sorted(hot)))).all())
    run.hydrate([("contract", cid) for cid in hot] + [("supplier", s) for s in every_supplier])
    out = []
    for cid in sorted(hot):
        dpa_sigs = [sig for s in suppliers_of[cid] for sig in dpa.get(("supplier", s), ())]
        late = {s: overdue[s] for s in suppliers_of[cid] if s in overdue}
        if not dpa_sigs and not late:
            continue
        days = (end_dates[cid] - run.today).days
        problems = [f"{_label(run, ('supplier', s))} has no data processing agreement on record"
                    for s in sorted({sig.entity_id for sig in dpa_sigs})]
        problems += [f"{_label(run, ('supplier', s))}'s supplier review was due on {d:%d %b %Y}"
                     for s, d in sorted(late.items())]
        names = ", ".join(_label(run, (t, i)) for t, i, _ in hot[cid][:3])
        evidence = _signal_evidence(dpa_sigs)
        if late:
            evidence["signal_keys"] = sorted({*evidence["signal_keys"], "supplier_review_overdue"})
            evidence["supplier_review_overdue"] = [{"supplier_id": s, "next_review_date": d.isoformat(),
                                                    "framework_controls": list(SUPPLIER_REVIEW_CONTROLS)}
                                                   for s, d in sorted(late.items())]
        evidence.update({"days_to_renewal": days, "related": _related(hot[cid]),
                         "supplier_ids": suppliers_of[cid]})
        out.append(Candidate(
            "renewal_risk", company_id, "critical" if days <= 30 else "high",
            f"High-impact renewal: {_label(run, ('contract', cid))}",
            f"Renews in {_plural(days, 'day')} and supports {names}. " + "; ".join(problems) + ". "
            "Settle this before the contract renews.",
            "contract", cid, evidence=evidence))
    return out


# ------------------------------------------------------------------ leaver_exposure
def _leaver_exposure(run: Run, company_id: int) -> list[Candidate]:
    from app.models import EntityLink

    edges = _active_edges(run, company_id, LEAVER_EDGES, EntityLink.source_type == "person",
                          EntityLink.target_type == "person")
    held: dict[int, set[tuple[str, int, str]]] = defaultdict(set)
    for s_type, s_id, t_type, t_id, rel in edges:
        if s_type == "person":
            held[s_id].add((t_type, t_id, rel))
        if t_type == "person":
            held[t_id].add((s_type, s_id, rel))
    gone = run.signals(("inactive_leaver",), [("person", p) for p in held])
    if not gone:
        return []
    run.hydrate(list(gone) + [(t, i) for (_, p), _s in gone.items() for t, i, _ in held[p]])
    out = []
    for (_, person_id), sigs in sorted(gone.items()):
        refs = sorted(held[person_id])
        counts: dict[str, int] = defaultdict(int)
        for _, _, rel in refs:
            counts[rel] += 1
        words = ", ".join(f"{_plural(n, constants.EDGE_RELATIONSHIPS[rel].lower() + ' link')}"
                          for rel, n in sorted(counts.items()))
        evidence = _signal_evidence(sigs)
        evidence.update({"edge_counts": dict(counts), "related": _related(refs)})
        out.append(Candidate(
            "leaver_exposure", company_id, "critical" if counts.get("administers") else "high",
            f"Leaver still holds access: {_label(run, ('person', person_id))}",
            f"{' '.join(s.reason for s in sigs)} Still holds {words}. Recover the devices, remove the admin roles "
            "and hand over what they owned.",
            "person", person_id, evidence=evidence))
    return out


# ------------------------------------------------------------------ critical_cert_expiry
def _critical_cert_expiry(run: Run, company_id: int) -> list[Candidate]:
    from app.models import EntityLink

    edges = _active_edges(run, company_id, ("secures",), and_(
        EntityLink.source_type == "certificate", EntityLink.target_type.in_(CRITICAL_PATH_TYPES)))
    secures: dict[int, set[tuple[str, int, str]]] = defaultdict(set)
    for _s_type, s_id, t_type, t_id, rel in edges:
        secures[s_id].add((t_type, t_id, rel))
    expiring = run.signals(("expiring_cert",), [("certificate", c) for c in secures])
    if not expiring:
        return []
    run.hydrate(list(expiring) + [(t, i) for (_, c) in expiring for t, i, _ in secures[c]])
    out = []
    for (_, cert_id), sigs in sorted(expiring.items()):
        hot = sorted(r for r in secures[cert_id] if run.is_critical_or_pii((r[0], r[1])))
        if not hot:
            continue
        worst = max(sigs, key=lambda s: signals.SEVERITY_RANK[s.severity])
        names = ", ".join(_label(run, (t, i)) for t, i, _ in hot[:3])
        evidence = _signal_evidence(sigs)
        evidence.update({"related": _related(hot), "days_to_expiry": worst.metrics.get("days_to_expiry")})
        out.append(Candidate(
            "critical_cert_expiry", company_id, "critical" if worst.severity in ("critical", "high") else "high",
            f"Certificate on a critical path: {_label(run, ('certificate', cert_id))}",
            f"{worst.reason} It secures {names}. Renew and deploy it before it expires.",
            "certificate", cert_id, evidence=evidence))
    return out


# ------------------------------------------------------------------ the registry
def _legacy_rules() -> list[Rule]:
    from app.collaboration.services.suggestions import CHECKS

    return [Rule(key, check.label, _legacy_rule(key)) for key, check in CHECKS.items()]


COMPOUND_RULES: tuple[Rule, ...] = (
    Rule("coverage_drift", "Coverage drift", _coverage_drift),
    Rule("compound_pii_risk", "Personal data at compound risk", _compound_pii_risk),
    Rule("renewal_risk", "High-impact renewal risk", _renewal_risk),
    Rule("leaver_exposure", "Leaver still holds access", _leaver_exposure),
    Rule("critical_cert_expiry", "Certificate expiring on a critical path", _critical_cert_expiry),
)


# 3.13.0: rules kept in the module of the feature they watch, each exposing ``RULES`` (a tuple of ``Rule``): the
# lifecycle checks (#218), observed connections (#185) and business services (#186). Imported when the registry is
# read, so those modules may import this one.
EXTRA_RULE_MODULES = (
    "app.collaboration.services.evidence_reviews",
    "app.collaboration.services.lifecycle_checks",
)


def _extra_rules(*, write: bool = False) -> list[Rule]:
    import importlib

    from app.platform import extensions
    from app.platform.services import entitlements

    found = [rule for name in EXTRA_RULE_MODULES for rule in importlib.import_module(name).RULES]
    for spec in extensions.load().suggestion_providers():
        if spec.entitlement:
            allowed = (
                entitlements.active_can_write(spec.entitlement)
                if write
                else entitlements.active_can_read(spec.entitlement)
            )
            if not allowed:
                continue
        found.extend(spec.provider())
    return found


def is_identity_rule(key: str) -> bool:
    """Whether a suggestion rule governs identity/NHI/leaver records (requiring identity RBAC/domain access)."""
    from app.collaboration.services import suggestions

    check = suggestions.CHECKS.get(key)
    return (
        key == "leaver_exposure"
        or key.startswith("nhi_")
        or bool(check and check.kind == suggestions.IDENTITY_KIND)
    )


def source_module(key: str, tier: str = "deterministic") -> str:
    """Stored cases retain their source even when its provider is no longer installed."""
    from app.collaboration.services import suggestion_actions
    from app.platform.services import entitlements

    if (
        tier == "ai_enrichment"
        or key in (
            suggestion_actions.OBSERVED_RULE,
            "coverage_drift",
            "coverage_policy_gap",
            "darktrace_model_breach",
            "security_exposure",
        )
        or key.startswith("service_")
        or is_identity_rule(key)
    ):
        return entitlements.INTELLIGENCE
    return ""


def rules(*, write: bool = False) -> dict[str, Rule]:
    """Every Tier 1 rule, the eight legacy checks first, by key."""
    from app.platform.services import entitlements

    # Evaluating a rule with no results closes its open cases. Omit unavailable rules altogether.
    allowed = entitlements.active_can_write if write else entitlements.active_can_read
    return {r.key: r for r in (*_legacy_rules(), *COMPOUND_RULES, *_extra_rules(write=write))
            if not (module := source_module(r.key)) or allowed(module)}


def rule_label(key: str) -> str:
    if key == "ai_entity_enrichment":
        return "AI proposal"
    rule = rules().get(key)
    return rule.label if rule is not None else key.replace("_", " ").capitalize()


__all__ = ["Candidate", "COMPOUND_RULES", "Rule", "Run", "SEVERITIES", "SEVERITY_RANK",
           "fingerprint", "rule_label", "rules"]
