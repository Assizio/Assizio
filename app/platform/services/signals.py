"""The governance signal registry (3.11.0, #521 Phase 2, Slice 2C, Scalability Contract #3).

Every core risk and compliance check is written once, here, and returns the same record, ``GovernanceSignal``. The
Explorer's risk overlays (app/register/services/explorer.py) use it now. Reporting and the ISO 27001 packs (Slice 2E)
and the Phase 3 assistant tools and suggestions are meant to use it too, so none of them repeats this logic.

Rules:
- One evaluator per ``signal_key`` (``SIGNAL_KEYS``, in that order). An evaluator says which entity types it applies to
  and is called once per batch with every id of those types, so a batch costs at most one statement per evaluator
  (``coverage_gap`` first reads the switched-on tools and their periods), however many entities it holds. Never one query per entity.
- Severity is one of ``SEVERITIES`` (most severe first). ``framework_controls`` are the control references the signal
  is evidence for, written ``"<framework>:<control>"`` (``"ISO27001:A.5.19"``), so another framework is added by
  adding references, not code.
- ``deep_links`` are ``{label, url, source}``: the Assizio page that shows the problem first, then the tool that
  holds the detail, when one does. ``metrics`` carries the numbers behind a signal (``critical_vuln_count``,
  ``days_to_expiry``) so callers can show them without counting again.
- Evaluators only read. They take ``today`` so tests and reports can fix the day.
- The thresholds (``CONTRACT_WINDOW_DAYS``, ``CERT_WINDOW_DAYS``, ``APP_CONFIRM_MONTHS``) are the defaults the
  register's own pages use for "renewing soon", "expiring" and the yearly owner confirmation.

The checks:
- ``dpa_missing``: a supplier that processes personal data with no data processing agreement on record, and a
  business application that processes personal data through such a supplier.
- ``critical_vulns``: an asset with open critical vulnerabilities in the latest vulnerability counts.
- ``eos_software``: an asset with software past end of support (software posture or the vulnerability tool), or whose
  own vendor support has ended.
- ``coverage_gap``: an active asset that an inventory tool sees and no switched-on security tool sees, using the same
  sightings rule as the coverage gap report. No signal at all while no security tool is switched on.
- ``owner_unconfirmed``: an active asset with an owner whose confirmation is due, and a business application whose
  owner has not confirmed it within APP_CONFIRM_MONTHS.
- ``unclassified``: an active asset or business application with no information classification.
- ``expiring_contract``: a contract ending within CONTRACT_WINDOW_DAYS that is not renewed, cancelled or lapsed.
- ``expiring_cert``: a certificate expired or expiring within CERT_WINDOW_DAYS.
- ``inactive_leaver``: a person who has left (app/reporting/services/leavers.py ``leaver_clause``).
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from sqlalchemy import Integer, and_, any_, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session

from app import constants

SEVERITIES = ("critical", "high", "medium", "low")
SEVERITY_RANK = {name: len(SEVERITIES) - i for i, name in enumerate(SEVERITIES)}  # critical 4 ... low 1
CONTRACT_WINDOW_DAYS = 90
CERT_WINDOW_DAYS = 30
APP_CONFIRM_MONTHS = 12
CLOSED_CONTRACT_STATUSES = ("renewed", "cancelled", "lapsed")
CERTIFICATE_CATEGORY = "certificate"

Ref = tuple[str, int]  # (entity_type, entity_id)


@dataclass(frozen=True)
class GovernanceSignal:
    signal_key: str
    severity: str
    entity_type: str
    entity_id: int
    reason: str
    framework_controls: tuple[str, ...]
    deep_links: tuple[dict, ...] = ()
    metrics: Mapping[str, object] = field(default_factory=dict)

    @property
    def ref(self) -> Ref:
        return (self.entity_type, self.entity_id)

    def as_dict(self) -> dict:
        return {"signal_key": self.signal_key, "severity": self.severity, "reason": self.reason,
                "framework_controls": list(self.framework_controls), "deep_links": [dict(d) for d in self.deep_links]}


Evaluator = Callable[[Session, dict[str, list[int]], date], list[GovernanceSignal]]


@dataclass(frozen=True)
class SignalDef:
    key: str
    label: str
    entity_types: tuple[str, ...]
    framework_controls: tuple[str, ...]
    evaluate: Evaluator
    entitlement: str = ""  # optional commercial module key required to evaluate this signal


def _link(label: str, url: str, source: str = "assizio") -> dict:
    return {"label": label, "url": url, "source": source}


def _page(entity_type: str, entity_id: int) -> dict:
    from app.platform.services import entity_registry

    return _link("Open in Assizio", entity_registry.detail_url(entity_type, entity_id))


def _signal(key: str, severity: str, ref: Ref, reason: str, links: Iterable[dict] = (),
            metrics: Mapping[str, object] | None = None) -> GovernanceSignal:
    entry = REGISTRY.get(key)
    controls = entry.framework_controls if entry else ()
    return GovernanceSignal(key, severity, ref[0], int(ref[1]), reason, controls,
                            (_page(*ref), *links), dict(metrics or {}))


def _asset_ids(ids: dict[str, list[int]], *types: str) -> list[tuple[str, int]]:
    return [(t, i) for t in types for i in ids.get(t, ())]


def _by_id(refs: list[tuple[str, int]]) -> dict[int, str]:
    return {i: t for t, i in refs}


def _id_in(col, values: Iterable[int]):
    """Bind an integer id batch as a single PostgreSQL array parameter instead of N individual params."""
    return col == any_(literal([int(v) for v in values], ARRAY(Integer)))


# ------------------------------------------------------------------ evaluators
def _dpa_missing(db: Session, ids: dict[str, list[int]], today: date) -> list[GovernanceSignal]:
    from app.models import BusinessApplication, Supplier

    out: list[GovernanceSignal] = []
    if ids.get("supplier"):
        rows = db.execute(select(Supplier.id, Supplier.name).where(
            _id_in(Supplier.id, ids["supplier"]), Supplier.processes_personal_data.is_(True),
            Supplier.dpa_in_place.is_(False))).all()
        out += [_signal("dpa_missing", "high", ("supplier", sid),
                        f"{name} processes personal data and has no data processing agreement on record.")
                for sid, name in rows]
    if ids.get("business_app"):
        rows = db.execute(select(BusinessApplication.id, Supplier.name)
                          .join(Supplier, Supplier.id == BusinessApplication.supplier_id)
                          .where(_id_in(BusinessApplication.id, ids["business_app"]),
                                 BusinessApplication.processes_pii.is_(True), Supplier.dpa_in_place.is_(False))).all()
        out += [_signal("dpa_missing", "high", ("business_app", aid),
                        f"Processes personal data through {name}, which has no data processing agreement on record.")
                for aid, name in rows]
    return out


def _critical_vulns(db: Session, ids: dict[str, list[int]], today: date) -> list[GovernanceSignal]:
    from datetime import datetime, time
    from app.connectors.services import device_security
    from app.connectors.services.device_security import LINKS
    from app.models import DeviceSecurity, today_utc, utcnow

    refs = _asset_ids(ids, "asset", "certificate")
    if not refs:
        return []
    kind = _by_id(refs)
    now = utcnow() if today == today_utc() else datetime.combine(today, time(23, 59, 59))
    rows = db.execute(select(DeviceSecurity.asset_id, DeviceSecurity.source, DeviceSecurity.critical,
                             DeviceSecurity.high, DeviceSecurity.evidence_state, DeviceSecurity.synced_at,
                             DeviceSecurity.last_measured_at)
                      .where(_id_in(DeviceSecurity.asset_id, kind), DeviceSecurity.critical > 0)).all()
    totals: dict[int, list] = defaultdict(lambda: [0, 0, set(), None, None])
    for asset_id, source, critical, high, stored_state, synced_at, last_measured_at in rows:
        totals[asset_id][0] += critical or 0
        totals[asset_id][1] += high or 0
        totals[asset_id][2].add(source)
        eff = device_security.effective_state(stored_state, synced_at, last_measured_at, now=now)
        prev_eff = totals[asset_id][3]
        if prev_eff is None or (
            eff in device_security.UNVERIFIED_STATES
            and (
                prev_eff not in device_security.UNVERIFIED_STATES
                or device_security.UNVERIFIED_RANK[eff] > device_security.UNVERIFIED_RANK[prev_eff]
            )
        ):
            totals[asset_id][3] = eff
        measured = last_measured_at or synced_at
        if measured is not None and (totals[asset_id][4] is None or measured < totals[asset_id][4]):
            totals[asset_id][4] = measured
    out = []
    for asset_id, (critical, high, sources, eff_state, measured_at) in sorted(totals.items()):
        links = [_link(f"Open {s.title()}", LINKS[s], s) for s in sorted(sources) if s in LINKS]
        noun = "vulnerability" if critical == 1 else "vulnerabilities"
        reason = f"{critical} open critical {noun}."
        if eff_state in device_security.UNVERIFIED_STATES:
            label = device_security.STATE_LABELS.get(eff_state, eff_state).lower()
            when = f"last measured {measured_at:%d %b %Y}; " if measured_at else ""
            reason = f"{critical} open critical {noun} ({when}{label})."
        out.append(_signal("critical_vulns", "critical", (kind[asset_id], asset_id), reason, links,
                           {"critical_vuln_count": critical, "high_vuln_count": high,
                            "evidence_state": eff_state or device_security.STATE_MEASURED,
                            "last_measured_at": measured_at.isoformat() if measured_at else None}))
    return out


def _eos_software(db: Session, ids: dict[str, list[int]], today: date) -> list[GovernanceSignal]:
    from datetime import datetime, time
    from app.connectors.services import device_security
    from app.models import Asset, DeviceSecurity, DeviceSoftwarePosture, today_utc, utcnow

    if not ids.get("asset"):
        return []
    asset_ids = ids["asset"]
    now = utcnow() if today == today_utc() else datetime.combine(today, time(23, 59, 59))
    posture_sq = (
        select(
            DeviceSoftwarePosture.asset_id.label("asset_id"),
            DeviceSoftwarePosture.company_id.label("company_id"),
            func.sum(DeviceSoftwarePosture.eos_software_count).label("eos"),
            func.bool_or(DeviceSoftwarePosture.sync_status != "active").label("posture_stale"),
        )
        .where(_id_in(DeviceSoftwarePosture.asset_id, asset_ids))
        .group_by(DeviceSoftwarePosture.asset_id, DeviceSoftwarePosture.company_id)
        .subquery()
    )
    security_sq = (
        select(
            DeviceSecurity.asset_id.label("asset_id"),
            func.sum(DeviceSecurity.eos).label("eos"),
        )
        .where(_id_in(DeviceSecurity.asset_id, asset_ids))
        .group_by(DeviceSecurity.asset_id)
        .subquery()
    )
    link_sq = (
        select(
            DeviceSoftwarePosture.asset_id.label("asset_id"),
            DeviceSoftwarePosture.company_id.label("company_id"),
            func.concat(DeviceSoftwarePosture.source_system, " ", DeviceSoftwarePosture.external_url).label("source_url"),
        )
        .distinct(DeviceSoftwarePosture.asset_id, DeviceSoftwarePosture.company_id)
        .where(
            _id_in(DeviceSoftwarePosture.asset_id, asset_ids),
            DeviceSoftwarePosture.eos_software_count > 0,
            DeviceSoftwarePosture.external_url.like("https://%"),
        )
        .order_by(DeviceSoftwarePosture.asset_id, DeviceSoftwarePosture.company_id, DeviceSoftwarePosture.id)
        .subquery()
    )
    support_ended = and_(Asset.support_end.isnot(None), Asset.support_end < today)
    rows = db.execute(
        select(
            Asset.id,
            posture_sq.c.eos,
            security_sq.c.eos,
            support_ended,
            link_sq.c.source_url,
            posture_sq.c.posture_stale,
        )
        .outerjoin(posture_sq, and_(posture_sq.c.asset_id == Asset.id, posture_sq.c.company_id == Asset.company_id))
        .outerjoin(security_sq, security_sq.c.asset_id == Asset.id)
        .outerjoin(link_sq, and_(link_sq.c.asset_id == Asset.id, link_sq.c.company_id == Asset.company_id))
        .where(_id_in(Asset.id, asset_ids), or_(posture_sq.c.eos > 0, security_sq.c.eos > 0, support_ended))
    ).all()
    eos_sec_ids = [int(r[0]) for r in rows if (r[2] or 0) > 0]
    sec_meta: dict[int, tuple[str, datetime | None]] = {}
    if eos_sec_ids:
        for aid, stored_state, synced_at, last_measured_at in db.execute(
            select(
                DeviceSecurity.asset_id,
                DeviceSecurity.evidence_state,
                DeviceSecurity.synced_at,
                DeviceSecurity.last_measured_at,
            ).where(_id_in(DeviceSecurity.asset_id, eos_sec_ids), DeviceSecurity.eos > 0)
        ).all():
            eff = device_security.effective_state(stored_state, synced_at, last_measured_at, now=now)
            measured = last_measured_at or synced_at
            prev = sec_meta.get(int(aid))
            if prev is None or (
                eff in device_security.UNVERIFIED_STATES
                and (
                    prev[0] not in device_security.UNVERIFIED_STATES
                    or device_security.UNVERIFIED_RANK[eff] > device_security.UNVERIFIED_RANK[prev[0]]
                )
            ):
                sec_meta[int(aid)] = (eff, measured)
    out = []
    for asset_id, posture_eos, security_eos, ended, source_url, posture_stale in sorted(rows):
        eos = max(posture_eos or 0, security_eos or 0)
        eff_state, measured_at = sec_meta.get(int(asset_id), (device_security.STATE_MEASURED, None))
        if eff_state not in device_security.UNVERIFIED_STATES and posture_stale and (posture_eos or 0) > 0:
            eff_state = device_security.STATE_STALE_OBSERVATION
        parts = []
        if eos:
            note = f"{eos} installed software title{'s' if eos != 1 else ''} past end of support"
            if eff_state in device_security.UNVERIFIED_STATES:
                label = device_security.STATE_LABELS.get(eff_state, eff_state).lower()
                when = f"last measured {measured_at:%d %b %Y}; " if measured_at else ""
                note += f" ({when}{label})"
            parts.append(note)
        if ended:
            parts.append("vendor support has ended")
        links = []
        if source_url:
            source, url = source_url.split(" ", 1)
            links.append(_link(f"Software in {source.title()}", url, source))
        out.append(
            _signal(
                "eos_software",
                "high",
                ("asset", asset_id),
                "; ".join(parts).capitalize() + ".",
                links,
                {
                    "eos_software_count": eos,
                    "evidence_state": eff_state,
                    "last_measured_at": measured_at.isoformat() if measured_at else None,
                },
            )
        )
    return out


def _coverage_gap(db: Session, ids: dict[str, list[int]], today: date) -> list[GovernanceSignal]:
    from datetime import datetime
    from app.connectors import registry
    from app.connectors.services import sightings
    from app.models import Asset, today_utc, utcnow
    from app.platform import extensions
    from app.platform.services import entitlements

    refs = _asset_ids(ids, "asset")
    if not refs or not entitlements.active_can_read(entitlements.INTELLIGENCE):
        return []
    ent = entitlements.active()
    synced_by_company = sightings.synced_connector_first_dates_by_company(db)
    by_company: dict[int, set[str]] = defaultdict(set)
    for cid, k in synced_by_company:
        if ent is None or entitlements.connector_allowed(ent, k, write=False):
            by_company[cid].add(k)
    exempt_fn = extensions.load().capability("coverage.exempt_asset_ids")
    is_historical = today < today_utc()
    ref_now = datetime(today.year, today.month, today.day, 23, 59, 59, 999999) if is_historical else utcnow()
    company_clauses = []
    company_sec_map: dict[int, list[str]] = {}
    for cid, on in sorted(by_company.items()):
        inv = [k for k in constants.CONNECTOR_KINDS if k in on and registry.capabilities(k).coverage_role == "inventory_source"]
        sec = [k for k in constants.CONNECTOR_KINDS if k in on and registry.capabilities(k).coverage_role == "security_control"]
        if not inv or not sec:
            continue
        days = sightings.periods(db, company_id=cid)
        seen = {k: sightings.seen_clause(k, sightings.cutoff(days[k])) for k in inv + sec}
        company_sec_map[cid] = sec
        company_clauses.append(and_(Asset.company_id == cid, or_(*(seen[k] for k in inv)), *(~seen[k] for k in sec)))
    if not company_clauses:
        return []
    rows = db.execute(select(Asset.id, Asset.company_id).where(
        _id_in(Asset.id, [i for _, i in refs]), Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
        or_(*company_clauses))).all()
    exempt_by_company: dict[int, dict[str, set[int]]] = {}
    if callable(exempt_fn) and rows:
        for cid in sorted({int(c) for _, c in rows}):
            exempt_by_company[cid] = exempt_fn(
                db, company_id=cid, tool_kinds=company_sec_map.get(cid, ()), now=ref_now, historical=is_historical
            )
    out: list[GovernanceSignal] = []
    for asset_id, company_id in sorted(rows):
        cid = int(company_id)
        sec_tools = company_sec_map[cid]
        co_exempt = exempt_by_company.get(cid, {})
        unexempted = [k for k in sec_tools if int(asset_id) not in co_exempt.get(k, ())]
        if not unexempted:
            continue  # Accounted for by active dated Coverage Policy exception(s) on all missing security tools
        tools = ", ".join(sightings.TOOL_LABELS.get(k, k) for k in unexempted)
        out.append(_signal("coverage_gap", "medium", ("asset", asset_id),
                           f"Not seen by any security tool ({tools}).",
                           [_link("Coverage policies", "/reports/coverage-policies")]))
    return out


def _owner_unconfirmed(db: Session, ids: dict[str, list[int]], today: date) -> list[GovernanceSignal]:
    from app.collaboration.services.confirmations import add_months, needs_confirmation_clause
    from app.models import Asset, BusinessApplication

    out = []
    if ids.get("asset"):
        rows = db.execute(select(Asset.id, Asset.next_review).where(
            _id_in(Asset.id, ids["asset"]), needs_confirmation_clause(),
            or_(Asset.next_review.is_(None), Asset.next_review <= today))).all()
        out += [_signal("owner_unconfirmed", "medium", ("asset", aid),
                        "The owner has never confirmed it." if due is None else f"Owner confirmation was due on {due:%d %b %Y}.")
                for aid, due in rows]
    if ids.get("business_app"):
        cutoff = add_months(today, -APP_CONFIRM_MONTHS)
        rows = db.execute(select(BusinessApplication.id, BusinessApplication.last_owner_confirmed_at).where(
            _id_in(BusinessApplication.id, ids["business_app"]),
            or_(BusinessApplication.owner_id.isnot(None), BusinessApplication.owner_team_id.isnot(None)),
            or_(BusinessApplication.last_owner_confirmed_at.is_(None),
                func.date(BusinessApplication.last_owner_confirmed_at) < cutoff))).all()
        out += [_signal("owner_unconfirmed", "medium", ("business_app", aid),
                        "The owner has never confirmed it." if last is None
                        else f"The owner last confirmed it on {last:%d %b %Y}.")
                for aid, last in rows]
    return out


def _unclassified(db: Session, ids: dict[str, list[int]], today: date) -> list[GovernanceSignal]:
    from app.models import Asset, BusinessApplication

    out = []
    if ids.get("asset"):
        rows = db.execute(select(Asset.id).where(
            _id_in(Asset.id, ids["asset"]), Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
            func.coalesce(func.btrim(Asset.classification), "") == "")).scalars().all()
        out += [_signal("unclassified", "low", ("asset", aid), "No information classification.") for aid in rows]
    if ids.get("business_app"):
        rows = db.execute(select(BusinessApplication.id).where(
            _id_in(BusinessApplication.id, ids["business_app"]),
            func.coalesce(func.btrim(BusinessApplication.data_classification), "") == "")).scalars().all()
        out += [_signal("unclassified", "low", ("business_app", aid), "No data classification.") for aid in rows]
    return out


def _expiring_contract(db: Session, ids: dict[str, list[int]], today: date) -> list[GovernanceSignal]:
    from app.models import Contract

    if not ids.get("contract"):
        return []
    rows = db.execute(select(Contract.id, Contract.end_date, Contract.annual_cost, Contract.currency,
                             Contract.external_url, Contract.source_system).where(
        _id_in(Contract.id, ids["contract"]), Contract.end_date.isnot(None),
        Contract.end_date >= today, Contract.end_date <= today + timedelta(days=CONTRACT_WINDOW_DAYS),
        Contract.status.not_in(CLOSED_CONTRACT_STATUSES))).all()
    out = []
    for cid, end, cost, currency, url, source in rows:
        days = (end - today).days
        links = [_link(f"Open in {source.title()}", url, source)] if url and url.startswith("https://") else []
        out.append(_signal("expiring_contract", "high" if days <= 30 else "medium", ("contract", cid),
                           f"Ends on {end:%d %b %Y} ({days} day{'s' if days != 1 else ''}).", links,
                           {"days_to_expiry": days, "annual_cost": float(cost) if cost is not None else None,
                            "currency": currency}))
    return out


def _expiring_cert(db: Session, ids: dict[str, list[int]], today: date) -> list[GovernanceSignal]:
    from app.models import Asset

    if not ids.get("certificate"):
        return []
    rows = db.execute(select(Asset.id, Asset.end_of_life).where(
        _id_in(Asset.id, ids["certificate"]), Asset.category == CERTIFICATE_CATEGORY, Asset.end_of_life.isnot(None),
        Asset.end_of_life <= today + timedelta(days=CERT_WINDOW_DAYS),
        Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES))).all()
    out = []
    for cid, end in rows:
        days = (end - today).days
        if days < 0:
            severity, reason = "critical", f"Expired on {end:%d %b %Y}."
        else:
            severity = "high" if days <= 14 else "medium"
            reason = f"Expires on {end:%d %b %Y} ({days} day{'s' if days != 1 else ''})."
        out.append(_signal("expiring_cert", severity, ("certificate", cid), reason, metrics={"days_to_expiry": days}))
    return out


def _inactive_leaver(db: Session, ids: dict[str, list[int]], today: date) -> list[GovernanceSignal]:
    from app.models import User
    from app.register.services.entra_states import leaver_clause

    if not ids.get("person"):
        return []
    rows = db.execute(select(User.id, User.is_active, User.entra_account_state).where(
        _id_in(User.id, ids["person"]), leaver_clause())).all()
    reasons = {"disabled": "Their Entra account is switched off.", "not_found": "Their Entra account no longer exists."}
    return [_signal("inactive_leaver", "high", ("person", uid),
                    reasons.get(state or "", "Deactivated in the register.") if active else "Deactivated in the register.",
                    [_link("Joiners and leavers", "/reports/leavers")])
            for uid, active, state in rows]


REGISTRY: dict[str, SignalDef] = {
    entry.key: entry
    for entry in (
        SignalDef("dpa_missing", "No data processing agreement", ("supplier", "business_app"),
                  ("ISO27001:A.5.19", "ISO27001:A.5.20", "ISO27001:A.5.34", "GDPR:Art.28"), _dpa_missing),
        SignalDef("critical_vulns", "Critical vulnerabilities", ("asset", "certificate"),
                  ("ISO27001:A.8.8",), _critical_vulns),
        SignalDef("eos_software", "Software past end of support", ("asset",),
                  ("ISO27001:A.8.8", "ISO27001:A.8.19"), _eos_software),
        SignalDef("coverage_gap", "Not covered by a security tool", ("asset",),
                  ("ISO27001:A.8.1", "ISO27001:A.8.7"), _coverage_gap),
        SignalDef("owner_unconfirmed", "Owner not confirmed", ("asset", "business_app"),
                  ("ISO27001:A.5.9",), _owner_unconfirmed),
        SignalDef("unclassified", "Not classified", ("asset", "business_app"),
                  ("ISO27001:A.5.12",), _unclassified),
        SignalDef("expiring_contract", "Contract ending soon", ("contract",),
                  ("ISO27001:A.5.20", "ISO27001:A.5.22"), _expiring_contract),
        SignalDef("expiring_cert", "Certificate expiring", ("certificate",),
                  ("ISO27001:A.8.24",), _expiring_cert),
        SignalDef("inactive_leaver", "Leaver", ("person",),
                  ("ISO27001:A.5.11", "ISO27001:A.6.5"), _inactive_leaver),
    )
}
SIGNAL_KEYS = tuple(REGISTRY)
CORE_SIGNAL_KEYS = SIGNAL_KEYS


def register_signal(entry: SignalDef) -> SignalDef:
    """Register an additional governance signal contributed by an extension package (never overrides Core signals)."""
    if entry.key in CORE_SIGNAL_KEYS:
        return REGISTRY[entry.key]
    REGISTRY[entry.key] = entry
    return entry


def sync_extension_signals() -> None:
    """Synchronize ``REGISTRY`` with governance signals declared by currently loaded extensions."""
    from app.platform import extensions

    for key in [k for k in REGISTRY if k not in CORE_SIGNAL_KEYS]:
        REGISTRY.pop(key, None)
    for spec in extensions.load().signal_providers():
        if callable(spec.provider):
            for entry in spec.provider():
                if spec.entitlement and not entry.entitlement:
                    entry = replace(entry, entitlement=spec.entitlement)
                register_signal(entry)


class GovernanceSignalRegistry:
    """Runs the evaluators over a batch of entities. ``keys`` limits it to some signals."""

    def __init__(self, keys: Iterable[str] | None = None):
        chosen = tuple(REGISTRY) if keys is None else tuple(keys)
        unknown = [k for k in chosen if k not in REGISTRY]
        if unknown:
            raise KeyError(f"unknown signal keys: {unknown}")
        self.defs = [REGISTRY[k] for k in chosen]

    def evaluate(self, db: Session, refs: Iterable[Ref], today: date | None = None) -> list[GovernanceSignal]:
        """Every signal for ``refs`` ((entity_type, id) pairs), in REGISTRY order then entity order. At most one
        statement per evaluator that applies (coverage_gap reads its tools first), whatever the number of entities."""
        from app.models import today_utc
        from app.platform.services import entitlements

        today = today or today_utc()
        ids: dict[str, set[int]] = defaultdict(set)
        for entity_type, entity_id in refs:
            ids[entity_type].add(int(entity_id))
        sorted_ids = {t: sorted(v) for t, v in ids.items()}
        out: list[GovernanceSignal] = []
        for entry in self.defs:
            if entry.entitlement and not entitlements.active_can_read(entry.entitlement):
                continue
            wanted = {t: sorted_ids[t] for t in entry.entity_types if sorted_ids.get(t)}
            if wanted:
                found = entry.evaluate(db, wanted, today)
                out += sorted(found, key=lambda s: (s.entity_type, s.entity_id))
        return out

    def by_entity(self, db: Session, refs: Iterable[Ref], today: date | None = None) -> dict[Ref, list[GovernanceSignal]]:
        grouped: dict[Ref, list[GovernanceSignal]] = defaultdict(list)
        for sig in self.evaluate(db, refs, today):
            grouped[sig.ref].append(sig)
        return dict(grouped)


def risk_score(signals: Iterable[GovernanceSignal]) -> str:
    """The node's bucket: ``critical`` with a critical signal, ``elevated`` with a high one, ``low`` with only medium
    or low ones, ``none`` without signals."""
    top = max((SEVERITY_RANK[s.severity] for s in signals), default=0)
    return {4: "critical", 3: "elevated", 2: "low", 1: "low"}.get(top, "none")


RISK_SCORES = ("none", "low", "elevated", "critical")
RISK_RANK = {name: i for i, name in enumerate(RISK_SCORES)}
