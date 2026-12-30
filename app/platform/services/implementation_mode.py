"""Per-company Setup / Implementation Mode for calm staged enterprise onboarding (#697).

While Setup Mode is active for a company:
- Weekly suggestion pings (``suggestions.weekly``) and outbound scheduled notification/alert
  digests (``notification_mail.send_digests``, ``email_alerts.run``, ``coverage_alerts.run``)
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

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import constants
from app.connectors.services import sightings
from app.models import Asset, Company, Integration, Suggestion, SuggestionDismissal, today_utc, utcnow
from app.platform.services import access, audit

BASELINE_REASON = "Baselined during implementation setup"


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
        db.flush()
    return State(
        company_id=company.id,
        company_name=company.name,
        enabled=bool(company.implementation_mode_enabled),
        started_at=company.implementation_started_at,
        exited_at=company.implementation_exited_at,
        baselined_at=company.implementation_baselined_at,
    )


def baseline_findings(
    db: Session,
    company_id: int,
    actor: str,
    *,
    today: date | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Acknowledge and baseline pre-existing Day-1 findings for ``company_id`` before going live.

    1. Dismisses open (``pending`` / ``snoozed``) deterministic inbox suggestions in ``company_id``
       with ``BASELINE_REASON``.
    2. Records ``SuggestionDismissal`` rows for current legacy suggestions in ``company_id`` so
       historical Day-1 stale/leaver findings do not flood staff on go-live.
    3. Applies the organisation's initial confirmation grace to active owned assets in ``company_id``
       whose ``next_review`` and ``last_reviewed`` are blank.
    Audited; flushes.
    """
    from app.collaboration.services import confirmations, suggestions as legacy_suggestions

    today = today or today_utc()
    now = now or utcnow()
    company = db.get(Company, company_id)
    if company is None:
        raise ValueError("Company not found.")

    # 1. Open deterministic inbox suggestions in this company (avoid double-counting mirrored legacy rules,
    # and transition operational cases cleanly with CaseEvent history + cleared investigating flag)
    from app.collaboration.services import operational_cases

    legacy_rule_keys = set(legacy_suggestions.CHECKS)
    inbox_rows = (
        db.query(Suggestion)
        .filter(
            Suggestion.company_id == company_id,
            Suggestion.tier == "deterministic",
            Suggestion.status.in_(("pending", "snoozed")),
        )
        .all()
    )
    inbox_baselined = 0
    for row in inbox_rows:
        row.status = "dismissed"
        row.snoozed_until = None
        row.dismiss_reason = BASELINE_REASON
        row.resolved_by = actor[:254]
        row.resolved_at = now
        row.updated_at = now
        ev = dict(row.evidence_json or {})
        if "auto_close_blocked" in ev:
            ev.pop("auto_close_blocked", None)
            row.evidence_json = ev
        if operational_cases.operational(row):
            row.investigating = False
            row.case_revision = (row.case_revision or 0) + 1
            operational_cases.record(db, row, actor[:254], now, "dismiss", BASELINE_REASON)
        if row.rule_key not in legacy_rule_keys:
            inbox_baselined += 1

    # 2. Current legacy suggestions in this company (not already dismissed under current fingerprint/snooze)
    with access.unlimited(db):
        base_legacy = legacy_suggestions._all(
            db, today, now, legacy_suggestions.thresholds(db), None, identity=False, company_id=company_id
        )
    company_legacy = [item for item in base_legacy if item.company_id == company_id]
    legacy_suggestions._dismissals(db, company_legacy)
    legacy_baselined = 0
    for item in company_legacy:
        if legacy_suggestions.is_dismissed(item, today):
            continue
        if item.kind == "asset":
            dismissal = SuggestionDismissal(
                check_key=item.check,
                asset_id=item.record_id,
                fingerprint=item.fingerprint,
                reason=BASELINE_REASON,
                until=None,
                dismissed_by=actor[:254],
                dismissed_at=now,
            )
        elif item.kind == "licence":
            dismissal = SuggestionDismissal(
                check_key=item.check,
                licence_product_id=item.record_id,
                fingerprint=item.fingerprint,
                reason=BASELINE_REASON,
                until=None,
                dismissed_by=actor[:254],
                dismissed_at=now,
            )
        else:
            subject = str(item.extra.get("subject") or "")
            if not subject:
                continue
            dismissal = SuggestionDismissal(
                check_key=item.check,
                subject_key=subject[:120],
                fingerprint=item.fingerprint,
                reason=BASELINE_REASON,
                until=None,
                dismissed_by=actor[:254],
                dismissed_at=now,
            )
        db.add(dismissal)
        legacy_baselined += 1

    # 3. Initial confirmation grace for unscheduled owned assets
    grace_applied = confirmations.apply_initial_grace_bulk(db, company_id, actor, today=today)

    company.implementation_baselined_at = now
    summary = (
        f"Baselined Day-1 setup findings for {company.name}: "
        f"{inbox_baselined} inbox suggestions, {legacy_baselined} legacy suggestions, "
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
            "legacy_baselined": [0, legacy_baselined],
            "grace_applied": [0, grace_applied],
        },
    )
    db.flush()
    return {
        "inbox_baselined": inbox_baselined,
        "legacy_baselined": legacy_baselined,
        "grace_applied": grace_applied,
        "total_baselined": inbox_baselined + legacy_baselined,
    }


def readiness(db: Session, company_id: int, *, today: date | None = None, now: datetime | None = None) -> Readiness:
    """Compute the 4-step Go-Live Readiness Checklist for ``company_id``."""
    from app.collaboration.services import confirmations, suggestions as legacy_suggestions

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

    # Step 4: Historical Day-1 findings (exclude mirrored legacy rules from open_inbox to avoid double-counting)
    open_inbox = (
        db.scalar(
            select(func.count(Suggestion.id)).where(
                Suggestion.company_id == company_id,
                Suggestion.tier == "deterministic",
                Suggestion.rule_key.notin_(tuple(legacy_suggestions.CHECKS)),
                Suggestion.status.in_(("pending", "snoozed")),
            )
        )
        or 0
    )
    with access.unlimited(db):
        base_legacy = legacy_suggestions._all(
            db, today, now, legacy_suggestions.thresholds(db), None, identity=False, company_id=company_id
        )
    company_legacy = [item for item in base_legacy if item.company_id == company_id]
    legacy_suggestions._dismissals(db, company_legacy)
    open_legacy = sum(1 for item in company_legacy if not legacy_suggestions.is_dismissed(item, today))
    total_open = open_inbox + open_legacy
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
            f"({open_inbox:,} inbox, {open_legacy:,} register checks). Baseline them to start live operations cleanly."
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
