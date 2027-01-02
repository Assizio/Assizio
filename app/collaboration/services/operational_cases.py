"""Operational case transitions & authorised owner assignment (Wave 17, Item 15).

Every deterministic governance finding (except ``observed_connection``) uses this uniform case
workflow: assign/reassign/unassign (strictly restricted to active non-staff users authorised to
view and act on the finding's subject), investigate, verify-and-resolve (backed by the uniform
per-rule recheck engine with three-valued feed safety), reopen, and ticket updates.
The caller commits the case, history and audit together.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.collaboration.services import inbox_view, suggestion_actions as actions, suggestion_inbox, suggestion_rules
from app.collaboration.services.case_workflow import Case, Ticket
from app.models import (
    AccessLimit,
    AssetTag,
    CaseEvent,
    CustomRole,
    SignInAccount,
    Suggestion,
    TeamMember,
    User,
    today_utc,
    utcnow,
)
from app.platform.services import access, audit, entitlements, entity_hydrators, permissions

MAX_AUTHORISED_OWNERS = 300


def operational(row: Suggestion) -> bool:
    return row.tier == "deterministic" and row.rule_key != actions.OBSERVED_RULE


def state(row: Suggestion) -> str:
    if row.status == "pending" or (row.status == "snoozed" and row.snoozed_until and row.snoozed_until <= today_utc()):
        return "investigating" if row.investigating else "open"
    return "resolved" if row.status in {"accepted", "auto_resolved"} else row.status


def record(db: Session, row: Suggestion, actor: str, at: datetime, action: str, reason: str, ticket=None) -> None:
    row.case_revision += 1
    row.updated_at = at
    db.add(CaseEvent(suggestion_id=row.id, revision=row.case_revision, actor=actor, at=at,
                     action=action, state=state(row), owner_id=row.case_owner_id, reason=reason,
                     ticket=asdict(ticket) | {"at": ticket.at.isoformat()} if ticket else None))


def is_authorised_owner(db: Session, candidate: User | None, row: Suggestion) -> bool:
    """True only when ``candidate`` is an active non-staff user in ``row.company_id`` who may view AND act on ``row``."""
    if candidate is None or not getattr(candidate, "is_active", False):
        return False
    if candidate.company_id != row.company_id:
        return False
    role = getattr(candidate, "role", None)
    if role in (None, "staff", "viewer"):
        return False
    # Run under access.unlimited so the caller's session tag/work filter never skews candidate checks.
    with access.unlimited(db):
        if not inbox_view.visible(db, candidate, row):
            return False
        try:
            actions._may_change(db, candidate, row)
        except actions.SuggestionActionError:
            return False
    return True


def _company_candidate_users(db: Session, company_id: int) -> list[User]:
    """Active users with edit-capable sign-in roles (editor/admin/custom) in ``company_id``."""
    with access.unlimited(db):
        users = (
            db.execute(
                select(User)
                .join(SignInAccount, SignInAccount.person_id == User.id)
                .where(
                    User.company_id == company_id,
                    User.is_active.is_(True),
                    SignInAccount.role.in_(("editor", "admin", "custom")),
                )
                .order_by(User.display_name, User.email, User.id)
                .limit(MAX_AUTHORISED_OWNERS)
            )
            .scalars()
            .unique()
            .all()
        )
    return [u for u in users if getattr(u, "role", None) in ("editor", "admin", "custom")]


def _batch_user_limits(db: Session, users: list[User]) -> dict[int, frozenset[int] | None]:
    """Compute ``access.limit_for(db, u)`` for a list of users in 2 constant SQL queries (zero N+1)."""
    check_ids = [u.id for u in users if u.id is not None and not (u.role == "admin" and u.is_owner)]
    if not check_ids:
        return {u.id: None for u in users if u.id is not None}
    with access.unlimited(db):
        user_teams: dict[int, set[int]] = defaultdict(set)
        all_team_ids: set[int] = set()
        for uid, tid in db.execute(
            select(TeamMember.user_id, TeamMember.team_id).where(TeamMember.user_id.in_(check_ids))
        ).all():
            user_teams[int(uid)].add(int(tid))
            all_team_ids.add(int(tid))

        from sqlalchemy import or_

        direct_tags: dict[int, set[int]] = defaultdict(set)
        team_tags: dict[int, set[int]] = defaultdict(set)
        cond = (
            or_(AccessLimit.user_id.in_(check_ids), AccessLimit.team_id.in_(all_team_ids))
            if all_team_ids
            else AccessLimit.user_id.in_(check_ids)
        )
        rows = db.execute(select(AccessLimit.user_id, AccessLimit.team_id, AccessLimit.tag_id).where(cond)).all()
        for r_uid, r_tid, tag_id in rows:
            if r_uid is not None:
                direct_tags[int(r_uid)].add(int(tag_id))
            if r_tid is not None:
                team_tags[int(r_tid)].add(int(tag_id))

    limits: dict[int, frozenset[int] | None] = {}
    for u in users:
        if u.id is None or (u.role == "admin" and u.is_owner):
            limits[u.id] = None
            continue
        tags = set(direct_tags.get(u.id, ()))
        for tid in user_teams.get(u.id, ()):
            tags.update(team_tags.get(tid, ()))
        limits[u.id] = frozenset(tags) if tags else None
    return limits


def _batch_custom_roles(db: Session, users: list[User]) -> dict[int, permissions.Grants]:
    role_ids = sorted({int(u.custom_role_id) for u in users if u.role == "custom" and u.custom_role_id})
    if not role_ids:
        return {}
    with access.unlimited(db):
        roles = db.scalars(select(CustomRole).where(CustomRole.id.in_(role_ids))).all()
    return {int(r.id): permissions.clean(r.permissions) for r in roles}


def _can_area(user: User, area: str, level: str, custom_grants: dict[int, permissions.Grants]) -> bool:
    role = user.role
    if role in ("admin", "editor"):
        return True
    if role == "viewer":
        return level == "view"
    if role == "custom" and user.custom_role_id:
        grants = custom_grants.get(int(user.custom_role_id))
        return bool(grants and grants.can(area, level))
    return False


def exposure_owner_cases(db: Session, company_id: int, candidates: list[User],
                         rows: list[Suggestion]) -> dict[int, set[int]]:
    """Recheck live exposure access for a picker or bulk assignment, once per distinct access scope.

    Only company-shared asset queries can produce these cases. Within a company their access, as
    well as Identity access, depends on grants and tag limits after individual sign-in checks.
    """
    from app.register.services.entra_states import LEAVER_STATES

    if not candidates or not rows or not entitlements.active_can_write(entitlements.INTELLIGENCE):
        return {}
    with access.unlimited(db):
        pool = list(db.scalars(select(User).join(SignInAccount, SignInAccount.person_id == User.id)
                    .where(User.id.in_([u.id for u in candidates]), User.company_id == company_id,
                           User.is_active.is_(True), SignInAccount.role.in_(("admin", "editor", "custom")),
                           User.entra_account_state.is_(None) | User.entra_account_state.not_in(LEAVER_STATES))
                    .execution_options(populate_existing=True)))
        limits = _batch_user_limits(db, pool)
        by_scope: dict[tuple, set[int]] = {}
        result = {}
        for candidate in pool:
            key = (candidate.role, candidate.custom_role_id, candidate.is_owner, limits[candidate.id])
            if key not in by_scope:
                allowed: set[int] = set()
                for case in inbox_view._visible(db, candidate, rows):
                    try:
                        actions._may_change(db, candidate, case)
                    except actions.SuggestionActionError:
                        continue
                    allowed.add(case.id)
                by_scope[key] = allowed
            result[candidate.id] = by_scope[key]
    return result


def authorised_owners(db: Session, row: Suggestion, *, candidates: list[User] | None = None) -> list[tuple[int, str]]:
    """Active non-staff users in ``row.company_id`` authorised to view and act on ``row``."""
    module = suggestion_rules.source_module(row.rule_key, row.tier)
    if module and not entitlements.active_can_write(module):
        return []
    pool = candidates if candidates is not None else _company_candidate_users(db, row.company_id)
    pool = [u for u in pool if u.company_id == row.company_id and u.is_active and u.role in ("editor", "admin", "custom")]
    if not pool:
        return []

    if row.rule_key == actions.EXPOSURE_RULE:
        eligible = exposure_owner_cases(db, row.company_id, pool, [row])
        return [(u.id, u.display_name or u.email) for u in pool if row.id in eligible.get(u.id, set())]

    limits = _batch_user_limits(db, pool)
    custom_grants = _batch_custom_roles(db, pool)

    # Fetch asset tags for the finding's subject asset (and observed target if applicable) in 1 query.
    asset_ids: set[int] = set()
    if row.entity_type in ("asset", "certificate") and row.entity_id is not None:
        asset_ids.add(int(row.entity_id))
    obs_target = inbox_view.observed_target(row) if row.rule_key == actions.OBSERVED_RULE else None
    if obs_target is not None:
        asset_ids.add(int(obs_target))
    asset_tags: dict[int, set[int]] = defaultdict(set)
    if asset_ids:
        with access.unlimited(db):
            for aid, tid in db.execute(
                select(AssetTag.asset_id, AssetTag.tag_id).where(AssetTag.asset_id.in_(sorted(asset_ids)))
            ).all():
                asset_tags[int(aid)].add(int(tid))

    signals = set((row.evidence_json or {}).get("signal_keys") or [])
    is_identity = suggestion_rules.is_identity_rule(row.rule_key)
    needs_dpa = "dpa_missing" in signals
    area = entity_hydrators.ENTITY_AREAS.get(row.entity_type) if row.entity_type else ("assets" if not is_identity else None)

    out: list[tuple[int, str]] = []
    for candidate in pool:
        limit = limits.get(candidate.id)
        if limit == frozenset():
            continue
        # Tag-limit visibility check matching inbox_view._visible()
        if limit is not None:
            if row.entity_type not in ("asset", "certificate") or row.entity_id is None:
                continue
            if not (asset_tags.get(int(row.entity_id), set()) & limit):
                continue
            if obs_target is not None and not (asset_tags.get(int(obs_target), set()) & limit):
                continue
        # Area / identity edit & view permission check matching _may_change() + _visible()
        if is_identity:
            if not (
                entitlements.active_can_write(entitlements.INTELLIGENCE)
                and _can_area(candidate, "apps", "edit", custom_grants)
                and _can_area(candidate, "people", "view", custom_grants)
            ):
                continue
        else:
            if not (area and _can_area(candidate, area, "edit", custom_grants)):
                continue
            if needs_dpa and not _can_area(candidate, "suppliers", "edit", custom_grants):
                continue
        out.append((candidate.id, candidate.display_name or candidate.email))
    return out


def change(db: Session, user: User, suggestion_id: int, action: str, *, revision: int, reason: str,
           ticket=None, owner_id: int | None = None) -> Suggestion:
    row = actions._load(db, suggestion_id, [user.company_id])
    actions._check_visible(db, user, row)
    actions._may_change(db, user, row)
    module = suggestion_rules.source_module(row.rule_key, row.tier)
    if module and not entitlements.active_can_write(module):
        raise actions.SuggestionForbidden(f"{entitlements.MODULE_LABELS[module]} write access is required for this case.")
    if not operational(row) or action not in {"assign", "unassign", "investigate", "resolve", "reopen", "ticket", "ticket_failed"}:
        raise actions.SuggestionForbidden("Choose a supported case action.")
    if action in {"ticket", "ticket_failed"} and not permissions.may_send_records(db, user):
        raise actions.SuggestionForbidden("Service desk permission is required.")
    if action == "reopen":
        newer = db.scalar(select(Suggestion.id).where(
            Suggestion.company_id == row.company_id, Suggestion.fingerprint == row.fingerprint,
            Suggestion.id > row.id).limit(1))
        if newer:
            raise ValueError("Review the newer occurrence of this case.")

    target_owner_id: int | None = user.id
    if action == "assign":
        if owner_id is not None and owner_id != user.id:
            if not permissions.can(db, user, "people", "view"):
                raise actions.SuggestionForbidden("You can only assign this finding to yourself.")
            target_user = db.get(User, owner_id)
            if target_user is None or not is_authorised_owner(db, target_user, row):
                raise actions.SuggestionForbidden(
                    "That person cannot own this finding. Choose an active user authorised to access and act on it."
                )
            target_owner_id = target_user.id
        else:
            if not is_authorised_owner(db, user, row):
                raise actions.SuggestionForbidden("You cannot own this finding.")
            target_owner_id = user.id
    elif action == "unassign":
        target_owner_id = None

    history = db.scalars(select(CaseEvent).where(CaseEvent.suggestion_id == row.id)
                         .order_by(CaseEvent.revision.desc()))
    prev_raw = next((e.ticket for e in history if e.ticket), None)
    previous: Ticket | None = None
    if isinstance(prev_raw, dict):
        previous = Ticket(
            reference=str(prev_raw["reference"]),
            url=str(prev_raw["url"]),
            owner=str(prev_raw["owner"]),
            state=str(prev_raw["state"]),
            at=datetime.fromisoformat(str(prev_raw["at"])),
        )
    case = Case(state(row), row.case_owner_id, previous, row.snoozed_until, row.case_revision)
    now = utcnow()
    if action == "ticket" and ticket is not None and previous is not None and asdict(previous) == asdict(ticket):
        return row

    cleared = False
    if action == "resolve":
        # Validate optimistic lock, open state, and reason BEFORE running recheck or mutating row.
        if revision != case.revision:
            raise ValueError("This case has changed. Review it again.")
        if case.state in {"resolved", "dismissed"}:
            raise ValueError("Reopen the case first.")
        clean_reason = (reason or "").strip()
        if not clean_reason or len(clean_reason) > 300:
            raise ValueError("Record the operator and a reason of up to 300 characters.")
        recheck = suggestion_inbox.recheck_row(db, row, today=today_utc(), now=now)
        row.last_rechecked_at = now
        row.recheck_outcome = recheck.outcome
        row.evidence_completeness = recheck.completeness
        if recheck.outcome in ("kept_open_incomplete", "kept_open_stale"):
            ev = dict(row.evidence_json or {})
            ev["auto_close_blocked"] = recheck.completeness
            ev["feed_completeness_note"] = recheck.message
            row.evidence_json = ev
            row.updated_at = now
            raise ValueError(recheck.message)
        cleared = recheck.outcome == "cleared"

    changed, event = case.decide(
        action,
        actor=user.email,
        at=now,
        revision=revision,
        reason=reason,
        owner=target_owner_id,
        ticket=ticket,
        cleared=cleared,
    )
    if event is None:
        return row
    row.case_owner_id = changed.owner
    if action == "resolve":
        actions._close(row, "accepted", user.email, now)
        row.investigating = False
        ev = dict(row.evidence_json or {})
        ev.pop("auto_close_blocked", None)
        ev.pop("feed_completeness_note", None)
        ev["cleared_at"] = now.date().isoformat()
        row.evidence_json = ev
    elif action == "unassign":
        row.investigating = False
    elif action in {"reopen", "investigate"}:
        row.status, row.snoozed_until = "pending", None
        row.resolved_by = row.resolved_at = row.dismiss_reason = None
        row.investigating = action == "investigate"
    record(db, row, user.email, now, action, event.reason, ticket if action == "ticket" else None)
    audit.record(db, user.email, "update", "suggestion", row.id, f"Case {action}: {event.reason}",
                 changes={"revision": [revision, row.case_revision], "owner_id": [case.owner, row.case_owner_id]})
    db.flush()
    return row


def decorate(db: Session, user: User, rows: list[Suggestion], cards: list[dict], *,
             include_owner_choices: bool = False) -> None:
    if not rows:
        return
    grouped: dict[int, list[CaseEvent]] = {row.id: [] for row in rows}
    for event in db.scalars(select(CaseEvent).where(CaseEvent.suggestion_id.in_(grouped))
                            .order_by(CaseEvent.revision.desc())):
        grouped[event.suggestion_id].append(event)

    can_see_people = permissions.can(db, user, "people", "view")
    owners = {r.case_owner_id for r in rows if r.case_owner_id}
    labels: dict[int, str] = {}
    if owners:
        allowed_owner_ids = owners if can_see_people else (owners & {user.id})
        if allowed_owner_ids:
            for uid, display_name, email in db.execute(select(User.id, User.display_name, User.email).where(
                User.id.in_(allowed_owner_ids), User.company_id == user.company_id)).all():
                labels[uid] = display_name or email

    pool = _company_candidate_users(db, user.company_id) if (include_owner_choices and can_see_people) else None

    for row, card in zip(rows, cards):
        if not operational(row):
            continue
        history = grouped[row.id]
        try:
            actions._may_change(db, user, row)
            can_edit = True
        except actions.SuggestionActionError:
            can_edit = False
        owner_choices: list[tuple[int, str]] = []
        if include_owner_choices and can_edit:
            if can_see_people:
                owner_choices = authorised_owners(db, row, candidates=pool)
            elif is_authorised_owner(db, user, row):
                owner_choices = [(user.id, user.display_name or user.email)]
        card.update(
            case_state=state(row),
            revision=row.case_revision,
            history=history,
            can_edit=can_edit,
            owner_id=row.case_owner_id,
            owner=(labels.get(row.case_owner_id) if row.case_owner_id is not None else None)
            or ("Assigned" if row.case_owner_id else "Unassigned"),
            owner_choices=owner_choices,
            ticket=next((e.ticket for e in history if e.ticket), None),
        )
