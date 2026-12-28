"""Directed relationship decisions, independent of connector ledger ownership."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, tuple_

from app.models import Company, EntityLink, RelationshipDecision, Suggestion, utcnow


@dataclass(frozen=True)
class Decision:
    company_id: int
    client_id: int
    server_id: int
    state: str
    evidence_ids: tuple[str, ...]
    revision: int
    manual: bool = False
    threshold: int = 5
    window: int = 14


@dataclass(frozen=True)
class Outcome:
    state: str
    effect: str


def _eligible(decision, rows, today):
    start = today - timedelta(days=decision.window - 1)
    return {r.evidence_id: r.day for r in rows
            if r.company_id == decision.company_id and r.client_id == decision.client_id
            and r.server_id == decision.server_id and not r.staged and start <= r.day <= today}


def evaluate_withdrawal(decision, before, after, *, today, reopen=False):
    """Only original, qualifying evidence can sustain a confirmed direction."""
    state = decision.state
    if state in {"dismissed", "excluded", "withdrawn", "cancelled"}:
        return Outcome(state, "unchanged")
    if decision.manual or state == "manual":
        return Outcome(state, "protected_manual")
    surviving = _eligible(decision, after, today)
    if state in {"pending", "snoozed"}:
        if len(set(surviving.values())) < decision.threshold:
            return Outcome("cancelled", "cancelled_suggestions")
        return Outcome(state, "unchanged")
    if state != "accepted":
        return Outcome(state, "unchanged")
    basis = set(decision.evidence_ids)
    removed = {r.evidence_id for r in before} - {r.evidence_id for r in after}
    if reopen and basis.intersection(removed):
        return Outcome("needs_review", "needs_review")
    if not surviving:
        return Outcome("withdrawn", "withdrawn_links")
    days = {day for key, day in surviving.items() if key in basis}
    if len(days) >= decision.threshold:
        return Outcome("accepted", "retained_links")
    return Outcome("needs_review", "needs_review")


def review(decision, snapshot, *, today, revision):
    """Run on the locked, authorised pair. Bind the decision to this exact evidence set."""
    if (decision.state not in {"pending", "needs_review"} or decision.client_id == decision.server_id
            or snapshot.excluded or not snapshot.fresh or not revision or revision != snapshot.revision
            or snapshot.threshold != decision.threshold or snapshot.window != decision.window
            or not 1 <= decision.threshold <= decision.window):
        raise ValueError("The evidence or decision has changed. Review the direction again.")
    eligible = _eligible(decision, snapshot.contributions, today)
    if len(set(eligible.values())) < decision.threshold:
        raise ValueError("Too few recent observation days support this direction.")
    return tuple(sorted(eligible))


def _edges(company_id, pairs):
    return select(EntityLink).where(
        EntityLink.company_id == company_id, EntityLink.relationship_type == "depends_on",
        EntityLink.source_type == "asset", EntityLink.target_type == "asset",
        tuple_(EntityLink.source_id, EntityLink.target_id).in_(pairs))


def _proposals(company_id, pairs):
    return select(Suggestion).where(Suggestion.company_id == company_id, Suggestion.rule_key == "observed_connection",
                                    Suggestion.fingerprint.in_([f"observed_connection:asset:{a}:to:{b}"
                                                               for a, b in pairs]))


def decisions_for_pairs(db, company_id, pairs):
    """Internal batch read. The caller supplies only pairs with both ends in scope."""
    from dataclasses import replace
    from app.collaboration.services.inbox_view import observed_target

    pairs = {tuple(pair) for pair in pairs}
    if not pairs:
        return {}
    table = RelationshipDecision
    query = select(table).where(table.company_id == company_id, tuple_(table.client_id, table.server_id).in_(pairs))
    result = {}
    for r in db.scalars(query.order_by(table.revision)):
        key = r.client_id, r.server_id
        result[key] = Decision(company_id, *key, r.state, tuple(r.evidence_ids), r.revision,
                               r.state == "manual", r.threshold, r.window_days)
    for row in db.scalars(_proposals(company_id, pairs).order_by(Suggestion.id.desc())):
        key = row.entity_id, observed_target(row)
        if key in pairs and row.status in {"pending", "snoozed", "dismissed"}:
            result.setdefault(key, Decision(company_id, *key, row.status, (), 0))
    for edge in db.scalars(_edges(company_id, pairs).where(EntityLink.status == "active")):
        key = edge.source_id, edge.target_id
        if edge.origin.startswith("observed:"):
            result.setdefault(key, Decision(company_id, *key, "accepted", (), 0))
        else:
            old = result.get(key, Decision(company_id, *key, "manual", (), 0))
            result[key] = replace(old, manual=True)
    return result


def _lock(db, decision):
    db.execute(select(Company.id).where(Company.id == decision.company_id).with_for_update()).scalar_one()
    pair = decision.client_id, decision.server_id
    current = decisions_for_pairs(db, decision.company_id, [pair]).get(pair)
    if current is None or current.revision != decision.revision or current.manual != decision.manual:
        raise ValueError("A later decision exists. Review this pair again.")
    return pair


def save(db, decision, state, *, actor_id, action, reset_id=None, snapshot=None):
    db.add(RelationshipDecision(company_id=decision.company_id, client_id=decision.client_id,
                                server_id=decision.server_id, revision=decision.revision + 1,
                                actor_id=actor_id, state=state, action=action, reset_id=reset_id,
                                evidence_ids=list(decision.evidence_ids), threshold=decision.threshold,
                                window_days=decision.window, snapshot=snapshot or {}))
    db.flush()


def apply_withdrawal(db, decision, outcome, *, reset_id, actor_id):
    pair = _lock(db, decision)
    if decision.manual or outcome.effect in {"unchanged", "protected_manual"}:
        return
    snapshot = {"state": decision.state, "edges": [], "proposals": []}
    if outcome.state == "needs_review":
        row = db.scalar(_proposals(decision.company_id, [pair]).order_by(Suggestion.id.desc()).limit(1).with_for_update())
        if row and row.status == "accepted":
            snapshot["review"] = [row.id, row.evidence_json, row.updated_at.isoformat()]
            row.evidence_json = {**(row.evidence_json or {}), "cleared_at": utcnow().date().isoformat()}
    if outcome.state in {"withdrawn", "needs_review"}:
        for edge in db.scalars(_edges(decision.company_id, [pair]).with_for_update()):
            if edge.origin.startswith("observed:") and edge.status == "active":
                snapshot["edges"].append([edge.id, edge.status, edge.metadata_json])
                edge.status = "stale"
                edge.metadata_json = {**(edge.metadata_json or {}), "decision_state": outcome.state,
                                      "reset_id": reset_id}
    if outcome.state == "cancelled":
        for row in db.scalars(_proposals(decision.company_id, [pair]).with_for_update()):
            if row.status in {"pending", "snoozed"}:
                now = utcnow()
                snapshot["proposals"].append([row.id, row.status, row.resolved_by,
                                              row.resolved_at.isoformat() if row.resolved_at else None,
                                              now.isoformat()])
                row.status, row.resolved_by = "auto_resolved", "Evidence withdrawn"
                row.resolved_at = row.updated_at = now
    save(db, decision, outcome.state, actor_id=actor_id, action="withdraw", reset_id=reset_id, snapshot=snapshot)


def undo_withdrawal(db, decision, *, reset_id, actor_id):
    pair = _lock(db, decision)
    latest = db.scalar(select(RelationshipDecision).filter_by(company_id=decision.company_id,
                       client_id=pair[0], server_id=pair[1], revision=decision.revision))
    if not latest or latest.action != "withdraw" or latest.reset_id != reset_id or decision.manual:
        raise ValueError("A later decision prevents undo.")
    snapshot = latest.snapshot
    if "review" in snapshot:
        ident, evidence, at = snapshot["review"]
        latest_row = db.scalar(_proposals(decision.company_id, [pair]).order_by(Suggestion.id.desc())
                               .limit(1).with_for_update())
        if (not latest_row or latest_row.id != ident or latest_row.updated_at.isoformat() != at
                or latest_row.status != "accepted"):
            raise ValueError("A later review prevents undo.")
        latest_row.evidence_json = evidence
    for ident, status, metadata in snapshot["edges"]:
        edge = db.get(EntityLink, ident, populate_existing=True, with_for_update=True)
        if not edge or edge.status != "stale" or (edge.metadata_json or {}).get("reset_id") != reset_id:
            raise ValueError("The relationship has changed.")
        edge.status, edge.metadata_json = status, metadata
    for ident, status, who, at, revised in snapshot["proposals"]:
        row = db.get(Suggestion, ident, populate_existing=True, with_for_update=True)
        if (not row or row.updated_at.isoformat() != revised or row.status != "auto_resolved"
                or db.scalar(_proposals(decision.company_id, [pair]).where(Suggestion.id > ident))):
            raise ValueError("The proposal has changed.")
        row.status, row.resolved_by, row.updated_at = status, who, utcnow()
        row.resolved_at = datetime.fromisoformat(at) if at else None
    save(db, decision, snapshot["state"], actor_id=actor_id, action="undo", reset_id=reset_id)


def authorise(db, user, row, link, pair, today, revision):
    """Bind the exact reviewed proposal to eligible evidence under the ledger writer lock."""
    from dataclasses import replace
    from app.connectors.services.software_catalogue import Scope
    from app.platform import extensions
    from app.platform.services import access
    from app.collaboration.services.suggestion_actions import SuggestionConflict

    db.execute(select(Company.id).where(Company.id == row.company_id).with_for_update()).scalar_one()
    min_days_fn = extensions.load().capability("observed.min_days")
    if not callable(min_days_fn):
        raise SuggestionConflict("Observed connections are not available on this installation.")
    threshold = min_days_fn(db)
    current = decisions_for_pairs(db, row.company_id, [pair]).get(pair)
    if not current or current.manual or current.state in {"excluded", "manual", "accepted"}:
        raise SuggestionConflict("This direction cannot be accepted. Review its current status.")
    decision = replace(current, state="pending", threshold=threshold)
    expected = link.get("acceptance_revision")
    if not expected:
        if revision:
            raise SuggestionConflict("The observation source has changed.")
        return decision
    if revision != expected:
        raise SuggestionConflict("The evidence changed. Review the current proposal.")
    ev_mod_fn = extensions.load().capability("evidence.module")
    if not callable(ev_mod_fn):
        raise SuggestionConflict("Observed connections are not available on this installation.")
    relationship_evidence = ev_mod_fn()

    tags = access.limit_for(db, user)
    scope = Scope(row.company_id, read=True, unrestricted=tags is None, tags=tags or frozenset())
    try:
        snapshot = relationship_evidence.for_acceptance(db, scope, *pair, today=today, lock=True)
        evidence = review(decision, snapshot, today=today, revision=revision)
    except (PermissionError, ValueError) as exc:
        raise SuggestionConflict("Review this direction again before confirming it.") from exc
    return replace(decision, evidence_ids=evidence)


def decide_pair(db, user, ident, action, reason, version):
    from app.collaboration.services import inbox_view, suggestion_actions as actions
    from app.platform.services import audit

    db.execute(select(Company.id).where(Company.id == user.company_id).with_for_update()).scalar_one()
    row = actions._load(db, ident, [user.company_id])
    actions._check_visible(db, user, row)
    actions._may_change(db, user, row)
    if row.rule_key != actions.OBSERVED_RULE or not reason.strip() or len(reason) > 300:
        raise ValueError("Select one observed direction and record a reason.")
    pair = row.entity_id, inbox_view.observed_target(row)
    decision = decisions_for_pairs(db, row.company_id, [pair]).get(pair)
    if not decision or decision.manual or row.updated_at.isoformat() != version:
        raise ValueError("This pair has changed. Review the latest decision.")
    if action == "exclude" and row.status in actions.OPEN:
        actions.dismiss_suggestion(db, row.id, user, reason)
        state = "excluded"
    elif action == "pin" and row.status == "accepted" and decision.state == "accepted":
        active = db.scalar(_edges(row.company_id, [pair]).where(EntityLink.status == "active",
                                                               EntityLink.origin.like("observed:%")))
        if not active or (active.metadata_json or {}).get("suggestion_id") != row.id:
            raise ValueError("Review the current relationship before pinning it.")
        active.status = "stale"
        active.metadata_json = {**active.metadata_json, "decision_state": "withdrawn", "superseded_by": "manual"}
        db.add(EntityLink(company_id=row.company_id, source_type="asset", source_id=pair[0], target_type="asset",
                          target_id=pair[1], relationship_type="depends_on", origin="manual", confidence=1.0,
                          metadata_json={"reason": reason, "verified_by": user.id}))
        state = "manual"
    else:
        raise ValueError("This action is unavailable for the current relationship.")
    save(db, decision, state, actor_id=user.id, action=action, snapshot={"reason": reason})
    audit.record(db, user.email, "update", "suggestion", row.id, f"Relationship {action}: {reason}")
