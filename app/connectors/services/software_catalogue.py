"""Company-scoped product identity and the shared catalogue membership query."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

from sqlalchemy import Integer, and_, any_, func, literal, select, update
from sqlalchemy.dialects.postgresql import ARRAY, array

from app.connectors.services.software_inventory import digest, import_state
from app.models import (Asset, Company, Integration, SoftwareDecision, SoftwareMapping, SoftwareObservation,
                        SourceRecord, utcnow)
from app.platform.services import access
from app.register.services import vendor_catalogue


@dataclass(frozen=True)
class Scope:
    """Built by the caller from authorised company, role grants and explicit tag state."""
    company: int
    read: bool = False
    unrestricted: bool = False
    tags: frozenset[int] = frozenset()
    reconcile: bool = False
    review: bool = False
    identity: Literal["person", "service"] = "person"

    def allowed(self):
        return (self.identity in ("person", "service") and self.read is True
                and (self.identity != "service" or (not self.unrestricted and not self.review and not self.reconcile))
                and type(self.company) is int and 0 < self.company <= 2147483647
                and isinstance(self.tags, frozenset) and type(self.unrestricted) is bool
                and all(type(tag) is int and 0 < tag <= 2147483647 for tag in self.tags)
                and type(self.review) is bool and type(self.reconcile) is bool
                and not (self.unrestricted and self.tags) and (self.unrestricted or bool(self.tags)))


def membership(db, scope: Scope):
    """Filter before counting, projecting or searching. Never infer access from missing limits."""
    obs = SoftwareObservation
    installed = access.current(db)
    need_unmatched = (scope.allowed() and scope.unrestricted and scope.reconcile is True
                      and scope.identity == "person" and installed is None)
    if need_unmatched:
        query = (select(obs, Asset.id)
                 .join(Integration, and_(Integration.id == obs.integration_id, Integration.company_id == obs.company_id))
                 .outerjoin(SourceRecord, and_(SourceRecord.integration_id == obs.integration_id,
                                               SourceRecord.external_id == obs.device))
                 .outerjoin(Asset, and_(Asset.id == SourceRecord.asset_id, Asset.company_id == obs.company_id)))
    else:
        query = (select(obs, Asset.id)
                 .join(Integration, and_(Integration.id == obs.integration_id, Integration.company_id == obs.company_id))
                 .join(SourceRecord, and_(SourceRecord.integration_id == obs.integration_id,
                                          SourceRecord.external_id == obs.device))
                 .join(Asset, and_(Asset.id == SourceRecord.asset_id, Asset.company_id == obs.company_id)))
    if not scope.allowed():
        return query.where(False)
    query = query.where(obs.company_id == scope.company, obs.closed_at.is_(None))
    if installed is not None:
        # Session loader criteria (access.py) already enforce ``installed`` on Asset and SourceRecord.
        # Only add a second semi-join when ``scope.tags`` narrows beyond ``installed``.
        if not scope.unrestricted and not installed.issubset(scope.tags):
            query = query.where(access.asset_clause(scope.tags))
        return query
    if not scope.unrestricted:
        return query.where(access.asset_clause(scope.tags))
    if not need_unmatched:
        return query
    return query.where((Asset.id.is_not(None)) | (SourceRecord.asset_id.is_(None)))


def status(db, scope, integration_id):
    _reviewer(db, scope, reconciliation=True)
    connection = db.get(Integration, integration_id)
    if not connection or connection.company_id != scope.company:
        raise LookupError("Unknown connection.")
    complete, state = import_state(db, connection)
    if complete is None:
        return "pending"
    return "current" if state == "current" else "stale"


def normal(value):
    return " ".join((value or "").casefold().split())


def suggestions(publisher):
    # Suggestions never populate the reviewed mapping table.
    return vendor_catalogue.search(normal(publisher))


def source_key(obs):
    return digest(obs.integration_id, obs.application_id, normal(obs.edition), normal(obs.platform))


def product_key(publisher, title, edition=None, platform=None):
    return digest(normal(publisher), normal(title), normal(edition), normal(platform))


def _resolve(obs, rules):
    publisher = normal(obs.publisher)
    if not publisher:
        return digest("unknown", obs.integration_id, obs.application_id, obs.title,
                      obs.edition, obs.platform), "unknown"
    confirmed = rules.get(("source", source_key(obs))) if obs.application_id else None
    if confirmed:
        return rules.get(("product", confirmed)) or confirmed, "source"
    alias = rules.get(("publisher", publisher))
    key = product_key(alias or publisher, obs.title, obs.edition, obs.platform)
    product = rules.get(("product", key))
    if product:
        return product, "product"
    return key, "publisher" if alias else "exact"


def _rules(db, company):
    return {(rule.kind, rule.lookup): rule.target for rule in db.scalars(
        select(SoftwareMapping).where(SoftwareMapping.company_id == company).order_by(SoftwareMapping.id))}


@dataclass(frozen=True, slots=True)
class Evidence:
    observation: SoftwareObservation
    asset_id: int | None
    product: str
    match: str
    decision: str | None

    @property
    def asset_ids(self):
        return () if self.asset_id is None else (self.asset_id,)


@dataclass(frozen=True)
class Group:
    """Evidence that shares a product identity, read as one row so a page need not load each installation."""
    observation: object  # the identity columns and any further columns the caller grouped by
    asset_ids: list[int]  # one per observation, or a single example when the caller asked for names only
    observed: list | None  # beside asset_ids
    product: str
    match: str
    decision: str | None


IDENTITY = ("integration_id", "application_id", "publisher", "title", "edition", "platform")


def _resolver(db, scope):
    rules = _rules(db, scope.company)
    decisions = {d.product: d.decision for d in db.scalars(select(SoftwareDecision).where(
        SoftwareDecision.company_id == scope.company, SoftwareDecision.needs_review.is_(False)))}
    cache: dict[tuple, tuple[str, str, str | None]] = {}

    def resolve(obs):
        sig = (obs.integration_id, obs.application_id, obs.publisher, obs.title, obs.edition, obs.platform)
        hit = cache.get(sig)
        if hit is not None:
            return hit
        product, match = _resolve(obs, rules)
        res = (product, match, decisions.get(product) if match != "unknown" else None)
        cache[sig] = res
        return res
    return resolve


def evidence(db, scope, *, titles=None):
    """Each visible observation with its product. ``titles`` narrows the read to observations so titled."""
    if not scope.allowed():
        return
    resolve = _resolver(db, scope)
    # In recorded order, as ``grouped``: where spellings differ, the first recorded one names the publisher.
    query = membership(db, scope).order_by(SoftwareObservation.id)
    if titles is not None:
        query = query.where(SoftwareObservation.title.in_(sorted(titles)))
    for obs, asset_id in db.execute(query.execution_options(yield_per=500)):
        yield Evidence(obs, asset_id, *resolve(obs))


def grouped(db, scope, *, by=(), observed=False, installations=True, allowed_ids=None):
    """``evidence`` aggregated in SQL over the same membership, in the order each group was first recorded.

    ``by`` names further observation columns to group by. Without ``installations`` each group carries one example
    device, which is enough to name a product."""
    if not scope.allowed():
        return []
    if allowed_ids is not None and not allowed_ids:
        return []
    obs = SoftwareObservation
    columns = [getattr(obs, name) for name in (*IDENTITY, *by)]
    values = [func.array_agg(Asset.id) if installations else array([func.min(Asset.id)])]
    if observed:
        values.append(func.array_agg(obs.observed_at))
    # A reconciliation read also has unmatched rows. They never form a product, so leave them out of the arrays.
    query = membership(db, scope).where(Asset.id.is_not(None))
    if allowed_ids is not None:
        query = query.where(Asset.id == any_(literal(sorted(allowed_ids), ARRAY(Integer))))
    query = query.with_only_columns(*columns, *values).group_by(*columns).order_by(func.min(obs.id))
    resolve = _resolver(db, scope)
    return [Group(row, row[len(columns)], row[len(columns) + 1] if observed else None, *resolve(row))
            for row in db.execute(query)]


def counts(db, scope):
    """Per product, count evidence separately from unique installations across versions and sources."""
    totals = {}
    for item in evidence(db, scope):
        bucket = totals.setdefault(item.product, {"observations": 0, "devices": set(), "versions": set()})
        bucket["observations"] += 1
        if item.asset_id is not None:
            bucket["devices"].add(item.asset_id)
        bucket["versions"].add(item.observation.version)
    return totals


def _reviewer(db, scope, *, reconciliation=False):
    grant = scope.reconcile if reconciliation else scope.review
    if (not scope.allowed() or not scope.unrestricted or scope.identity != "person"
            or grant is not True or access.current(db) is not None):
        raise PermissionError("Company-wide permission required.")


def change(db, scope, kind, lookup, target, *, actor, apply=False):
    """Preview by default. Append an alias, a merge or a split (target None) and invalidate decisions."""
    _reviewer(db, scope)
    if kind not in {"source", "publisher", "product", "reseller", "operator"} or not actor.strip():
        raise ValueError("Unknown mapping or missing reviewer.")
    if kind in {"publisher", "reseller", "operator"}:
        lookup = normal(lookup)
        target = normal(target) if target is not None else None
    if not lookup or target == "" or lookup == target:
        raise ValueError("Specify a distinct non-empty mapping.")
    if apply:
        db.execute(select(Company.id).where(Company.id == scope.company).with_for_update())
    before = _rules(db, scope.company)
    after = {**before, (kind, lookup): target}
    if kind in {"product", "publisher"} and target and (after.get((kind, target)) or
                                         any(k == kind and v == lookup for (k, _), v in before.items())):
        raise ValueError("Split existing product mappings before chaining a merge.")
    affected = set()
    devices = set()
    rows = 0
    # Corrections cover unmatched evidence too, so later reconciliation cannot resurrect an approval.
    if scope.reconcile is not True:
        raise PermissionError("Reconciliation permission required for company-wide corrections.")
    for obs, asset_id in db.execute(membership(db, scope).execution_options(yield_per=500)):
        old, new = _resolve(obs, before), _resolve(obs, after)
        if old != new:
            affected.update((old[0], new[0]))
            rows += 1
            if asset_id is not None:
                devices.add(asset_id)
    detail = dict(observations=rows, devices=len(devices), products=sorted(affected))
    if apply:
        db.add(SoftwareMapping(company_id=scope.company, kind=kind, lookup=lookup, target=target,
                               previous=before.get((kind, lookup)), actor=actor, changed_at=utcnow(), detail=detail))
        db.execute(update(SoftwareDecision).where(SoftwareDecision.company_id == scope.company,
                   SoftwareDecision.product.in_(affected)).values(needs_review=True))
        db.flush()
    return detail


PERSONAL_DATA = {"yes": "Yes", "no": "No"}
AI_USE = {"none": "None", "feature": "AI feature", "service": "AI service"}


def decide(db, scope, product, decision, *, next_review=None, personal_data=None, ai_use=None, notes=None,
           actor=None):
    """Record a company decision only against a currently identifiable product.

    The details (next review, personal data, AI use, notes) are replaced as given: None means not assessed."""
    _reviewer(db, scope)
    if decision not in {"approved", "denied"}:
        raise ValueError("Unknown software decision.")
    if next_review is not None and not isinstance(next_review, date):
        raise ValueError("Next review must be a date.")
    if personal_data not in {None, *PERSONAL_DATA} or ai_use not in {None, *AI_USE}:
        raise ValueError("Unknown personal data or AI use answer.")
    notes = (notes or "").strip() or None
    if notes and len(notes) > 2000:
        raise ValueError("Keep notes to 2,000 characters.")
    db.execute(select(Company.id).where(Company.id == scope.company).with_for_update())
    if not any(item.product == product and item.match != "unknown" for item in evidence(db, scope)):
        raise ValueError("No confirmed product identity.")
    row = db.scalar(select(SoftwareDecision).where(SoftwareDecision.company_id == scope.company,
                                                   SoftwareDecision.product == product))
    if row is None:
        row = SoftwareDecision(company_id=scope.company, product=product)
        db.add(row)
    row.decision = decision
    row.needs_review = False
    row.next_review, row.personal_data, row.ai_use, row.notes = next_review, personal_data, ai_use, notes
    row.decided_by, row.decided_at = actor, utcnow()
    db.flush()
    if actor:
        from app.platform.services import audit
        audit.record(db, actor, "update", "software_decision", row.id,
                     f"Software decision for company {scope.company}: {decision}"
                     + (f", next review {next_review.isoformat()}" if next_review else ""),
                     {"product": product, "decision": decision, "next_review": next_review.isoformat() if next_review else None,
                      "personal_data": personal_data, "ai_use": ai_use})
    return row
