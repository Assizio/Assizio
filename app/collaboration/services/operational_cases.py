"""Operational case transitions. The caller commits the case, history and audit together."""
from dataclasses import asdict
from datetime import datetime

from sqlalchemy import select

from app.collaboration.services import suggestion_actions as actions, suggestion_rules, suggestions
from app.collaboration.services.case_workflow import Case, Ticket
from app.models import CaseEvent, Suggestion, User, today_utc, utcnow
from app.platform.services import audit, entitlements, permissions


def operational(row):
    return (row.tier == "deterministic" and row.rule_key not in suggestions.CHECKS
            and row.rule_key != actions.OBSERVED_RULE)


def state(row):
    if row.status == "pending" or (row.status == "snoozed" and row.snoozed_until and row.snoozed_until <= today_utc()):
        return "investigating" if row.investigating else "open"
    return "resolved" if row.status in {"accepted", "auto_resolved"} else row.status


def record(db, row, actor, at, action, reason, ticket=None):
    row.case_revision += 1
    row.updated_at = at
    db.add(CaseEvent(suggestion_id=row.id, revision=row.case_revision, actor=actor, at=at,
                     action=action, state=state(row), owner_id=row.case_owner_id, reason=reason,
                     ticket=asdict(ticket) | {"at": ticket.at.isoformat()} if ticket else None))


def _cleared(db, row, now):
    # Only re-evaluate an authoritative local rule. An unavailable or incomplete feed cannot prove clearance.
    from app.collaboration.services import lifecycle_checks
    from app.platform.services import modules

    required = {"repair_overdue": "repairs", "loan_due": "checkouts",
                "loan_overdue": "checkouts", "stock_below_minimum": "stockrooms"}
    if row.rule_key in required and not modules.enabled(db, required[row.rule_key]):
        return False
    rule = next((r for r in lifecycle_checks.RULES if r.key == row.rule_key), None)
    if rule is None:
        return False
    current = rule.evaluate(suggestion_rules.Run(db, today_utc(), now), row.company_id)
    return not any(c.fingerprint == row.fingerprint for c in current)


def change(db, user, suggestion_id, action, *, revision, reason, ticket=None):
    row = actions._load(db, suggestion_id, [user.company_id])
    actions._check_visible(db, user, row)
    actions._may_change(db, user, row)
    module = suggestion_rules.source_module(row.rule_key, row.tier)
    if module and not entitlements.active_can_write(module):
        raise actions.SuggestionForbidden(f"{entitlements.MODULE_LABELS[module]} write access is required for this case.")
    if not operational(row) or action not in {"assign", "investigate", "resolve", "reopen", "ticket", "ticket_failed"}:
        raise actions.SuggestionForbidden("Choose a supported case action.")
    if action in {"ticket", "ticket_failed"} and not permissions.may_send_records(db, user):
        raise actions.SuggestionForbidden("Service desk permission is required.")
    if action == "reopen":
        newer = db.scalar(select(Suggestion.id).where(
            Suggestion.company_id == row.company_id, Suggestion.fingerprint == row.fingerprint,
            Suggestion.id > row.id).limit(1))
        if newer:
            raise ValueError("Review the newer occurrence of this case.")
    history = db.scalars(select(CaseEvent).where(CaseEvent.suggestion_id == row.id)
                         .order_by(CaseEvent.revision.desc()))
    previous = next((e.ticket for e in history if e.ticket), None)
    if previous:
        previous = Ticket(**(previous | {"at": datetime.fromisoformat(previous["at"])}))
    case = Case(state(row), row.case_owner_id, previous, row.snoozed_until, row.case_revision)
    now = utcnow()
    if action == "ticket" and ticket is not None and previous and asdict(previous) == asdict(ticket):
        return row
    changed, event = case.decide(action, actor=user.email, at=now, revision=revision, reason=reason,
                                 owner=user.id, ticket=ticket, cleared=action == "resolve" and _cleared(db, row, now))
    if event is None:
        return row
    row.case_owner_id = changed.owner
    if action == "resolve":
        actions._close(row, "accepted", user.email, now)
        row.investigating = False
        row.evidence_json = {**(row.evidence_json or {}), "cleared_at": now.date().isoformat()}
    elif action in {"reopen", "investigate"}:
        row.status, row.snoozed_until = "pending", None
        row.resolved_by = row.resolved_at = row.dismiss_reason = None
        row.investigating = action == "investigate"
    record(db, row, user.email, now, action, event.reason, ticket if action == "ticket" else None)
    audit.record(db, user.email, "update", "suggestion", row.id, f"Case {action}: {event.reason}",
                 changes={"revision": [revision, row.case_revision]})
    db.flush()
    return row


def decorate(db, user, rows, cards):
    if not rows:
        return
    grouped = {row.id: [] for row in rows}
    for event in db.scalars(select(CaseEvent).where(CaseEvent.suggestion_id.in_(grouped))
                            .order_by(CaseEvent.revision.desc())):
        grouped[event.suggestion_id].append(event)
    owners = {r.case_owner_id for r in rows if r.case_owner_id}
    labels = dict(db.execute(select(User.id, User.display_name).where(
        User.id.in_(owners), User.company_id == user.company_id)).all()) if owners else {}
    for row, card in zip(rows, cards):
        if not operational(row):
            continue
        history = grouped[row.id]
        try:
            actions._may_change(db, user, row)
            can_edit = True
        except actions.SuggestionActionError:
            can_edit = False
        card.update(case_state=state(row), revision=row.case_revision, history=history, can_edit=can_edit,
                    owner=labels.get(row.case_owner_id) or ("Assigned" if row.case_owner_id else "Unassigned"),
                    ticket=next((e.ticket for e in history if e.ticket), None))
