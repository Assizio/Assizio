"""Per-company Setup / Implementation Mode for calm staged enterprise onboarding (#697).

While Setup Mode is active for a company:
- Weekly suggestion pings (``suggestions.weekly``) and outbound scheduled notification/alert
  digests (``notification_mail.send_digests``, ``email_alerts.run``, ``coverage_policy_notifications.run``)
  are paused for that company so Day-1 imports never flood staff with historical noise.
- Home replaces noisy Day-1 amber attention alerts with a calm quiet-onboarding state while
  keeping Active assets, Connectors, and live register data intact.
- Admins see a persistent calm top rail across the register linking directly to the Go-Live
  Readiness Checklist (``/admin/setup``), so Setup Mode is never left on accidentally.
- Admins can baseline pre-existing Day-1 findings (dismissing open deterministic inbox
  suggestions with a clear baseline reason, recording legacy suggestion dismissals, and
  applying initial confirmation grace to unscheduled owned assets) before exiting to live
  operations. Entering, exiting, and baselining are all audited.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import constants
from app.collaboration.services import suggestion_actions
from app.connectors.services import sightings
from app.models import (
    Asset,
    Company,
    FindingTriageDecision,
    FirstDiscoverySnapshot,
    Integration,
    Notification,
    ReconciliationQueueItem,
    SetupStageState,
    SignInAccount,
    Suggestion,
    Team,
    TeamMember,
    User,
    today_utc,
    utcnow,
)
from app.platform import extensions
from app.platform.services import audit, entitlements

BASELINE_REASON = "Baselined during implementation setup"

STAGE_KEYS: tuple[str, ...] = (
    "connect",
    "discover",
    "compare",
    "reconcile",
    "assign",
    "govern",
    "go_live",
)
STAGE_STATUSES: tuple[str, ...] = ("pending", "in_progress", "completed", "skipped")
TRIAGE_DISPOSITIONS: tuple[str, ...] = (
    "investigate_now",
    "assign_team",
    "defer_until",
    "accept_risk",
)
HIGH_SEVERITIES: frozenset[str] = frozenset({"critical", "high"})
MAX_DEFER_DAYS = 365
MIN_ACCEPT_JUSTIFICATION = 10


class SetupModeError(ValueError):
    """Plain-English validation error for guided Setup Mode transitions and finding triage."""


@dataclass(frozen=True)
class StageProgress:
    number: int
    key: str
    title: str
    summary: str
    status: str  # pending | in_progress | completed | skipped
    persisted_status: str
    auto_ready: bool
    metric_label: str
    detail: str
    action_label: str = ""
    action_href: str = ""
    updated_at: datetime | None = None
    updated_by: str = ""
    note: str = ""

    @property
    def done(self) -> bool:
        return self.status in ("completed", "skipped")


@dataclass(frozen=True)
class FindingGroup:
    rule_key: str
    title: str
    total_count: int
    critical_count: int
    high_count: int
    medium_count: int
    low_count: int
    info_count: int
    top_severity: str
    keep_visible: bool
    drill_href: str
    last_decision: FindingTriageDecision | None = None


@dataclass(frozen=True)
class PreviewRecipient:
    display_name: str
    email: str


@dataclass(frozen=True)
class PreviewChannel:
    key: str
    title: str
    would_fire: bool
    item_count: int
    recipient_count: int
    recipients: tuple[PreviewRecipient, ...]
    detail: str
    manage_href: str = ""


@dataclass(frozen=True)
class GoLivePreview:
    channels: tuple[PreviewChannel, ...]
    total_items: int
    unique_recipient_count: int
    unique_recipients: tuple[PreviewRecipient, ...]


@dataclass(frozen=True)
class GuidedSetup:
    readiness: Readiness
    stages: tuple[StageProgress, ...]
    completed_count: int
    skipped_count: int
    total_stages: int
    finding_groups: tuple[FindingGroup, ...]
    high_priority_findings: int
    recent_decisions: tuple[FindingTriageDecision, ...]
    preview: GoLivePreview
    has_onboarding_snapshot: bool

    @property
    def progress_pct(self) -> int:
        if not self.total_stages:
            return 0
        return round(((self.completed_count + self.skipped_count) / self.total_stages) * 100)


@dataclass(frozen=True)
class State:
    company_id: int
    company_name: str
    enabled: bool
    started_at: datetime | None
    exited_at: datetime | None
    baselined_at: datetime | None


@dataclass(frozen=True)
class ChecklistItem:
    key: str
    title: str
    detail: str
    ready: bool
    action_label: str = ""
    action_href: str = ""


@dataclass(frozen=True)
class Readiness:
    state: State
    items: tuple[ChecklistItem, ...]
    ready_count: int
    total_count: int
    connectors_enabled: int
    connectors_synced: int
    connectors_waiting: tuple[str, ...]
    active_assets: int
    owned_assets: int
    unscheduled_owned_assets: int
    initial_grace_days: int
    open_inbox_suggestions: int
    open_legacy_suggestions: int

    @property
    def open_findings_total(self) -> int:
        return self.open_inbox_suggestions + self.open_legacy_suggestions

    @property
    def actionable_unscheduled_assets(self) -> int:
        return self.unscheduled_owned_assets if self.initial_grace_days > 0 else 0


def get_state(db: Session, company_id: int) -> State | None:
    """Return the Setup Mode state for ``company_id``, or None if the company does not exist."""
    company = db.get(Company, company_id)
    if company is None:
        return None
    return State(
        company_id=company.id,
        company_name=company.name,
        enabled=bool(company.implementation_mode_enabled),
        started_at=company.implementation_started_at,
        exited_at=company.implementation_exited_at,
        baselined_at=company.implementation_baselined_at,
    )


def is_active(db: Session, company_id: int | None) -> bool:
    """True when Setup Mode is currently enabled for ``company_id``."""
    if company_id is None:
        return False
    flag = db.scalar(
        select(Company.implementation_mode_enabled).where(Company.id == int(company_id))
    )
    return bool(flag)


def active_company_ids(db: Session) -> frozenset[int]:
    """Every company id that currently has Setup Mode enabled."""
    rows = db.execute(
        select(Company.id).where(Company.implementation_mode_enabled.is_(True))
    ).scalars().all()
    return frozenset(int(cid) for cid in rows)


def all_companies_active(db: Session) -> bool:
    """True when at least one company exists and every company has Setup Mode enabled."""
    total = db.scalar(select(func.count(Company.id))) or 0
    if total == 0:
        return False
    paused = db.scalar(
        select(func.count(Company.id)).where(Company.implementation_mode_enabled.is_(True))
    ) or 0
    return paused == total


def enter(db: Session, company_id: int, actor: str, now: datetime | None = None) -> State:
    """Enable Setup Mode for ``company_id`` and audit the transition. Flushes."""
    now = now or utcnow()
    company = db.get(Company, company_id)
    if company is None:
        raise ValueError("Company not found.")
    if not company.implementation_mode_enabled:
        company.implementation_mode_enabled = True
        company.implementation_started_at = now
        company.implementation_exited_at = None
        audit.record(
            db,
            actor,
            "update",
            "settings",
            company.id,
            f"Entered setup mode for {company.name}"[:500],
            changes={"implementation_mode_enabled": [False, True]},
        )
        from app.reporting.services import first_discovery

        first_discovery.ensure_lifecycle_snapshot(db, company.id, actor, kind="onboarding", now=now)
        db.flush()
    return State(
        company_id=company.id,
        company_name=company.name,
        enabled=bool(company.implementation_mode_enabled),
        started_at=company.implementation_started_at,
        exited_at=company.implementation_exited_at,
        baselined_at=company.implementation_baselined_at,
    )


def exit_mode(db: Session, company_id: int, actor: str, now: datetime | None = None) -> State:
    """Disable Setup Mode (go live) for ``company_id`` and audit the transition. Flushes."""
    now = now or utcnow()
    company = db.get(Company, company_id)
    if company is None:
        raise ValueError("Company not found.")
    if company.implementation_mode_enabled:
        company.implementation_mode_enabled = False
        company.implementation_exited_at = now
        audit.record(
            db,
            actor,
            "update",
            "settings",
            company.id,
            f"Exited setup mode and went live for {company.name}"[:500],
            changes={"implementation_mode_enabled": [True, False]},
        )
        from app.reporting.services import first_discovery

        first_discovery.ensure_lifecycle_snapshot(db, company.id, actor, kind="go_live", now=now)
        db.flush()
    return State(
        company_id=company.id,
        company_name=company.name,
        enabled=bool(company.implementation_mode_enabled),
        started_at=company.implementation_started_at,
        exited_at=company.implementation_exited_at,
        baselined_at=company.implementation_baselined_at,
    )


def _visible_setup_rows(db: Session, user: User | None, rows: list[Suggestion]) -> list[Suggestion]:
    """A stored exposure can be out of scope even while its case is still pending."""
    from app.collaboration.services import inbox_view, suggestion_rules

    scoped = [row for row in rows if row.rule_key == suggestion_actions.EXPOSURE_RULE
              or (row.rule_key in suggestion_rules.DIRECTORY_PERSON_RULES and (row.subject_key or "").startswith("person:"))
              or (row.subject_key or "").startswith(("account:", "app:"))]
    if not scoped:
        return rows
    allowed = set(inbox_view._visible(db, user, scoped)) if user is not None else set()
    withheld = set(scoped) - allowed
    return [row for row in rows if row not in withheld]


def baseline_findings(
    db: Session,
    company_id: int,
    actor: User | str,
    *,
    today: date | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Acknowledge and baseline pre-existing Day-1 findings for ``company_id`` before going live.

    1. Evaluates the unified governance inbox for ``company_id`` so all current Day-1 findings exist
       as stored ``Suggestion`` rows, then dismisses open (``pending`` / ``snoozed``) deterministic
       rows with ``BASELINE_REASON`` (recording ``CaseEvent`` history and clearing ``investigating``).
    2. Applies the organisation's initial confirmation grace to active owned assets in ``company_id``
       whose ``next_review`` and ``last_reviewed`` are blank.
    Audited; flushes.
    """
    from app.collaboration.services import confirmations, operational_cases, suggestion_inbox

    today = today or today_utc()
    now = now or utcnow()
    company = db.get(Company, company_id)
    if company is None:
        raise ValueError("Company not found.")

    # Ensure current deterministic findings are materialised in the unified suggestions store first.
    suggestion_inbox.evaluate(db, company_id=company_id, today=today, now=now)

    inbox_rows = (
        db.query(Suggestion)
        .filter(
            Suggestion.company_id == company_id,
            Suggestion.tier == "deterministic",
            Suggestion.status.in_(("pending", "snoozed")),
        )
        .all()
    )
    user = actor if isinstance(actor, User) else None
    if isinstance(actor, User):
        actor = actor.email
    inbox_baselined = 0
    for row in _visible_setup_rows(db, user, inbox_rows):
        if row.rule_key == suggestion_actions.EXPOSURE_RULE:
            if user is None:
                continue
            try:
                suggestion_actions._may_change(db, user, row)
            except suggestion_actions.SuggestionActionError:
                continue
        row.status = "dismissed"
        row.snoozed_until = None
        row.dismiss_reason = BASELINE_REASON
        row.resolved_by = actor[:254]
        row.resolved_at = now
        row.updated_at = now
        ev = dict(row.evidence_json or {})
        ev.pop("auto_close_blocked", None)
        ev.pop("feed_completeness_note", None)
        row.evidence_json = ev
        if operational_cases.operational(row):
            row.investigating = False
            operational_cases.record(db, row, actor[:254], now, "dismiss", BASELINE_REASON)
        inbox_baselined += 1

    # Initial confirmation grace for unscheduled owned assets
    grace_applied = confirmations.apply_initial_grace_bulk(db, company_id, actor, today=today)

    company.implementation_baselined_at = now
    summary = (
        f"Baselined Day-1 setup findings for {company.name}: "
        f"{inbox_baselined} findings, "
        f"{grace_applied} assets given initial confirmation grace"
    )
    audit.record(
        db,
        actor,
        "update",
        "settings",
        company.id,
        summary[:500],
        changes={
            "inbox_baselined": [0, inbox_baselined],
            "grace_applied": [0, grace_applied],
        },
    )
    db.flush()
    return {
        "inbox_baselined": inbox_baselined,
        "legacy_baselined": 0,
        "grace_applied": grace_applied,
        "total_baselined": inbox_baselined,
    }


def readiness(db: Session, company_id: int, *, today: date | None = None, now: datetime | None = None,
              user: User | None = None, _open_count: int | None = None) -> Readiness:
    """Compute the 4-step Go-Live Readiness Checklist for ``company_id``."""
    from app.collaboration.services import confirmations

    today = today or today_utc()
    now = now or utcnow()
    state = get_state(db, company_id)
    if state is None:
        raise ValueError("Company not found.")

    # Step 1: Connectors synced (tracked per Integration connection row so a second unsynced connection is visible)
    from app.models import IntegrationRun

    enabled_integrations = (
        db.query(Integration)
        .filter(Integration.company_id == company_id, Integration.enabled.is_(True))
        .order_by(Integration.kind, Integration.id)
        .all()
    )
    enabled_ids = [i.id for i in enabled_integrations]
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
    synced_conns = [i for i in enabled_integrations if i.first_synced_at is not None or i.id in run_synced_ids]
    waiting_labels: list[str] = []
    for i in enabled_integrations:
        if i.first_synced_at is not None or i.id in run_synced_ids:
            continue
        kind_label = sightings.TOOL_LABELS.get(i.kind, i.kind)
        name = (i.name or "").strip()
        waiting_labels.append(f"{kind_label} ({name})" if name and name.lower() != kind_label.lower() else kind_label)
    waiting_kinds = tuple(waiting_labels)

    if not enabled_integrations:
        conn_ready = False
        conn_detail = "No connectors enabled yet. Enable at least one connector or import a spreadsheet."
    elif waiting_kinds:
        conn_ready = False
        conn_detail = (
            f"{len(synced_conns)} of {len(enabled_integrations)} enabled connectors synced. "
            f"Waiting for first completed sync: {', '.join(waiting_kinds)}."
        )
    else:
        conn_ready = True
        conn_detail = (
            f"All {len(synced_conns)} enabled "
            f"{'connector has' if len(synced_conns) == 1 else 'connectors have'} completed at least one sync."
        )

    # Step 2: Ownership & confirmation grace
    active_filter = [
        Asset.company_id == company_id,
        Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
        Asset.merged_into_asset_id.is_(None),
    ]
    active_assets = db.scalar(select(func.count(Asset.id)).where(*active_filter)) or 0
    has_owner = or_(Asset.owner_id.isnot(None), func.coalesce(func.btrim(Asset.owner_group), "") != "")
    owned_assets = db.scalar(select(func.count(Asset.id)).where(*active_filter, has_owner)) or 0
    unscheduled_owned = (
        db.scalar(
            select(func.count(Asset.id)).where(
                *active_filter,
                has_owner,
                Asset.next_review.is_(None),
                Asset.last_reviewed.is_(None),
            )
        )
        or 0
    )
    cfg = confirmations.load(db)
    if active_assets == 0:
        owner_ready = False
        owner_detail = "No active assets loaded yet."
    else:
        pct = round((owned_assets / active_assets) * 100)
        if cfg.initial_grace_days <= 0:
            owner_ready = owned_assets > 0
            owner_detail = (
                f"{pct}% of active assets ({owned_assets:,} of {active_assets:,}) have an owner. "
                "Initial confirmation grace is turned off under Owner confirmation settings."
            )
        elif unscheduled_owned:
            owner_ready = False
            owner_detail = (
                f"{pct}% of active assets ({owned_assets:,} of {active_assets:,}) have an owner. "
                f"{unscheduled_owned:,} owned {'asset still has' if unscheduled_owned == 1 else 'assets still have'} "
                f"a blank next review date (baseline applies {cfg.initial_grace_days}-day initial grace)."
            )
        else:
            owner_ready = owned_assets > 0
            owner_detail = (
                f"{pct}% of active assets ({owned_assets:,} of {active_assets:,}) have an owner "
                f"({cfg.initial_grace_days}-day initial confirmation grace active for newly owned assets)."
            )

    # Step 3: Outbound mail & scheduled digests
    if state.enabled:
        mail_ready = True
        mail_detail = "Weekly suggestion pings and scheduled outbound alert digests are paused while setup mode is active."
    else:
        mail_ready = True
        mail_detail = "Live operations active. Scheduled digests and weekly suggestion pings run on their configured schedules."

    # Step 4: Historical Day-1 findings (unified stored deterministic Suggestion rows)
    open_inbox = _open_count if _open_count is not None else len(_open_setup_findings(db, company_id, user, today))
    open_legacy = 0
    total_open = open_inbox
    if total_open == 0:
        baseline_ready = True
        if state.baselined_at:
            baseline_detail = "Historical Day-1 findings baselined. Inbox is clean for go-live."
        else:
            baseline_detail = "No open pre-existing findings waiting in the inbox."
    else:
        baseline_ready = False
        baseline_detail = (
            f"{total_open:,} pre-existing {'finding' if total_open == 1 else 'findings'} waiting "
            "in the governance inbox. Baseline them to start live operations cleanly."
        )

    items = (
        ChecklistItem("connectors", "Connectors synced", conn_detail, conn_ready, "Connectors", "/integrations"),
        ChecklistItem("ownership", "Ownership and confirmation grace", owner_detail, owner_ready, "Owner confirmation", "/admin/owner-confirmation"),
        ChecklistItem("digests", "Outbound alerts and digests", mail_detail, mail_ready),
        ChecklistItem("baseline", "Baseline Day-1 findings", baseline_detail, baseline_ready, "Suggestions", "/suggestions"),
    )
    return Readiness(
        state=state,
        items=items,
        ready_count=sum(1 for item in items if item.ready),
        total_count=len(items),
        connectors_enabled=len(enabled_integrations),
        connectors_synced=len(synced_conns),
        connectors_waiting=waiting_kinds,
        active_assets=active_assets,
        owned_assets=owned_assets,
        unscheduled_owned_assets=unscheduled_owned,
        initial_grace_days=cfg.initial_grace_days,
        open_inbox_suggestions=open_inbox,
        open_legacy_suggestions=open_legacy,
    )


def _open_finding_clause(today: date):
    """Open deterministic findings (pending or expired snooze), matching Wave 17 inbox_view._is_open."""
    return or_(
        Suggestion.status == "pending",
        and_(
            Suggestion.status == "snoozed",
            or_(Suggestion.snoozed_until.is_(None), Suggestion.snoozed_until <= today),
        ),
    )


def apply_initial_grace(
    db: Session,
    company_id: int,
    actor: str,
    *,
    today: date | None = None,
) -> int:
    """Apply initial confirmation grace to unscheduled owned assets without dismissing findings."""
    from app.collaboration.services import confirmations

    today = today or today_utc()
    company = db.get(Company, company_id)
    if company is None:
        raise SetupModeError("Company not found.")
    count = confirmations.apply_initial_grace_bulk(db, company_id, actor, today=today)
    if count:
        audit.record(
            db,
            actor,
            "update",
            "settings",
            company.id,
            f"Applied initial confirmation grace to {count} owned {'asset' if count == 1 else 'assets'} for {company.name}"[:500],
            changes={"grace_applied": [0, count]},
        )
        db.flush()
    return count


def set_stage_status(
    db: Session,
    company_id: int,
    stage_key: str,
    status: str,
    actor: User,
    *,
    note: str = "",
    now: datetime | None = None,
) -> SetupStageState:
    """Persist an explicit stage transition (``pending``, ``in_progress``, ``completed``, or ``skipped``)."""
    now = now or utcnow()
    if stage_key not in STAGE_KEYS:
        raise SetupModeError("Unknown setup stage.")
    if status not in STAGE_STATUSES:
        raise SetupModeError("Choose pending, in progress, completed, or skipped.")
    company = db.get(Company, company_id)
    if company is None:
        raise SetupModeError("Company not found.")
    if stage_key == "go_live" and status == "completed" and company.implementation_mode_enabled:
        raise SetupModeError("Exit setup mode to complete the Go live stage.")
    clean_note = (note or "").strip()[:300]
    actor_id = actor.id if actor.id and actor.id > 0 else None
    actor_email = (actor.email or "")[:254]

    existing = db.scalar(
        select(SetupStageState).where(
            SetupStageState.company_id == company_id,
            SetupStageState.stage_key == stage_key,
        )
    )
    old_status = existing.status if existing is not None else "pending"
    update_vals: dict[str, Any] = {
        "status": status,
        "updated_at": now,
        "updated_by_id": actor_id,
        "updated_by_email": actor_email,
    }
    if clean_note or status in ("pending", "completed"):
        update_vals["note"] = clean_note
    stmt = (
        pg_insert(SetupStageState)
        .values(
            company_id=company_id,
            stage_key=stage_key,
            status=status,
            updated_at=now,
            updated_by_id=actor_id,
            updated_by_email=actor_email,
            note=clean_note,
        )
        .on_conflict_do_update(
            constraint="uq_setup_stage_states_company_stage",
            set_=update_vals,
        )
    )
    db.execute(stmt)
    db.flush()
    row = db.scalar(
        select(SetupStageState)
        .where(SetupStageState.company_id == company_id, SetupStageState.stage_key == stage_key)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    audit.record(
        db,
        actor_email,
        "update",
        "setup_stage",
        row.id,
        f"Set setup stage '{stage_key}' to {status} for {company.name}"[:500],
        changes={"stage_key": [stage_key, stage_key], "status": [old_status, status]},
    )
    return row


_RULE_LABELS: dict[str, str] = {
    "coverage_drift": "Security tool coverage drift",
    "compound_pii_risk": "Personal-data asset risk",
    "renewal_risk": "Supplier / contract renewal risk",
    "leaver_exposure": "Leaver still linked to records",
    "critical_cert_expiry": "Expiring certificate on critical service",
    "leaver": "Asset owned by leaver",
    "warranty": "Warranty ending or expired",
    "unseen": "Device unseen by connectors",
    "end_of_support": "End-of-support software",
    "dormant_admin": "Dormant administrator account",
    "leaver_access": "Leaver with active M365 access",
    "risky_app": "High-privilege non-human identity",
    "guest_privilege": "Privileged guest account",
    "owner_unconfirmed": "Unconfirmed asset owner",
    "observed_connection": "Observed network connection",
    "software_zero": "Software product with zero installations",
}


def rule_label(rule_key: str) -> str:
    return _RULE_LABELS.get(rule_key, rule_key.replace("_", " ").capitalize())


def _open_setup_findings(db: Session, company_id: int, user: User | None, today: date) -> list[Suggestion]:
    rows = list(
        db.scalars(
            select(Suggestion)
            .where(
                Suggestion.company_id == company_id,
                Suggestion.tier == "deterministic",
                _open_finding_clause(today),
            )
            .order_by(Suggestion.id.asc())
        ).all()
    )
    return _visible_setup_rows(db, user, rows)


def finding_groups(
    db: Session,
    company_id: int,
    *,
    today: date | None = None,
    now: datetime | None = None,
    user: User | None = None,
) -> list[FindingGroup]:
    """Group open deterministic Governance Inbox findings by ``rule_key``, prioritising critical/high."""
    return _group_findings(db, company_id, _open_setup_findings(db, company_id, user, today or today_utc()))


def _group_findings(db: Session, company_id: int, rows: list[Suggestion]) -> list[FindingGroup]:
    from app.collaboration.services import suggestion_rules

    rows = [
        r
        for r in rows
        if not (mod := suggestion_rules.source_module(r.rule_key, r.tier)) or entitlements.active_can_read(mod)
    ]
    if not rows:
        return []

    latest_by_rule: dict[str, FindingTriageDecision] = {}
    recent_decisions = list(
        db.scalars(
            select(FindingTriageDecision)
            .where(FindingTriageDecision.company_id == company_id)
            .order_by(FindingTriageDecision.decided_at.desc(), FindingTriageDecision.id.desc())
            .limit(100)
        ).all()
    )
    for dec in recent_decisions:
        latest_by_rule.setdefault(dec.rule_key, dec)

    buckets: dict[str, dict[str, int]] = {}
    for row in rows:
        counts = buckets.setdefault(
            row.rule_key,
            {"critical": 0, "high": 0, "medium": 0, "low": 0, "info": 0},
        )
        sev = row.severity if row.severity in counts else "info"
        counts[sev] += 1

    groups: list[FindingGroup] = []
    for rk, c in buckets.items():
        top = next((s for s in ("critical", "high", "medium", "low", "info") if c[s] > 0), "info")
        groups.append(
            FindingGroup(
                rule_key=rk,
                title=rule_label(rk),
                total_count=sum(c.values()),
                critical_count=c["critical"],
                high_count=c["high"],
                medium_count=c["medium"],
                low_count=c["low"],
                info_count=c["info"],
                top_severity=top,
                keep_visible=(c["critical"] + c["high"]) > 0,
                drill_href=f"/suggestions?check={rk}",
                last_decision=latest_by_rule.get(rk),
            )
        )
    groups.sort(
        key=lambda g: (
            -suggestion_rules.SEVERITY_RANK.get(g.top_severity, 0),
            -g.total_count,
            g.rule_key,
        )
    )
    return groups


def apply_group_disposition(
    db: Session,
    company_id: int,
    rule_key: str,
    disposition: str,
    actor: User,
    *,
    severity_filter: str = "all",
    team_id: int | None = None,
    assignee_user_id: int | None = None,
    defer_until: date | None = None,
    justification: str = "",
    today: date | None = None,
    now: datetime | None = None,
) -> FindingTriageDecision:
    """Apply an audited per-group disposition to open deterministic findings in ``company_id``.

    Writes directly into Wave 17's stored Governance Inbox cases (``Suggestion`` + ``CaseEvent``)
    so no finding disappears silently without a recorded owner, deferral date, or risk justification.
    """
    from app.collaboration.services import operational_cases, records

    today = today or today_utc()
    now = now or utcnow()
    if actor is None or actor.company_id != company_id or not actor.is_active:
        raise SetupModeError("Only an active administrator of this organisation can triage setup findings.")
    clean_rule = (rule_key or "").strip()[:60]
    if not clean_rule:
        raise SetupModeError("Choose a finding group to triage.")
    if disposition not in TRIAGE_DISPOSITIONS:
        raise SetupModeError("Choose a valid finding disposition.")
    clean_sev = (severity_filter or "all").strip().lower()
    if clean_sev not in ("all", "critical", "high", "medium", "low", "info"):
        raise SetupModeError("Invalid severity filter.")
    clean_just = (justification or "").strip()[:500]

    company = db.get(Company, company_id)
    if company is None:
        raise SetupModeError("Company not found.")

    if disposition == "defer_until":
        if defer_until is None:
            raise SetupModeError("Choose a future deferral date.")
        if defer_until <= today:
            raise SetupModeError("The deferral date must be in the future.")
        if (defer_until - today).days > MAX_DEFER_DAYS:
            raise SetupModeError(f"Deferral dates cannot be more than {MAX_DEFER_DAYS} days away.")
    elif disposition == "accept_risk":
        if len(clean_just) < MIN_ACCEPT_JUSTIFICATION:
            raise SetupModeError(
                f"Accepting risk requires a recorded justification of at least {MIN_ACCEPT_JUSTIFICATION} characters."
            )

    team: Team | None = None
    explicit_assignee: User | None = None
    team_members: list[User] = []
    if disposition == "assign_team":
        if team_id is None and assignee_user_id is None:
            raise SetupModeError("Choose a team or person to assign these findings to.")
        if team_id is not None:
            team = db.scalar(select(Team).where(Team.id == int(team_id), records.team_clause(db, company_id)))
            if team is None:
                raise SetupModeError("Selected team was not found in this organisation.")
            team_members = list(
                db.scalars(
                    select(User)
                    .join(TeamMember, TeamMember.user_id == User.id)
                    .join(SignInAccount, SignInAccount.person_id == User.id)
                    .where(
                        TeamMember.team_id == team.id,
                        User.company_id == company_id,
                        User.is_active.is_(True),
                        SignInAccount.role.in_(("editor", "admin", "custom")),
                    )
                    .order_by(User.id.asc())
                ).all()
            )
        if assignee_user_id is not None:
            explicit_assignee = db.scalar(
                select(User).where(
                    User.id == int(assignee_user_id),
                    User.company_id == company_id,
                    User.is_active.is_(True),
                )
            )
            if explicit_assignee is None:
                raise SetupModeError("Selected assignee must be an active user in this organisation.")
            if team is not None and not any(m.id == explicit_assignee.id for m in team_members):
                raise SetupModeError("Selected assignee must be an active member of the chosen team.")

    stmt = (
        select(Suggestion)
        .where(
            Suggestion.company_id == company_id,
            Suggestion.tier == "deterministic",
            Suggestion.rule_key == clean_rule,
            _open_finding_clause(today),
        )
        .order_by(Suggestion.id.asc())
        .with_for_update()
    )
    if clean_sev != "all":
        stmt = stmt.where(Suggestion.severity == clean_sev)
    rows = _visible_setup_rows(db, actor, list(db.scalars(stmt).all()))
    if not rows:
        raise SetupModeError("No open findings match that group anymore.")

    # Pre-validate permissions, operational case support, and authorised owners for EVERY row before mutating any row.
    exposure_owners = None
    if clean_rule == suggestion_actions.EXPOSURE_RULE and disposition in ("investigate_now", "assign_team"):
        candidates = [actor] if disposition == "investigate_now" else (
            [explicit_assignee] if explicit_assignee is not None else team_members
        )
        exposure_owners = operational_cases.exposure_owner_cases(db, company_id, candidates, rows)

    def can_own(candidate: User, case: Suggestion) -> bool:
        if exposure_owners is not None:
            return case.id in exposure_owners.get(candidate.id, set())
        return operational_cases.is_authorised_owner(db, candidate, case)

    planned_owners: dict[int, User] = {}
    for row in rows:
        is_op = operational_cases.operational(row)
        if disposition in ("investigate_now", "assign_team") and not is_op:
            raise SetupModeError(
                "Observed connection findings cannot be assigned or marked investigating here; choose Defer or Accept risk."
            )
        try:
            suggestion_actions._may_change(db, actor, row)
        except suggestion_actions.SuggestionActionError as exc:
            raise SetupModeError(str(exc)) from None
        if disposition == "investigate_now" and row.case_owner_id is None:
            if not can_own(actor, row):
                raise SetupModeError("You do not have permission to take ownership of all findings in this group.")
            planned_owners[row.id] = actor
        elif disposition == "assign_team":
            chosen: User | None = None
            if explicit_assignee is not None:
                if can_own(explicit_assignee, row):
                    chosen = explicit_assignee
            else:
                for cand in team_members:
                    if can_own(cand, row):
                        chosen = cand
                        break
            if chosen is None:
                raise SetupModeError(
                    "No active, authorised member of that team can own all findings in this group."
                )
            planned_owners[row.id] = chosen

    actor_email = (actor.email or "")[:254]
    assigned_owner_id: int | None = None
    affected = 0

    with db.begin_nested():
        for row in rows:
            is_op = operational_cases.operational(row)
            if disposition == "investigate_now":
                row.status = "pending"
                row.snoozed_until = None
                row.updated_at = now
                if is_op:
                    if row.case_owner_id is None and row.id in planned_owners:
                        row.case_owner_id = planned_owners[row.id].id
                    row.investigating = True
                    reason = clean_just or "Marked for immediate investigation during guided setup"
                    operational_cases.record(db, row, actor_email, now, "investigate", reason[:300])
                affected += 1
            elif disposition == "assign_team":
                chosen = planned_owners[row.id]
                row.status = "pending"
                row.snoozed_until = None
                row.updated_at = now
                row.case_owner_id = chosen.id
                row.investigating = True
                if assigned_owner_id is None:
                    assigned_owner_id = chosen.id
                team_part = f"team {team.name}" if team is not None else chosen.display_name
                note = f"Assigned to {team_part} during guided setup"
                if clean_just:
                    note = f"{note}: {clean_just}"
                operational_cases.record(db, row, actor_email, now, "assign", note[:300])
                affected += 1
            elif disposition == "defer_until":
                assert defer_until is not None
                row.status = "snoozed"
                row.snoozed_until = defer_until
                row.updated_at = now
                if is_op:
                    row.investigating = False
                    note = f"Deferred during guided setup until {defer_until.isoformat()}"
                    if clean_just:
                        note = f"{note}: {clean_just}"
                    operational_cases.record(db, row, actor_email, now, "snooze", note[:300])
                affected += 1
            elif disposition == "accept_risk":
                reason = f"Accepted during setup: {clean_just}"[:300]
                row.status = "dismissed"
                row.snoozed_until = None
                row.dismiss_reason = reason
                row.resolved_by = actor_email
                row.resolved_at = now
                row.updated_at = now
                ev = dict(row.evidence_json or {})
                ev.pop("auto_close_blocked", None)
                ev.pop("feed_completeness_note", None)
                row.evidence_json = ev
                if is_op:
                    row.investigating = False
                    operational_cases.record(db, row, actor_email, now, "dismiss", reason)
                affected += 1

        decision = FindingTriageDecision(
            company_id=company_id,
            rule_key=clean_rule,
            severity=clean_sev,
            disposition=disposition,
            assigned_team_id=team.id if team is not None else None,
            assigned_user_id=assigned_owner_id,
            defer_until=defer_until if disposition == "defer_until" else None,
            justification=clean_just,
            affected_count=affected,
            decided_by_id=actor.id if actor.id and actor.id > 0 else None,
            decided_by_email=actor_email,
            decided_at=now,
        )
        db.add(decision)
        db.flush()
        audit.record(
            db,
            actor_email,
            "create",
            "finding_triage_decision",
            decision.id,
            f"Setup triage ({disposition}) on {clean_rule} ({affected} findings) for {company.name}"[:500],
            changes={
                "rule_key": [None, clean_rule],
                "disposition": [None, disposition],
                "affected_count": [0, affected],
            },
        )
    return decision


def go_live_preview(
    db: Session,
    company_id: int,
    *,
    today: date | None = None,
    now: datetime | None = None,
    user: User | None = None,
    _open_count: int | None = None,
) -> GoLivePreview:
    """Dry-run summary of exact operational notifications and recipients that will activate on Go Live."""
    today = today or today_utc()
    now = now or utcnow()
    channels: list[PreviewChannel] = []
    all_recipients: dict[str, PreviewRecipient] = {}

    def _add_recips(users: list[User]) -> tuple[PreviewRecipient, ...]:
        seen: dict[str, PreviewRecipient] = {}
        for u in users:
            key = (u.email or "").strip().lower()
            if not key or key in seen:
                continue
            r = PreviewRecipient(display_name=u.display_name or u.email, email=u.email)
            seen[key] = r
            all_recipients.setdefault(key, r)
        return tuple(seen.values())

    # 1. Queued notification digests paused during setup mode
    digest_rows = db.execute(
        select(User, func.count(Notification.id))
        .join(Notification, Notification.user_id == User.id)
        .where(
            User.company_id == company_id,
            User.is_active.is_(True),
            Notification.digest.is_(True),
        )
        .group_by(User.id)
        .order_by(User.display_name.asc(), User.id.asc())
    ).all()
    digest_users = [u for u, _cnt in digest_rows]
    digest_items = sum(int(cnt) for _u, cnt in digest_rows)
    digest_recips = _add_recips(digest_users)
    channels.append(
        PreviewChannel(
            key="digests",
            title="Queued notification digests",
            would_fire=digest_items > 0,
            item_count=digest_items,
            recipient_count=len(digest_recips),
            recipients=digest_recips[:8],
            detail=(
                f"{digest_items:,} queued {'digest item' if digest_items == 1 else 'digest items'} "
                f"will send to {len(digest_recips)} {'person' if len(digest_recips) == 1 else 'people'} on next digest run."
                if digest_items
                else "No pending notification digests waiting to send."
            ),
            manage_href="/admin/notifications",
        )
    )

    # 2. Weekly governance inbox pings (matches suggestions.weekly: all active non-staff users)
    open_findings = _open_count if _open_count is not None else len(_open_setup_findings(db, company_id, user, today))
    ping_users = list(
        db.scalars(
            select(User)
            .join(SignInAccount, SignInAccount.person_id == User.id)
            .where(
                User.company_id == company_id,
                User.is_active.is_(True),
                SignInAccount.role.notin_(("staff",)),
            )
            .order_by(User.display_name.asc(), User.id.asc())
        ).all()
    )
    ping_recips = _add_recips(ping_users) if open_findings > 0 else ()
    channels.append(
        PreviewChannel(
            key="weekly_suggestions",
            title="Weekly governance inbox pings",
            would_fire=open_findings > 0 and len(ping_recips) > 0,
            item_count=int(open_findings),
            recipient_count=len(ping_recips),
            recipients=ping_recips[:8],
            detail=(
                f"{open_findings:,} open {'finding' if open_findings == 1 else 'findings'} will notify "
                f"{len(ping_recips)} active register {'user' if len(ping_recips) == 1 else 'users'}."
                if open_findings > 0
                else "No open pending findings — weekly governance pings stay quiet."
            ),
            manage_href="/suggestions",
        )
    )

    # 3. Due / overdue owner confirmation reminders (direct person owners + team-owned assets in company_id)
    due_review_clause = or_(Asset.next_review.is_(None), Asset.next_review <= today)
    overdue_rows = db.execute(
        select(User, func.count(Asset.id))
        .join(Asset, Asset.owner_id == User.id)
        .where(
            Asset.company_id == company_id,
            Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
            Asset.merged_into_asset_id.is_(None),
            due_review_clause,
            User.company_id == company_id,
            User.is_active.is_(True),
        )
        .group_by(User.id)
        .order_by(User.display_name.asc(), User.id.asc())
    ).all()
    overdue_users = [u for u, _cnt in overdue_rows]
    overdue_assets = sum(int(cnt) for _u, cnt in overdue_rows)

    # Include team-owned assets with due/blank next_review where active same-company team members exist
    team_group_rows = db.execute(
        select(func.lower(func.btrim(Asset.owner_group)), func.count(Asset.id))
        .where(
            Asset.company_id == company_id,
            Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
            Asset.merged_into_asset_id.is_(None),
            Asset.owner_id.is_(None),
            func.coalesce(func.btrim(Asset.owner_group), "") != "",
            due_review_clause,
        )
        .group_by(func.lower(func.btrim(Asset.owner_group)))
    ).all()
    if team_group_rows:
        group_keys = [gk for gk, _c in team_group_rows if gk]
        from app.collaboration.services import records

        matching_teams = list(
            db.scalars(
                select(Team).where(Team.name_key.in_(group_keys), records.team_clause(db, company_id))
            ).all()
        )
        if matching_teams:
            matched_keys = {t.name_key for t in matching_teams}
            overdue_assets += sum(int(c) for gk, c in team_group_rows if gk in matched_keys)
            team_owner_users = list(
                db.scalars(
                    select(User)
                    .join(TeamMember, TeamMember.user_id == User.id)
                    .where(
                        TeamMember.team_id.in_([t.id for t in matching_teams]),
                        User.company_id == company_id,
                        User.is_active.is_(True),
                    )
                    .order_by(User.display_name.asc(), User.id.asc())
                ).all()
            )
            overdue_users.extend(team_owner_users)

    overdue_recips = _add_recips(overdue_users)
    channels.append(
        PreviewChannel(
            key="owner_confirmations",
            title="Owner confirmation reminders",
            would_fire=overdue_assets > 0 and len(overdue_recips) > 0,
            item_count=overdue_assets,
            recipient_count=len(overdue_recips),
            recipients=overdue_recips[:8],
            detail=(
                f"{overdue_assets:,} due or unscheduled {'asset' if overdue_assets == 1 else 'assets'} "
                f"across {len(overdue_recips)} {'owner' if len(overdue_recips) == 1 else 'owners'}."
                if overdue_assets
                else "No owned assets are currently due for confirmation."
            ),
            manage_href="/admin/owner-confirmation",
        )
    )

    # 4. Optional Assizio Intelligence scheduled alerts & coverage policy notifications
    ee_preview = extensions.load().capability("intelligence.setup_go_live_preview")
    if callable(ee_preview) and entitlements.active_can_read(entitlements.INTELLIGENCE):
        for entry in ee_preview(db, company_id, today=today, now=now) or ():
            raw_recips = [
                PreviewRecipient(display_name=r["display_name"], email=r["email"])
                for r in (entry.get("recipients") or ())
                if r.get("email")
            ]
            for r in raw_recips:
                all_recipients.setdefault(r.email.strip().lower(), r)
            channels.append(
                PreviewChannel(
                    key=str(entry["key"]),
                    title=str(entry["title"]),
                    would_fire=bool(entry["would_fire"]),
                    item_count=int(entry["item_count"]),
                    recipient_count=int(entry["recipient_count"]),
                    recipients=tuple(raw_recips[:8]),
                    detail=str(entry["detail"]),
                    manage_href=str(entry.get("manage_href") or ""),
                )
            )

    total_items = sum(ch.item_count for ch in channels if ch.would_fire)
    return GoLivePreview(
        channels=tuple(channels),
        total_items=total_items,
        unique_recipient_count=len(all_recipients),
        unique_recipients=tuple(list(all_recipients.values())[:12]),
    )


def guided_setup(
    db: Session,
    company_id: int,
    *,
    today: date | None = None,
    now: datetime | None = None,
    user: User | None = None,
) -> GuidedSetup:
    """Compute the 7-stage Guided Setup Mode view, per-group finding matrix, and Go-Live Preview."""
    today = today or today_utc()
    now = now or utcnow()
    rows = _open_setup_findings(db, company_id, user, today)
    base = readiness(db, company_id, today=today, now=now, user=user, _open_count=len(rows))

    saved_rows = {
        row.stage_key: row
        for row in db.scalars(
            select(SetupStageState).where(SetupStageState.company_id == company_id)
        ).all()
    }

    open_reconcile = (
        db.scalar(
            select(func.count(ReconciliationQueueItem.id)).where(
                ReconciliationQueueItem.company_id == company_id,
                ReconciliationQueueItem.status == "open",
            )
        )
        or 0
    )
    has_snapshot = (
        db.scalar(
            select(FirstDiscoverySnapshot.id)
            .where(FirstDiscoverySnapshot.company_id == company_id)
            .limit(1)
        )
        is not None
    )
    groups = tuple(_group_findings(db, company_id, rows))
    high_priority = sum(g.critical_count + g.high_count for g in groups)
    recent_decisions = tuple(
        db.scalars(
            select(FindingTriageDecision)
            .where(FindingTriageDecision.company_id == company_id)
            .order_by(FindingTriageDecision.decided_at.desc(), FindingTriageDecision.id.desc())
            .limit(12)
        ).all()
    )
    preview = go_live_preview(db, company_id, today=today, now=now, user=user, _open_count=len(rows))
    has_intel = entitlements.active_can_read(entitlements.INTELLIGENCE)

    owner_pct = round((base.owned_assets / base.active_assets) * 100) if base.active_assets else 0

    stage_specs: list[dict[str, Any]] = [
        {
            "key": "connect",
            "title": "Connect sources",
            "summary": "Link directory, endpoint, or cloud connectors and finish their first sync.",
            "auto_ready": base.connectors_enabled > 0 and not base.connectors_waiting,
            "started": base.connectors_enabled > 0,
            "metric_label": f"{base.connectors_synced} / {base.connectors_enabled} synced"
            if base.connectors_enabled
            else "0 connectors",
            "detail": base.items[0].detail,
            "action_label": "Connectors",
            "action_href": "/integrations",
        },
        {
            "key": "discover",
            "title": "Review first discovery",
            "summary": "Inspect your baseline device, duplicate, ownership, and exposure counts.",
            "auto_ready": has_snapshot and base.active_assets > 0,
            "started": base.active_assets > 0 or has_snapshot,
            "metric_label": f"{base.active_assets:,} active assets"
            + (" · baseline saved" if has_snapshot else ""),
            "detail": (
                f"{base.active_assets:,} active assets loaded."
                + (
                    " Onboarding snapshot recorded for pilot progress tracking."
                    if has_snapshot
                    else " Open the First-Discovery Report and capture an onboarding baseline."
                )
            ),
            "action_label": "First-Discovery Report",
            "action_href": "/reports/first-discovery",
        },
        {
            "key": "compare",
            "title": "Compare coverage & gaps",
            "summary": "Confirm tools agree on managed devices and verify protection gap visibility.",
            "auto_ready": base.connectors_synced >= 2,
            "started": base.connectors_synced >= 1,
            "metric_label": f"{base.connectors_synced} synced {'source' if base.connectors_synced == 1 else 'sources'}",
            "detail": (
                "Multiple sources synced — review Coverage Policies and tool differences."
                if base.connectors_synced >= 2
                else "Sync at least two sources to compare device coverage across tools (or skip if single-source)."
            ),
            "action_label": "Coverage policies" if has_intel else "Discovered records",
            "action_href": "/reports/coverage-policies" if has_intel else "/discovered",
        },
        {
            "key": "reconcile",
            "title": "Reconcile duplicates",
            "summary": "Resolve suspected duplicate records in the Reconciliation Queue before assigning owners.",
            "auto_ready": base.active_assets > 0 and open_reconcile == 0,
            "started": base.active_assets > 0,
            "metric_label": f"{open_reconcile:,} open" if open_reconcile else "Queue clear",
            "detail": (
                f"{open_reconcile:,} suspected {'duplicate' if open_reconcile == 1 else 'duplicates'} waiting in the Reconciliation Queue."
                if open_reconcile
                else "No unresolved duplicate candidates waiting in the Reconciliation Queue."
            ),
            "action_label": "Reconciliation",
            "action_href": "/reconciliation",
        },
        {
            "key": "assign",
            "title": "Assign owners & grace",
            "summary": "Verify asset ownership and apply initial confirmation grace to unscheduled assets.",
            "auto_ready": base.items[1].ready,
            "started": base.owned_assets > 0,
            "metric_label": f"{owner_pct}% owned"
            + (f" · {base.actionable_unscheduled_assets:,} need grace" if base.actionable_unscheduled_assets else ""),
            "detail": base.items[1].detail,
            "action_label": "Owner confirmation",
            "action_href": "/admin/owner-confirmation",
        },
        {
            "key": "govern",
            "title": "Triage Day-1 findings",
            "summary": "Handle each finding group selectively — keep critical/high issues visible, defer or accept lower risk with justification.",
            "auto_ready": len(groups) == 0,
            "started": len(recent_decisions) > 0 or base.state.baselined_at is not None,
            "metric_label": (
                f"{base.open_inbox_suggestions:,} open ({high_priority:,} critical/high)"
                if base.open_inbox_suggestions
                else "All triaged"
            ),
            "detail": (
                f"{base.open_inbox_suggestions:,} open findings across {len(groups)} "
                f"{'group' if len(groups) == 1 else 'groups'} — review each group below instead of blanket-dismissing."
                if base.open_inbox_suggestions
                else "All Day-1 deterministic findings have been triaged."
            ),
            "action_label": "Governance inbox",
            "action_href": "/suggestions",
        },
        {
            "key": "go_live",
            "title": "Preview & go live",
            "summary": "Review exact notifications and recipients that will activate, then exit Setup Mode.",
            "auto_ready": not base.state.enabled,
            "started": base.state.exited_at is not None,
            "metric_label": (
                "Live"
                if not base.state.enabled
                else f"{preview.unique_recipient_count} recipients on go-live"
            ),
            "detail": (
                f"Go-live preview: {preview.total_items:,} notification items across "
                f"{preview.unique_recipient_count} distinct "
                f"{'recipient' if preview.unique_recipient_count == 1 else 'recipients'}."
                if base.state.enabled
                else "Live operations are active."
            ),
            "action_label": "Jump to preview",
            "action_href": "#go-live-preview",
        },
    ]

    stages: list[StageProgress] = []
    for idx, spec in enumerate(stage_specs, start=1):
        saved = saved_rows.get(spec["key"])
        persisted = saved.status if saved is not None else "pending"
        if persisted == "skipped":
            effective = "skipped"
        elif spec["key"] == "go_live":
            effective = "completed" if not base.state.enabled else ("in_progress" if persisted == "in_progress" else "pending")
        elif persisted == "completed":
            effective = "completed"
        elif persisted == "in_progress":
            effective = "in_progress"
        elif spec["auto_ready"]:
            effective = "completed"
        elif spec["started"]:
            effective = "in_progress"
        else:
            effective = "pending"
        stages.append(
            StageProgress(
                number=idx,
                key=spec["key"],
                title=spec["title"],
                summary=spec["summary"],
                status=effective,
                persisted_status=persisted,
                auto_ready=bool(spec["auto_ready"]),
                metric_label=spec["metric_label"],
                detail=spec["detail"],
                action_label=spec["action_label"],
                action_href=spec["action_href"],
                updated_at=saved.updated_at if saved is not None else None,
                updated_by=saved.updated_by_email if saved is not None else "",
                note=saved.note if saved is not None else "",
            )
        )

    return GuidedSetup(
        readiness=base,
        stages=tuple(stages),
        completed_count=sum(1 for s in stages if s.status == "completed"),
        skipped_count=sum(1 for s in stages if s.status == "skipped"),
        total_stages=len(stages),
        finding_groups=groups,
        high_priority_findings=high_priority,
        recent_decisions=recent_decisions,
        preview=preview,
        has_onboarding_snapshot=has_snapshot,
    )
