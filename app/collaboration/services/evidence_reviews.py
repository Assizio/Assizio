"""Scoped inventory review and device-specific zero-use evidence."""
from collections import defaultdict
from datetime import timedelta
from hashlib import sha256
from importlib.util import find_spec
from urllib.parse import urlencode

from app.collaboration.services.suggestion_rules import Candidate, Rule
from app.connectors.services.software_catalogue import Scope
from app.platform.services import access


def zero_use(run, company):
    from app.reporting.services import software_insights

    measurements = software_insights.candidates(run.db, Scope(company, read=True, unrestricted=True))
    return usage_cases(company, measurements)


def activity_confirmed(run, row):
    """Require measured activity on the same installation before clearing a zero-use review."""
    if not find_spec("app.reporting.services.software_insights"):
        return False
    from app.register.services import saas_catalogue
    from app.reporting.services import software_insights

    def positive():
        scope = Scope(row.company_id, read=True, unrestricted=True)
        items = saas_catalogue.products(run.db, scope, {})
        return {(p.key, ident) for p, ident, _, periods in software_insights.installations(items)
                if any((m.value is not None and m.value > 0) or m.last_activity is not None for m in periods)}

    key = (row.evidence_json or {}).get("product"), row.entity_id
    return key in run.cached(f"measured_activity:{row.company_id}", positive)


def usage_cases(company, measurements):
    groups = defaultdict(list)
    for m in measurements:
        groups[m.product, m.asset_id].append(m)
    return [
        Candidate("software_zero", company, "low", "Review software with zero reported usage",
                  "The listed sources reported zero for this installation during their measurement periods. "
                  "Other use may be unmeasured.", "asset", asset,
                  evidence={"product": product, "measurements": [
                      f"{m.source} {m.integration_id} · {m.metric} · 0 {m.unit} · "
                      f"{m.window_start.isoformat()} to {m.window_end.isoformat()}" for m in rows]},
                  fingerprint_key=sha256(product.encode()).hexdigest())
        for (product, asset), rows in groups.items()]


RULES = ((Rule("software_zero", "Software usage review", zero_use),)
         if find_spec("app.reporting.services.software_insights") else ())


def _scope(db, user, *, reconcile=False):
    tags = access.limit_for(db, user)
    admin = reconcile and user.role == "admin" and tags is None
    return Scope(user.company_id, read=True, unrestricted=tags is None, tags=tags or frozenset(),
                 reconcile=admin, review=admin)


def inventory(db, user, today, filtered):
    from app.collaboration.services import suggestions
    from app.platform import extensions
    from app.platform.services import entitlements

    review = extensions.load().capability("connectors.darktrace_inventory_review")
    if (
        not suggestions.can_view(db, user, "asset")
        or not callable(review)
        or not entitlements.active_can_read(entitlements.INTELLIGENCE)
    ):
        return ()

    scope = _scope(db, user, reconcile=not filtered)
    if not scope.allowed():
        return ()
    rows = review(db, scope, since=today - timedelta(days=13))
    return [r for r in rows if r.company_id == user.company_id and (r.asset_id or scope.reconcile)
            and (r.status != "missing" or set(r.expected).intersection(r.complete))]


def decorate(db, user, today, rows, cards):
    from app.collaboration.services.inbox_view import observed_target

    pairs = {}
    for row, card in zip(rows, cards):
        if row.rule_key == "software_zero":
            card["usage"] = "/software/reports/usage?" + urlencode({
                "product": row.evidence_json["product"], "asset_id": row.entity_id})
        if card["observed"]:
            card["confidence"] = None
            pairs[row.entity_id, observed_target(row)] = card
    from app.platform import extensions
    from app.platform.services import entitlements

    ev_mod_fn = extensions.load().capability("evidence.module")
    if not pairs or not callable(ev_mod_fn) or not entitlements.active_can_read(entitlements.INTELLIGENCE):
        return
    relationship_evidence = ev_mod_fn()

    ids = {ident for pair in pairs for ident in pair}
    for fact in relationship_evidence.visible(db, _scope(db, user), ids):
        if fact.pair in pairs and today - timedelta(days=13) <= fact.day <= today:
            pairs[fact.pair].setdefault("observations", []).append(fact)


def changed_relationships(db, user, today, pending):
    """One flag per reviewed direction. Flags neither create cases nor change confirmed impact."""
    from sqlalchemy import select
    from app.collaboration.services import suggestions
    from app.models import Asset, EntityLink
    from app.platform import extensions
    from app.platform.services import entitlements

    if not suggestions.can_view(db, user, "asset"):
        return []
    scope = _scope(db, user)
    if not scope.allowed():
        return []
    visible = select(Asset.id, Asset.asset_tag).where(Asset.company_id == scope.company,
                                                       Asset.merged_into_asset_id.is_(None))
    if not scope.unrestricted:
        visible = visible.where(access.asset_clause(scope.tags))
    # Apply request-wide ORM criteria before naming either end of the join.
    client, server = visible.subquery(), visible.subquery()
    query = (select(EntityLink, client.c.asset_tag, server.c.asset_tag)
             .join(client, EntityLink.source_id == client.c.id).join(server, EntityLink.target_id == server.c.id)
             .where(EntityLink.company_id == scope.company, EntityLink.relationship_type == "depends_on",
                    EntityLink.origin.like("observed:%"), EntityLink.source_type == "asset",
                    EntityLink.target_type == "asset")
             .order_by(EntityLink.id.desc()))
    pairs = {}
    for edge, left, right in db.execute(query.execution_options(yield_per=250)):
        pair = edge.source_id, edge.target_id
        if pair not in pending and (pair not in pairs or edge.status == "active"):
            pairs[pair] = edge, left, right
    if not pairs:
        return []
    changes = {}
    ev_mod_fn = extensions.load().capability("evidence.module")
    if callable(ev_mod_fn) and entitlements.active_can_read(entitlements.INTELLIGENCE):
        relationship_evidence = ev_mod_fn()

        for fact in relationship_evidence.visible(db, scope, {i for pair in pairs for i in pair}):
            if fact.pair not in pairs or fact.staged or not today - timedelta(days=13) <= fact.day <= today:
                continue
            edge = pairs[fact.pair][0]
            meta = edge.metadata_json or {}
            if ((meta.get("ports") and fact.port not in meta["ports"])
                    or (meta.get("reviewed_origins") and fact.origin not in meta["reviewed_origins"])):
                changes[fact.pair] = "New source or port since review"
    result = []
    for pair, (edge, left, right) in pairs.items():
        meta = edge.metadata_json or {}
        if meta.get("decision_state") == "withdrawn":
            continue
        reason = changes.get(pair)
        if edge.status == "stale":
            reason = ("Decision needs review" if meta.get("decision_state") == "needs_review"
                      else "Evidence has aged") + ". Outside confirmed impact"
        elif meta.get("fading"):
            reason = "Evidence is ageing"
        if reason:
            result.append((edge.source_id, left, edge.target_id, right, reason))
    return result
