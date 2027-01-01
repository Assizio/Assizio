"""Owner confirmation (2.9.0, FINAL): frequency, due dates, who may confirm, My assets, the report.

Rules (26 and 27 Nov 2026; smaller points are design calls in docs/OWNER-CONFIRMATION-SPEC.md):
- An asset needs confirming when it is active (not in constants.INACTIVE_STAGES) and has an owner:
  a person (owner_id) or a team (owner_group, matched to a Team by name, ignoring case and spaces).
- How often: the asset's own confirm_every_months, else its category's, else the organisation's
  default (12 months on a new installation). 1 to 60 months.
- Confirming sets last_reviewed to today and next_review to today plus that many months, and adds an
  AssetConfirmation row. An asset is due when next_review is empty or today or earlier, and due soon
  within DUE_SOON_DAYS. A frequency change recalculates next_review in one SQL update only for assets
  inheriting that frequency whose next_review is blank or still equals the old calculated date (#118).
- Who may confirm: the person who owns it and every member of the owning team, recorded as kind
  "owner"; an editor or admin who is not an owner, recorded as "editor". Nobody else, and nobody
  for an inactive asset. Deactivated accounts cannot sign in, so cannot confirm.
- When the organisation turns on "a recent connector sighting counts as confirmation", the scheduled
  command (app.cli owner-confirmations) confirms each due asset that a connector sees (the 2.7.0
  rule in app/connectors/services/sightings.py), recorded as kind "automatic" with the tool's name, apart from
  people's. It never runs over an asset that is not due. One run at a time (advisory lock).
- No email in this release: due confirmations show on My assets. Missed confirmations as an email
  alert belong to the later email alerts digest.
Functions flush and never commit; the caller commits.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import batched
from typing import Any

from sqlalchemy import ColumnElement, Date, case, func, or_, select, text, update
from sqlalchemy.orm import Session, selectinload

from app import constants
from app.models import AppSetting, Asset, AssetConfirmation, Category, Team, TeamMember, User, utcnow
from app.platform.services import app_settings, audit, companies, webhook_events
from app.platform.services.form_errors import FieldError
from app.connectors.services import sightings
from app.models import today_utc

SETTINGS_KEY = "owner_confirmation"
LAST_RUN_KEY = "owner_confirmation.last_run"
DEFAULT_MONTHS = 12
MAX_MONTHS = 60
DEFAULT_INITIAL_GRACE_DAYS = 30
MAX_INITIAL_GRACE_DAYS = 365
DUE_SOON_DAYS = 30
from app.platform.services.lock_ids import CONFIRMATIONS_LOCK_ID as ADVISORY_LOCK_ID  # noqa: E402  (registry, #411)
BATCH = 500

KIND_OWNER = "owner"
KIND_EDITOR = "editor"
KIND_AUTOMATIC = "automatic"
KIND_LABELS = {KIND_OWNER: "Owner", KIND_EDITOR: "Editor, not the owner", KIND_AUTOMATIC: "Automatic (seen by a tool)"}

STATUS_CONFIRMED = "confirmed"
STATUS_DUE_SOON = "due_soon"
STATUS_DUE = "due"
STATUS_LABELS = {STATUS_CONFIRMED: "Confirmed", STATUS_DUE_SOON: "Due soon", STATUS_DUE: "Due"}

# #127: automatic confirmations skip inactive stages plus assets out for repair or pending disposal.
AUTO_CONFIRM_SKIP_STAGES = (*constants.INACTIVE_STAGES, "in_repair", "pending_disposal")


class ConfirmationError(Exception):
    """A confirmation that is not allowed; the message is safe to show."""


# ------------------------------------------------------------------ settings and frequency
@dataclass(frozen=True)
class Config:
    default_months: int = DEFAULT_MONTHS
    sightings_count: bool = False
    initial_grace_days: int = DEFAULT_INITIAL_GRACE_DAYS


def load(db: Session) -> Config:
    raw = app_settings.get(db, SETTINGS_KEY, {}) or {}
    if not isinstance(raw, dict):
        return Config()
    months = raw.get("default_months")
    months = months if isinstance(months, int) and not isinstance(months, bool) and 1 <= months <= MAX_MONTHS \
        else DEFAULT_MONTHS
    grace = raw.get("initial_grace_days")
    grace = grace if isinstance(grace, int) and not isinstance(grace, bool) and 0 <= grace <= MAX_INITIAL_GRACE_DAYS \
        else DEFAULT_INITIAL_GRACE_DAYS
    return Config(default_months=months, sightings_count=raw.get("sightings_count") is True, initial_grace_days=grace)


def parse_grace_days(value: Any, label: str = "Initial grace for newly owned assets (days)") -> tuple[int | None, str | None]:
    """(days, None) for 0..MAX_INITIAL_GRACE_DAYS, or (None, problem)."""
    text_value = str(value if value is not None else "").strip()
    if not text_value:
        return DEFAULT_INITIAL_GRACE_DAYS, None
    if text_value.isascii() and text_value.isdigit() and len(text_value) <= 6 and 0 <= int(text_value) <= MAX_INITIAL_GRACE_DAYS:
        return int(text_value), None
    return None, f"{label} must be a whole number of days from 0 to {MAX_INITIAL_GRACE_DAYS}."


def parse_months(value: Any, label: str = "Confirm every (months)", allow_blank: bool = True) -> tuple[int | None, str | None]:
    """(months, None), (None, None) for a blank value when allowed, or (None, problem)."""
    text_value = str(value if value is not None else "").strip()
    if not text_value:
        return None, (None if allow_blank else f"{label} is required.")
    if text_value.isascii() and text_value.isdigit() and len(text_value) <= 6 and 1 <= int(text_value) <= MAX_MONTHS:
        return int(text_value), None
    return None, f"{label} must be a whole number of months from 1 to {MAX_MONTHS}."


def save(db: Session, form: dict[str, Any], actor: str) -> list[str]:
    """Store the organisation's settings (form keys default_months, sightings_count, initial_grace_days).
    Recalculates due dates only when default_months changes, preserving manually overridden next_review dates (#118)."""
    errors: list[str] = []
    months, problem = parse_months(form.get("default_months"), "Default frequency (months)", allow_blank=False)
    if problem:
        errors.append(FieldError(problem, "default_months"))
    current = load(db)
    grace = current.initial_grace_days
    if "initial_grace_days" in form:
        parsed_grace, grace_problem = parse_grace_days(form.get("initial_grace_days"))
        if grace_problem:
            errors.append(FieldError(grace_problem, "initial_grace_days"))
        elif parsed_grace is not None:
            grace = parsed_grace
    if errors:
        return errors
    assert months is not None
    counts = str(form.get("sightings_count") or "").strip().lower() in {"1", "on", "true", "yes"}
    old_default = current.default_months
    if app_settings.set(
        db,
        SETTINGS_KEY,
        {"default_months": months, "sightings_count": counts, "initial_grace_days": grace},
        actor,
        "Changed the owner confirmation settings",
    ):
        if months != old_default:
            overridden = tuple(k for k, v in category_months(db).items() if v is not None)
            _recalculate_scope(db, old_months=old_default, new_months=months, actor=actor,
                               exclude_categories=overridden)
    return []


def apply_initial_grace(db: Session, asset: Asset, today: date | None = None) -> bool:
    """Give a newly owned active asset with a blank next_review the configured initial grace window (#697).

    Prevents bulk-assigned or newly owned rollout assets from immediately showing as overdue on Day 1.
    Returns True when ``asset.next_review`` was populated.
    """
    if asset.next_review is not None or asset.last_reviewed is not None:
        return False
    if asset.lifecycle_stage in constants.INACTIVE_STAGES:
        return False
    if asset.owner_id is None and not (asset.owner_group or "").strip():
        return False
    grace_days = load(db).initial_grace_days
    if grace_days <= 0:
        return False
    asset.next_review = (today or today_utc()) + timedelta(days=grace_days)
    return True


def _update_review_dates(db: Session, due: date | ColumnElement[date], *conditions: ColumnElement[bool]) -> int:
    """Lock the previous dates in the same statement so even PostgreSQL 17 can return them."""
    previous = (select(Asset.id, Asset.next_review).where(*conditions)
                .order_by(Asset.id).with_for_update().cte("previous"))
    rows = db.execute(
        update(Asset)
        .where(Asset.id == previous.c.id)
        .values(next_review=due)
        .returning(Asset.company_id, Asset.id, previous.c.next_review)
        .execution_options(synchronize_session="fetch")
    )
    updated = 0
    for batch in batched(rows, BATCH):
        updated += len(batch)
        webhook_events.asset_edits(db, "next_review", [(company, aid, old) for company, aid, old in batch])
    return updated


def apply_initial_grace_bulk(db: Session, company_id: int, actor: str, today: date | None = None) -> int:
    """Apply the initial confirmation grace window to all active owned assets in ``company_id`` with blank
    ``next_review`` and ``last_reviewed`` in one SQL statement (#697). Returns the updated row count. Flushes."""
    grace_days = load(db).initial_grace_days
    if grace_days <= 0:
        return 0
    due_date = (today or today_utc()) + timedelta(days=grace_days)
    updated = _update_review_dates(
        db, due_date,
        Asset.company_id == company_id,
        Asset.merged_into_asset_id.is_(None),
        needs_confirmation_clause(),
        Asset.next_review.is_(None),
        Asset.last_reviewed.is_(None),
    )
    if updated:
        audit.record(
            db,
            actor,
            "update",
            "asset",
            None,
            f"Applied {grace_days}-day initial confirmation grace to {updated} owned assets"[:500],
        )
        db.flush()
    return updated


def set_category_months(db: Session, category: Category, value: Any, actor: str) -> list[str]:
    """Set (or clear, with a blank value) a category's frequency, audited; recalculates affected due dates (#118)."""
    months, problem = parse_months(value)
    if problem:
        return [problem]
    if category.confirm_every_months != months:
        old = category.confirm_every_months
        default_months = load(db).default_months
        old_effective = old or default_months
        new_effective = months or default_months
        category.confirm_every_months = months
        audit.record(db, actor, "update", "category", None, f"Changed how often {category.label} assets are confirmed",
                     {"confirm_every_months": [old, months]})
        db.flush()
        _recalculate_scope(db, old_months=old_effective, new_months=new_effective, actor=actor, category=category.key)
    return []


def add_months(day: date, months: int) -> date:
    """``day`` plus whole months, on the last day of the month when that day does not exist (31 Jan + 1)."""
    total = day.month - 1 + months
    year, month = day.year + total // 12, total % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def category_months(db: Session) -> dict[str, int | None]:
    return {key: months for key, months in db.query(Category.key, Category.confirm_every_months).all()}


def months_for(asset: Asset, by_category: dict[str, int | None], config: Config) -> int:
    """The asset's own frequency, else its category's, else the organisation's."""
    return asset.confirm_every_months or by_category.get(asset.category) or config.default_months


def _sql_add_months(column: Any, months: int) -> Any:
    """PostgreSQL date arithmetic matching add_months() (clamps to month-end on short months)."""
    return func.cast(column + func.make_interval(0, months), Date)


def _recalculate_scope(
    db: Session,
    *,
    old_months: int,
    new_months: int,
    actor: str | None = None,
    category: str | None = None,
    exclude_categories: tuple[str, ...] = (),
) -> int:
    """Update next_review in one SQL statement for assets inheriting the changed frequency whose next_review
    is blank or still matches the previous calculated date (preserving manual overrides, #118)."""
    if old_months == new_months:
        return 0
    old_due = _sql_add_months(Asset.last_reviewed, old_months)
    new_due = _sql_add_months(Asset.last_reviewed, new_months)
    conditions = [
        Asset.last_reviewed.is_not(None),
        Asset.confirm_every_months.is_(None),
        or_(Asset.next_review.is_(None), Asset.next_review == old_due),
    ]
    if category is not None:
        conditions.append(Asset.category == category)
    elif exclude_categories:
        conditions.append(Asset.category.not_in(exclude_categories))
    moved = _update_review_dates(db, new_due, *conditions)
    if moved and actor:
        scope_label = f" in {category}" if category else ""
        audit.record(
            db,
            actor,
            "update",
            "asset",
            None,
            f"Recalculated next review date for {moved} asset{'s' if moved != 1 else ''}{scope_label} "
            f"({old_months} to {new_months} months)",
            {"confirm_every_months": [old_months, new_months]},
        )
    db.flush()
    return moved


def recalculate(db: Session) -> int:
    """Move next_review to last_reviewed plus the current frequency for every confirmed asset in batched SQL. Flushes."""
    config, by_category = load(db), category_months(db)
    cat_cases = [(Asset.category == key, months) for key, months in by_category.items() if months is not None]
    cat_default = case(*cat_cases, else_=config.default_months) if cat_cases else config.default_months
    effective = func.coalesce(Asset.confirm_every_months, cat_default)
    new_due = func.cast(Asset.last_reviewed + func.make_interval(0, effective), Date)
    moved = _update_review_dates(
        db, new_due,
        Asset.last_reviewed.is_not(None),
        or_(Asset.next_review.is_(None), Asset.next_review != new_due),
    )
    db.flush()
    return moved


def status(asset: Asset, today: date | None = None) -> str:
    today = today or today_utc()
    if asset.next_review is None or asset.next_review <= today:
        return STATUS_DUE
    if asset.next_review <= today + timedelta(days=DUE_SOON_DAYS):
        return STATUS_DUE_SOON
    return STATUS_CONFIRMED


# ------------------------------------------------------------------ ownership
def _group_key():
    return func.lower(func.btrim(Asset.owner_group))


def needs_confirmation_clause():
    """Active assets with a person or a team as owner."""
    return (Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES)
            & or_(Asset.owner_id.isnot(None), func.coalesce(func.btrim(Asset.owner_group), "") != ""))


def team_of(db: Session, asset: Asset) -> Team | None:
    key = (asset.owner_group or "").strip().lower()
    return db.query(Team).filter(Team.name_key == key).one_or_none() if key else None


def user_teams(db: Session, user: User) -> list[Team]:
    return (db.query(Team).join(TeamMember, TeamMember.team_id == Team.id)
            .filter(TeamMember.user_id == user.id).order_by(Team.name).all())


def owner_role(db: Session, asset: Asset, user: User) -> tuple[str, Team | None] | None:
    """(KIND_OWNER, team or None) when ``user`` owns the asset, (KIND_EDITOR, None) for another editor, else None.
    Named person owner takes precedence over team owner (#128); team is fallback only when owner_id is None.
    Nobody has a role on another company's asset, whichever team owns it (#1008)."""
    if not user.is_active or not companies.in_reach(db, user, asset.company_id):
        return None
    if asset.owner_id is not None:
        if asset.owner_id == user.id:
            return KIND_OWNER, None
    else:
        team = team_of(db, asset)
        if team is not None and db.query(TeamMember.id).filter(TeamMember.team_id == team.id,
                                                              TeamMember.user_id == user.id).first():
            return KIND_OWNER, team
    from app.platform.services.permissions import can

    if can(db, user, "assets", "edit"):  # 2.47.0: custom roles too (app/platform/services/permissions.py)
        return KIND_EDITOR, None
    return None


def _record(db: Session, asset: Asset, kind: str, actor: str, user: User | None, team: Team | None,
            tool: str | None, today: date, now: datetime, config: Config, by_category: dict) -> AssetConfirmation:
    asset.last_reviewed = today
    asset.next_review = add_months(today, months_for(asset, by_category, config))
    row = AssetConfirmation(asset_id=asset.id, confirmed_at=now, kind=kind, actor=actor[:254],
                            user_id=user.id if user else None, team_id=team.id if team else None, tool=tool)
    db.add(row)
    return row


def confirm(db: Session, asset: Asset, user: User, today: date | None = None, now: datetime | None = None) -> AssetConfirmation:
    """Record that ``user`` confirmed the asset. Raises ConfirmationError when not allowed. Audited; flushes."""
    if asset.lifecycle_stage in constants.INACTIVE_STAGES:
        raise ConfirmationError(f"{asset.asset_tag} is {asset.lifecycle_stage.replace('_', ' ')}, so it is not confirmed.")
    role = owner_role(db, asset, user)
    if role is None:
        raise ConfirmationError("Only the asset's owner, a member of its team, or an editor can confirm it.")
    kind, team = role
    today, now = today or today_utc(), now or utcnow()
    row = _record(db, asset, kind, user.email, user, team, None, today, now, load(db), category_months(db))
    assert asset.next_review is not None
    summary = f"Confirmed {asset.asset_tag} is still held" + (f" (for {team.name})" if team else "") \
        + ("" if kind == KIND_OWNER else " (editor, not the owner)")
    audit.record(db, user.email, "review", "asset", asset.id, summary[:500],
                 {"next_review": [None, asset.next_review.isoformat()]})
    db.flush()
    return row


# ------------------------------------------------------------------ My assets
@dataclass(frozen=True)
class MyAsset:
    asset: Asset
    status: str
    team: Team | None   # the team it is owned through, or None when owned personally
    months: int


def my_assets(db: Session, user: User, today: date | None = None, *, ids=None) -> list[MyAsset]:
    """The active assets ``user`` owns, personally or through a team: due first, then by tag. Three statements."""
    today = today or today_utc()
    teams = user_teams(db, user)
    by_key = {team.name_key: team for team in teams}
    clauses = [Asset.owner_id == user.id]
    if by_key:
        # #128: named person owner takes precedence over team owner; team matches only when no person is set.
        clauses.append((Asset.owner_id.is_(None)) & _group_key().in_(list(by_key)))
    assets = (db.query(Asset).filter(Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES), or_(*clauses))
              .filter(Asset.company_id == user.company_id, Asset.id.in_(ids) if ids is not None else True)
              .order_by(Asset.asset_tag).all())
    config, by_category = load(db), category_months(db)
    rows = []
    for asset in assets:
        team = None if asset.owner_id == user.id else by_key.get((asset.owner_group or "").strip().lower())
        rows.append(MyAsset(asset, status(asset, today), team, months_for(asset, by_category, config)))
    order = {STATUS_DUE: 0, STATUS_DUE_SOON: 1, STATUS_CONFIRMED: 2}
    return sorted(rows, key=lambda r: (order[r.status], r.asset.asset_tag))


def confirm_all_due(db: Session, user: User, today: date | None = None, now: datetime | None = None) -> int:
    """Confirm every asset on ``user``'s My assets that is due or due soon. Returns how many. Flushes."""
    today, now = today or today_utc(), now or utcnow()
    config, by_category = load(db), category_months(db)
    count = 0
    for row in my_assets(db, user, today):
        if row.status == STATUS_CONFIRMED:
            continue
        _record(db, row.asset, KIND_OWNER, user.email, user, row.team, None, today, now, config, by_category)
        count += 1
    if count:
        audit.record(db, user.email, "review", "asset", None, f"Confirmed {count} assets are still held (My items)")
    db.flush()
    return count


# ------------------------------------------------------------------ automatic confirmations
@dataclass
class AutoResult:
    ok: bool
    message: str
    confirmed: int = 0


def run_automatic(db: Session, actor: str = "owner-confirmations", today: date | None = None,
                  now: datetime | None = None) -> AutoResult:
    """Confirm due assets a connector sees, when the organisation counts that. One run at a time. Flushes."""
    today, now = today or today_utc(), now or utcnow()
    if not db.execute(text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": ADVISORY_LOCK_ID}).scalar():
        return AutoResult(True, "Another owner confirmation run is in progress; nothing done.")
    config = load(db)
    if not config.sightings_count:
        result = AutoResult(True, "Connector sightings do not count as confirmation; nothing done.")
    else:
        by_category = category_months(db)
        due_ids = [i for (i,) in db.query(Asset.id).filter(
            needs_confirmation_clause(),
            Asset.lifecycle_stage.not_in(AUTO_CONFIRM_SKIP_STAGES),
            or_(Asset.next_review.is_(None), Asset.next_review <= today),
        ).order_by(Asset.id).all()]
        count = 0
        for start in range(0, len(due_ids), BATCH):
            batch = due_ids[start:start + BATCH]
            active_kinds = sightings.active_kinds_for_assets(db, batch, now)
            assets = {a.id: a for a in db.query(Asset).filter(Asset.id.in_(batch)).all()}
            for asset_id in batch:
                kinds = active_kinds.get(asset_id, [])
                if kinds:
                    _record(db, assets[asset_id], KIND_AUTOMATIC, actor, None, None, kinds[0], today, now, config,
                            by_category)
                    count += 1
        if count:
            audit.record(db, actor, "review", "asset", None,
                         f"Automatically confirmed {count} assets that a connector saw recently")
        result = AutoResult(True, f"{count} assets confirmed automatically ({len(due_ids)} were due).", count)
    row = db.get(AppSetting, LAST_RUN_KEY) or AppSetting(key=LAST_RUN_KEY)
    row.value = {"at": now.isoformat(timespec="seconds"), "ok": result.ok, "message": result.message,
                 "confirmed": result.confirmed}
    row.updated_at, row.updated_by = now, actor[:254]
    db.add(row)
    db.flush()
    return result


def last_run(db: Session) -> dict | None:
    value = app_settings.get(db, LAST_RUN_KEY)
    return value if isinstance(value, dict) else None


# ------------------------------------------------------------------ the report
@dataclass(frozen=True)
class ReportRow:
    asset: Asset
    owner_label: str
    owner_kind: str            # "person" or "team"
    team_members: int | None   # for a team: how many members it has (0: nobody can confirm)
    status: str
    last: AssetConfirmation | None


@dataclass(frozen=True)
class OwnerSummary:
    label: str
    kind: str
    total: int
    due: int
    by_people: int      # confirmations by people (owner or editor) still in date
    automatic: int      # automatic confirmations still in date


def latest_confirmations(db: Session, asset_ids: list[int]) -> dict[int, AssetConfirmation]:
    """The newest confirmation per asset, in one statement."""
    if not asset_ids:
        return {}
    rows = (db.query(AssetConfirmation).filter(AssetConfirmation.asset_id.in_(asset_ids))
            .distinct(AssetConfirmation.asset_id)
            .order_by(AssetConfirmation.asset_id, AssetConfirmation.confirmed_at.desc(), AssetConfirmation.id.desc())
            .all())
    return {row.asset_id: row for row in rows}


REPORT_PAGE = 50


def report_page(db, today, status_filter="", *, page=None, owners_page=None, scope=None, summary=True, clause=True):
    """Page assets and owner totals separately. The status tabs always cover the full visible scope."""
    state = case((or_(Asset.next_review.is_(None), Asset.next_review <= today), STATUS_DUE),
                 (Asset.next_review <= today + timedelta(days=DUE_SOON_DAYS), STATUS_DUE_SOON),
                 else_=STATUS_CONFIRMED)
    base = db.query(Asset).filter(needs_confirmation_clause())
    if scope is not None:
        base = scope.restrict("asset", base)
    base = base.filter(clause)
    totals = dict(base.with_entities(state, func.count()).group_by(state).all()) if summary else {}
    filtered = base.filter(state == status_filter) if status_filter in STATUS_LABELS else base
    query = filtered.options(selectinload(Asset.owner)).order_by(Asset.asset_tag, Asset.id)
    if page:
        query = query.offset((page - 1) * REPORT_PAGE).limit(REPORT_PAGE)
    assets = query.all()
    latest = latest_confirmations(db, [a.id for a in assets])
    keys = {(a.owner_group or "").strip().lower() for a in assets if a.owner_id is None}
    teams = {key: (name, members) for key, name, members in (
        db.query(Team.name_key, Team.name, func.count(User.id))
        .outerjoin(TeamMember, TeamMember.team_id == Team.id)
        .outerjoin(User, (User.id == TeamMember.user_id) & User.is_active.is_(True))
        .filter(Team.name_key.in_(keys)).group_by(Team.id))} if keys else {}
    rows = []
    for asset in assets:
        if asset.owner:
            label, kind, members = asset.owner.display_name or asset.owner.email, "person", None
        else:
            kind = "team"
            raw = (asset.owner_group or "").strip()
            label, members = teams.get(raw.lower(), (raw, 0))
        rows.append(ReportRow(asset, label, kind, members, status(asset, today), latest.get(asset.id)))
    if not summary:
        return rows, [], {}, False

    last = (db.query(AssetConfirmation.asset_id, AssetConfirmation.kind)
            .filter(AssetConfirmation.asset_id.in_(base.with_entities(Asset.id).statement))
            .distinct(AssetConfirmation.asset_id)
            .order_by(AssetConfirmation.asset_id, AssetConfirmation.confirmed_at.desc(), AssetConfirmation.id.desc())
            .subquery())
    ident = case((Asset.owner_id.is_(None), _group_key()))
    label = func.coalesce(func.nullif(User.display_name, ""), User.email, Team.name, func.btrim(Asset.owner_group))
    due = func.count().filter(state == STATUS_DUE)
    grouped = (base.outerjoin(User, User.id == Asset.owner_id)
               .outerjoin(Team, (Asset.owner_id.is_(None)) & (Team.name_key == _group_key()))
               .outerjoin(last, last.c.asset_id == Asset.id)
               .with_entities(Asset.owner_id, ident, func.min(label), func.count(), due,
                              func.count().filter(state != STATUS_DUE, last.c.kind != KIND_AUTOMATIC),
                              func.count().filter(state != STATUS_DUE, last.c.kind == KIND_AUTOMATIC))
               .group_by(Asset.owner_id, ident)
               .order_by(due.desc(), func.lower(func.min(label)), Asset.owner_id, ident))
    if scope is not None and not scope.allows("person"):
        grouped = grouped.filter(Asset.owner_id.is_(None))
    if owners_page:
        grouped = grouped.offset((owners_page - 1) * REPORT_PAGE).limit(REPORT_PAGE + 1)
    owners = [OwnerSummary(name, "person" if owner else "team", *values)
              for owner, _, name, *values in grouped]
    return rows, owners[:REPORT_PAGE] if owners_page else owners, totals, len(owners) > REPORT_PAGE


def report(db: Session, today: date | None = None, status_filter: str = "") -> tuple[list[ReportRow], list[OwnerSummary]]:
    rows, owners, _, _ = report_page(db, today or today_utc(), status_filter)
    return rows, owners


def history(db: Session, asset_id: int, limit: int = 50) -> list[AssetConfirmation]:
    """The asset's confirmations, newest first."""
    return (db.query(AssetConfirmation).filter(AssetConfirmation.asset_id == asset_id)
            .order_by(AssetConfirmation.confirmed_at.desc(), AssetConfirmation.id.desc()).limit(limit).all())

