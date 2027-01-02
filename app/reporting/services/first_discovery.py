"""First-Discovery Report & Onboarding-vs-Now Pilot Diff (Wave 21, Item 28 / #587).

Answers the executive Day-1 and 4-week pilot questions cleanly using three-valued evidence (#115):
1. Unique devices
2. Protection gaps (via Assizio Intelligence Coverage Policies capability when licensed)
3. Suspected duplicates (from Core Reconciliation Queue)
4. Missing owners
5. Applications & non-human identities owned by leavers (Core + Assizio Intelligence capability)
6. Credentials & certificates expiring soon (Core + Assizio Intelligence capability)

Every metric explicitly distinguishes a **measured count**, a **confirmed zero** (``measured_zero``),
and **Cannot determine — collection incomplete** (``incomplete``). Deltas against the onboarding
baseline are only computed when BOTH baseline and current values are measured, preventing false
improvement signals when a connector has not finished syncing.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import constants
from app.connectors.services import sightings
from app.models import (
    Asset,
    BusinessApplication,
    BusinessApplicationAsset,
    Company,
    CsvImportJob,
    FirstDiscoverySnapshot,
    Integration,
    IntegrationRun,
    ReconciliationQueueItem,
    User,
    today_utc,
    utcnow,
)
from app.platform import extensions
from app.platform.services import access, audit, companies, entitlements, signals
from app.register.services.entra_states import LEAVER_STATES
from app.register.services.search_scope import LEVEL_REGISTER, SearchScope, scope_for

STATE_MEASURED = "measured"
STATE_MEASURED_ZERO = "measured_zero"
STATE_INCOMPLETE = "incomplete"

SNAPSHOT_KINDS: tuple[str, ...] = ("onboarding", "milestone", "go_live")

_STATE_LABELS: dict[str, str] = {
    STATE_MEASURED: "Measured",
    STATE_MEASURED_ZERO: "Confirmed zero",
    STATE_INCOMPLETE: "Cannot determine: collection incomplete",
}


@dataclass(frozen=True)
class MetricCard:
    key: str
    title: str
    value: int | None
    state: str  # measured | measured_zero | incomplete
    state_label: str
    reason: str
    drill_href: str
    drill_label: str
    tone: str  # ok | warn | bad | info | muted
    baseline_value: int | None = None
    baseline_state: str | None = None
    delta: int | None = None
    delta_good_direction: str = "down"  # down | neutral

    @property
    def delta_label(self) -> str:
        if self.delta is None:
            return ""
        if self.delta == 0:
            return "No change"
        return f"+{self.delta:,}" if self.delta > 0 else f"{self.delta:,}"

    @property
    def delta_tone(self) -> str:
        if self.delta is None or self.delta == 0 or self.delta_good_direction == "neutral":
            return "muted"
        if self.delta_good_direction == "down":
            return "ok" if self.delta < 0 else "warn"
        return "muted"


@dataclass(frozen=True)
class FirstDiscoveryReport:
    company_id: int
    company_name: str
    generated_at: datetime
    metrics: tuple[MetricCard, ...]
    baseline: FirstDiscoverySnapshot | None
    snapshots: tuple[FirstDiscoverySnapshot, ...]
    scoped_by_tags: bool
    connectors_enabled: int
    connectors_synced: int
    setup_mode_active: bool

    @property
    def measured_count(self) -> int:
        return sum(1 for m in self.metrics if m.state != STATE_INCOMPLETE)

    @property
    def incomplete_count(self) -> int:
        return sum(1 for m in self.metrics if m.state == STATE_INCOMPLETE)


def _connector_sync_summary(db: Session, company_id: int) -> tuple[int, int, set[str], bool]:
    """Return ``(enabled_count, synced_count, synced_kinds, has_completed_csv_import)``."""
    integrations = list(
        db.scalars(
            select(Integration).where(Integration.company_id == company_id, Integration.enabled.is_(True))
        ).all()
    )
    enabled_ids = [i.id for i in integrations]
    run_synced_ids: set[int] = set()
    if enabled_ids:
        run_synced_ids = {
            int(iid)
            for (iid,) in db.execute(
                select(IntegrationRun.integration_id)
                .where(
                    IntegrationRun.integration_id.in_(enabled_ids),
                    IntegrationRun.status.in_(sightings.COMPLETED_RUN_STATUSES),
                )
                .distinct()
            ).all()
        }
    synced = [i for i in integrations if i.first_synced_at is not None or i.id in run_synced_ids]
    synced_kinds = {i.kind for i in synced}
    has_csv = (
        db.scalar(
            select(CsvImportJob.id)
            .where(CsvImportJob.company_id == company_id, CsvImportJob.status == "completed")
            .limit(1)
        )
        is not None
    )
    return len(integrations), len(synced), synced_kinds, has_csv


def _leaver_user_clause():
    return or_(
        User.is_active.is_(False),
        User.entra_account_state.in_(tuple(LEAVER_STATES)),
    )


def _build_raw_metrics(
    db: Session,
    user: User | None,
    company_id: int,
    *,
    scope: SearchScope,
    today: date,
    now: datetime,
    connectors_enabled: int,
    connectors_synced: int,
    synced_kinds: set[str],
    has_csv: bool,
) -> list[dict[str, Any]]:
    active_clauses = [
        Asset.company_id == company_id,
        Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
        Asset.merged_into_asset_id.is_(None),
        scope.asset_clause(),
    ]
    with access.unlimited(db):
        active_total = int(db.scalar(select(func.count(Asset.id)).where(*active_clauses)) or 0)
        hardware_total = int(
            db.scalar(select(func.count(Asset.id)).where(*active_clauses, Asset.category == "hardware")) or 0
        )
        missing_owner_total = int(
            db.scalar(
                select(func.count(Asset.id)).where(
                    *active_clauses,
                    Asset.owner_id.is_(None),
                    func.coalesce(func.btrim(Asset.owner_group), "") == "",
                )
            )
            or 0
        )
        cert_total = int(
            db.scalar(select(func.count(Asset.id)).where(*active_clauses, Asset.category == "certificate")) or 0
        )
        cert_expiring = int(
            db.scalar(
                select(func.count(Asset.id)).where(
                    *active_clauses,
                    Asset.category == "certificate",
                    Asset.end_of_life.isnot(None),
                    Asset.end_of_life <= today + timedelta(days=signals.CERT_WINDOW_DAYS),
                )
            )
            or 0
        )

        # Suspected duplicates (open Reconciliation Queue items, respecting tag limit when active)
        open_recon_rows = list(
            db.scalars(
                select(ReconciliationQueueItem).where(
                    ReconciliationQueueItem.company_id == company_id,
                    ReconciliationQueueItem.status == "open",
                )
            ).all()
        )
        if scope.tag_limit is not None and open_recon_rows:
            visible_asset_ids = set(db.scalars(select(Asset.id).where(*active_clauses)).all())
            suspected_dupes = sum(
                1
                for item in open_recon_rows
                if any(int(cid) in visible_asset_ids for cid in (item.candidate_asset_ids or ()) if isinstance(cid, int))
            )
        else:
            suspected_dupes = len(open_recon_rows)

        # Core BusinessApplications owned by leavers
        if scope.tag_limit is None:
            leaver_apps = int(
                db.scalar(
                    select(func.count(BusinessApplication.id))
                    .join(User, User.id == BusinessApplication.owner_id)
                    .where(
                        BusinessApplication.company_id == company_id,
                        User.company_id == company_id,
                        _leaver_user_clause(),
                    )
                )
                or 0
            )
        else:
            visible_asset_subq = select(Asset.id).where(*active_clauses)
            leaver_apps = int(
                db.scalar(
                    select(func.count(func.distinct(BusinessApplication.id)))
                    .join(User, User.id == BusinessApplication.owner_id)
                    .join(BusinessApplicationAsset, BusinessApplicationAsset.application_id == BusinessApplication.id)
                    .where(
                        BusinessApplication.company_id == company_id,
                        User.company_id == company_id,
                        _leaver_user_clause(),
                        BusinessApplicationAsset.asset_id.in_(visible_asset_subq),
                    )
                )
                or 0
            )

        has_directory_user = (
            db.scalar(
                select(User.id)
                .where(User.company_id == company_id, User.entra_account_state.isnot(None))
                .limit(1)
            )
            is not None
        )

    # 1. Unique devices
    m_devices: dict[str, Any]
    if active_total == 0 and connectors_synced == 0:
        m_devices = {
            "key": "unique_devices",
            "title": "Unique devices",
            "value": None,
            "state": STATE_INCOMPLETE,
            "reason": "No connectors have completed a sync and no hardware assets are loaded yet.",
            "drill_href": "/integrations",
            "drill_label": "Connect sources",
            "tone": "warn",
            "delta_good_direction": "neutral",
        }
    elif hardware_total == 0 and connectors_enabled > 0 and connectors_synced < connectors_enabled:
        m_devices = {
            "key": "unique_devices",
            "title": "Unique devices",
            "value": None,
            "state": STATE_INCOMPLETE,
            "reason": "One or more enabled connectors have not completed their first sync yet.",
            "drill_href": "/integrations",
            "drill_label": "Check connectors",
            "tone": "warn",
            "delta_good_direction": "neutral",
        }
    else:
        m_devices = {
            "key": "unique_devices",
            "title": "Unique devices",
            "value": hardware_total,
            "state": STATE_MEASURED_ZERO if hardware_total == 0 else STATE_MEASURED,
            "reason": (
                "Confirmed 0 active hardware assets in scope."
                if hardware_total == 0
                else f"{hardware_total:,} active non-merged hardware devices in register."
            ),
            "drill_href": "/assets?category=hardware",
            "drill_label": "View devices",
            "tone": "info" if hardware_total > 0 else "muted",
            "delta_good_direction": "neutral",
        }

    # 2. Protection gaps (EE Intelligence Coverage Policies capability — omitted on pure Core installs per DDR-052)
    has_intelligence = entitlements.active_can_read(entitlements.INTELLIGENCE)
    prot_fn = extensions.load().capability("intelligence.first_discovery_protection_gaps")
    m_protection: dict[str, Any] | None = None
    if callable(prot_fn) and has_intelligence:
        prot = prot_fn(db, user, company_id, today=today, now=now)
        p_state = prot["state"]
        p_val = prot["value"]
        m_protection = {
            "key": "protection_gaps",
            "title": "Protection gaps",
            "value": p_val,
            "state": p_state,
            "reason": prot["reason"],
            "drill_href": prot.get("drill_href") or "/reports/coverage-policies",
            "drill_label": "Review coverage policies",
            "tone": "warn" if p_state == STATE_INCOMPLETE else ("bad" if (p_val or 0) > 0 else "ok"),
            "delta_good_direction": "down",
        }

    # 3. Suspected duplicates
    m_dupes: dict[str, Any]
    distinct_sources = len(synced_kinds) + (1 if has_csv else 0)
    if suspected_dupes == 0 and distinct_sources < 2:
        m_dupes = {
            "key": "suspected_duplicates",
            "title": "Suspected duplicates",
            "value": None,
            "state": STATE_INCOMPLETE,
            "reason": "Fewer than two discovery sources have completed a sync, so cross-source duplicate detection is incomplete.",
            "drill_href": "/integrations",
            "drill_label": "Connect sources",
            "tone": "warn",
            "delta_good_direction": "down",
        }
    else:
        m_dupes = {
            "key": "suspected_duplicates",
            "title": "Suspected duplicates",
            "value": suspected_dupes,
            "state": STATE_MEASURED_ZERO if suspected_dupes == 0 else STATE_MEASURED,
            "reason": (
                "Confirmed 0 open duplicate candidates across synced sources."
                if suspected_dupes == 0
                else f"{suspected_dupes:,} open duplicate {'candidate' if suspected_dupes == 1 else 'candidates'} waiting in Reconciliation."
            ),
            "drill_href": "/reconciliation",
            "drill_label": "Open reconciliation",
            "tone": "warn" if suspected_dupes > 0 else "ok",
            "delta_good_direction": "down",
        }

    # 4. Missing owners
    m_owners: dict[str, Any]
    if active_total == 0:
        m_owners = {
            "key": "missing_owners",
            "title": "Missing owners",
            "value": None,
            "state": STATE_INCOMPLETE,
            "reason": "No active assets are loaded yet to assess ownership coverage.",
            "drill_href": "/assets",
            "drill_label": "Open assets",
            "tone": "warn",
            "delta_good_direction": "down",
        }
    else:
        m_owners = {
            "key": "missing_owners",
            "title": "Missing owners",
            "value": missing_owner_total,
            "state": STATE_MEASURED_ZERO if missing_owner_total == 0 else STATE_MEASURED,
            "reason": (
                "Confirmed 0 active assets without an assigned person or owning team."
                if missing_owner_total == 0
                else f"{missing_owner_total:,} of {active_total:,} active assets have neither an owner nor a team."
            ),
            "drill_href": "/assets?filter=no_owner",
            "drill_label": "Assign owners",
            "tone": "warn" if missing_owner_total > 0 else "ok",
            "delta_good_direction": "down",
        }

    # 5. Applications & NHIs owned by leavers (Core BusinessApplications + optional Assizio Intelligence NHIs)
    leaver_nhis = 0
    identity_synced = False
    nhi_leaver_fn = extensions.load().capability("identity.first_discovery_leaver_nhis")
    if callable(nhi_leaver_fn) and has_intelligence:
        res_nhi = nhi_leaver_fn(db, user, company_id)
        leaver_nhis = int(res_nhi.get("count") or 0)
        identity_synced = bool(res_nhi.get("directory_synced"))

    total_leaver_owned = leaver_apps + leaver_nhis
    directory_known = has_directory_user or identity_synced or ("entra" in synced_kinds)
    leaver_title = "Apps & NHIs owned by leavers" if has_intelligence else "Apps owned by leavers"
    m_leavers: dict[str, Any]
    if total_leaver_owned == 0 and not directory_known:
        m_leavers = {
            "key": "leaver_owned_apps_nhis",
            "title": leaver_title,
            "value": None,
            "state": STATE_INCOMPLETE,
            "reason": "Directory / Entra sync has not populated leaver account states yet.",
            "drill_href": "/integrations",
            "drill_label": "Configure directory sync",
            "tone": "warn",
            "delta_good_direction": "down",
        }
    else:
        m_leavers = {
            "key": "leaver_owned_apps_nhis",
            "title": leaver_title,
            "value": total_leaver_owned,
            "state": STATE_MEASURED_ZERO if total_leaver_owned == 0 else STATE_MEASURED,
            "reason": (
                (
                    "Confirmed 0 applications or non-human identities owned by inactive leavers."
                    if has_intelligence
                    else "Confirmed 0 business applications owned by inactive leavers."
                )
                if total_leaver_owned == 0
                else (
                    f"{leaver_apps:,} business {'application' if leaver_apps == 1 else 'applications'}"
                    + (f" and {leaver_nhis:,} non-human {'identity' if leaver_nhis == 1 else 'identities'}" if has_intelligence else "")
                    + " still owned by a leaver."
                )
            ),
            "drill_href": "/reports/leavers" if has_intelligence else "/business-apps",
            "drill_label": "Review leavers" if has_intelligence else "Review applications",
            "tone": "bad" if total_leaver_owned > 0 else "ok",
            "delta_good_direction": "down",
        }

    # 6. Credentials & certificates expiring soon (within 30 days or expired)
    nhi_expiring = 0
    cred_source_known = cert_total > 0
    nhi_cred_fn = extensions.load().capability("identity.first_discovery_expiring_credentials")
    if callable(nhi_cred_fn) and has_intelligence:
        res_cred = nhi_cred_fn(db, user, company_id, today=today)
        nhi_expiring = int(res_cred.get("count") or 0)
        if res_cred.get("directory_synced"):
            cred_source_known = True

    total_expiring = cert_expiring + nhi_expiring
    cred_title = "Credentials expiring soon" if has_intelligence else "Certificates expiring soon"
    m_creds: dict[str, Any]
    if total_expiring == 0 and not cred_source_known:
        m_creds = {
            "key": "expiring_credentials",
            "title": cred_title,
            "value": None,
            "state": STATE_INCOMPLETE,
            "reason": (
                "No certificate assets or synced non-human identity credentials are present yet."
                if has_intelligence
                else "No certificate assets are recorded yet."
            ),
            "drill_href": "/directory" if has_intelligence else "/assets?category=certificate",
            "drill_label": "Review directory" if has_intelligence else "View certificates",
            "tone": "warn",
            "delta_good_direction": "down",
        }
    else:
        m_creds = {
            "key": "expiring_credentials",
            "title": cred_title,
            "value": total_expiring,
            "state": STATE_MEASURED_ZERO if total_expiring == 0 else STATE_MEASURED,
            "reason": (
                (
                    f"Confirmed 0 credentials or certificates expiring within {signals.CERT_WINDOW_DAYS} days."
                    if has_intelligence
                    else f"Confirmed 0 certificates expiring within {signals.CERT_WINDOW_DAYS} days."
                )
                if total_expiring == 0
                else f"{total_expiring:,} expiring or expired within {signals.CERT_WINDOW_DAYS} days "
                f"({cert_expiring:,} {'certificate' if cert_expiring == 1 else 'certificates'}"
                + (f", {nhi_expiring:,} NHI {'credential' if nhi_expiring == 1 else 'credentials'}" if has_intelligence else "")
                + ")."
            ),
            "drill_href": "/directory" if (has_intelligence and nhi_expiring > 0) else "/assets?category=certificate",
            "drill_label": "Inspect credentials" if (has_intelligence and nhi_expiring > 0) else "View certificates",
            "tone": "bad" if total_expiring > 0 else "ok",
            "delta_good_direction": "down",
        }

    metrics = [m_devices]
    if m_protection is not None:
        metrics.append(m_protection)
    metrics.extend([m_dupes, m_owners, m_leavers, m_creds])
    return metrics


def build_report(
    db: Session,
    user: User,
    *,
    company_id: int | None = None,
    baseline_id: int | None = None,
    today: date | None = None,
    now: datetime | None = None,
) -> FirstDiscoveryReport:
    """Build the First-Discovery Report for ``user`` with onboarding-vs-now pilot deltas."""
    today = today or today_utc()
    now = now or utcnow()
    own = companies.own_company(db, user)
    raw_cid = company_id if company_id is not None else own
    if raw_cid is None:
        raise PermissionError("Register access required.")
    cid = int(raw_cid)
    if cid != own and not companies.may_switch(user):
        raise PermissionError("You do not have access to that company's First-Discovery Report.")
    company = db.get(Company, cid)
    if company is None:
        raise ValueError("Company not found.")

    scope = scope_for(user)
    if scope.level != LEVEL_REGISTER:
        raise PermissionError("Register access required.")
    if cid != own:
        scope = replace(scope, company_id=cid)

    c_enabled, c_synced, synced_kinds, has_csv = _connector_sync_summary(db, cid)
    raw_metrics = _build_raw_metrics(
        db,
        user,
        cid,
        scope=scope,
        today=today,
        now=now,
        connectors_enabled=c_enabled,
        connectors_synced=c_synced,
        synced_kinds=synced_kinds,
        has_csv=has_csv,
    )

    recent_snaps = list(
        db.scalars(
            select(FirstDiscoverySnapshot)
            .where(FirstDiscoverySnapshot.company_id == cid)
            .order_by(FirstDiscoverySnapshot.captured_at.desc(), FirstDiscoverySnapshot.id.desc())
            .limit(30)
        ).all()
    )
    earliest_onboarding = db.scalar(
        select(FirstDiscoverySnapshot)
        .where(FirstDiscoverySnapshot.company_id == cid, FirstDiscoverySnapshot.kind == "onboarding")
        .order_by(FirstDiscoverySnapshot.captured_at.asc(), FirstDiscoverySnapshot.id.asc())
        .limit(1)
    )
    snap_by_id: dict[int, FirstDiscoverySnapshot] = {s.id: s for s in recent_snaps}
    if earliest_onboarding is not None:
        snap_by_id[earliest_onboarding.id] = earliest_onboarding
    if baseline_id is not None and baseline_id not in snap_by_id:
        chosen = db.scalar(
            select(FirstDiscoverySnapshot).where(
                FirstDiscoverySnapshot.id == int(baseline_id),
                FirstDiscoverySnapshot.company_id == cid,
            )
        )
        if chosen is not None:
            snap_by_id[chosen.id] = chosen
    snapshots = tuple(sorted(snap_by_id.values(), key=lambda s: (s.captured_at, s.id)))
    baseline: FirstDiscoverySnapshot | None = None
    if baseline_id is not None:
        baseline = snap_by_id.get(int(baseline_id))
    if baseline is None and snapshots:
        baseline = earliest_onboarding or snapshots[0]

    # Baseline snapshots are company-wide; only show onboarding deltas when the viewer is not tag-limited.
    base_metrics = (baseline.metrics_json or {}) if (baseline is not None and scope.tag_limit is None) else {}

    cards: list[MetricCard] = []
    for m in raw_metrics:
        b_entry = base_metrics.get(m["key"]) if isinstance(base_metrics, dict) else None
        b_val = b_entry.get("value") if isinstance(b_entry, dict) else None
        b_state = b_entry.get("state") if isinstance(b_entry, dict) else None
        delta: int | None = None
        if (
            m["state"] != STATE_INCOMPLETE
            and m["value"] is not None
            and b_state is not None
            and b_state != STATE_INCOMPLETE
            and isinstance(b_val, int)
        ):
            delta = int(m["value"]) - int(b_val)

        cards.append(
            MetricCard(
                key=m["key"],
                title=m["title"],
                value=m["value"],
                state=m["state"],
                state_label=_STATE_LABELS[m["state"]],
                reason=m["reason"],
                drill_href=m["drill_href"],
                drill_label=m["drill_label"],
                tone=m["tone"],
                baseline_value=b_val if isinstance(b_val, int) else None,
                baseline_state=b_state if isinstance(b_state, str) else None,
                delta=delta,
                delta_good_direction=m["delta_good_direction"],
            )
        )

    return FirstDiscoveryReport(
        company_id=cid,
        company_name=company.name,
        generated_at=now,
        metrics=tuple(cards),
        baseline=baseline,
        snapshots=snapshots,
        scoped_by_tags=scope.tag_limit is not None,
        connectors_enabled=c_enabled,
        connectors_synced=c_synced,
        setup_mode_active=bool(company.implementation_mode_enabled),
    )


def capture_snapshot(
    db: Session,
    company_id: int,
    actor: User | None,
    *,
    actor_email: str = "",
    kind: str = "onboarding",
    label: str = "",
    today: date | None = None,
    now: datetime | None = None,
) -> FirstDiscoverySnapshot:
    """Persist a company-wide three-valued First-Discovery snapshot for pilot onboarding-vs-now comparisons."""
    today = today or today_utc()
    now = now or utcnow()
    if kind not in SNAPSHOT_KINDS:
        raise ValueError("Snapshot kind must be onboarding, milestone, or go_live.")
    company = db.get(Company, company_id)
    if company is None:
        raise ValueError("Company not found.")

    clean_label = (label or "").strip()[:120]
    if not clean_label:
        clean_label = {
            "onboarding": "Onboarding baseline",
            "milestone": f"Pilot check-in ({today.isoformat()})",
            "go_live": "Go-live baseline",
        }[kind]

    email = (actor.email if actor is not None else actor_email or "system")[:254]
    uid = actor.id if (actor is not None and actor.id is not None and actor.id > 0) else None

    # Always capture company-wide metrics using unrestricted company scope (pass user=None so EE hooks run system-level).
    unrestricted = SearchScope(LEVEL_REGISTER, role="admin", company_id=company_id)
    c_enabled, c_synced, synced_kinds, has_csv = _connector_sync_summary(db, company_id)
    raw_metrics = _build_raw_metrics(
        db,
        None,
        company_id,
        scope=unrestricted,
        today=today,
        now=now,
        connectors_enabled=c_enabled,
        connectors_synced=c_synced,
        synced_kinds=synced_kinds,
        has_csv=has_csv,
    )
    payload = {
        m["key"]: {
            "value": m["value"],
            "state": m["state"],
            "reason": m["reason"],
        }
        for m in raw_metrics
    }
    snap = FirstDiscoverySnapshot(
        company_id=company_id,
        label=clean_label,
        kind=kind,
        captured_at=now,
        captured_by_id=uid,
        captured_by_email=email,
        metrics_json=payload,
    )
    db.add(snap)
    db.flush()
    audit.record(
        db,
        email,
        "create",
        "first_discovery_snapshot",
        snap.id,
        f"Captured {kind} First-Discovery snapshot '{clean_label}' for {company.name}"[:500],
        changes={"kind": [None, kind], "label": [None, clean_label]},
    )
    return snap


def ensure_lifecycle_snapshot(
    db: Session,
    company_id: int,
    actor_email: str,
    *,
    kind: str,
    now: datetime | None = None,
) -> FirstDiscoverySnapshot | None:
    """Auto-capture an 'onboarding' snapshot (once) on Setup Mode enter, or a 'go_live' snapshot on exit."""
    now = now or utcnow()
    if kind == "onboarding":
        exists = db.scalar(
            select(FirstDiscoverySnapshot.id)
            .where(FirstDiscoverySnapshot.company_id == company_id, FirstDiscoverySnapshot.kind == "onboarding")
            .limit(1)
        )
        if exists is not None:
            return None
    return capture_snapshot(db, company_id, None, actor_email=actor_email, kind=kind, now=now)
