"""Company-scoped product identity and the shared catalogue membership query."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from datetime import date
from typing import Literal
from urllib.parse import urlparse

from sqlalchemy import Integer, and_, any_, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import ARRAY, array

from app.connectors.services.software_inventory import digest, import_state
from app.models import (
    Asset,
    BusinessApplication,
    Company,
    Integration,
    SoftwareApplicationLink,
    SoftwareDecision,
    SoftwareDecisionHistory,
    SoftwareMapping,
    SoftwareObservation,
    SourceRecord,
    Supplier,
    User,
    today_utc,
    utcnow,
)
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


def change(db, scope, kind, lookup, target, *, actor, apply=False, labels=None, confirm=None):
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
    evidence_hash = hashlib.sha256()
    query = membership(db, scope).order_by(SoftwareObservation.id, Asset.id)
    for obs, asset_id in db.execute(query.execution_options(yield_per=500)):
        old, new = _resolve(obs, before), _resolve(obs, after)
        if old != new:
            evidence_hash.update(f"{obs.id}:{asset_id}:{old[0]}:{new[0]}\n".encode())
            affected.update((old[0], new[0]))
            rows += 1
            if asset_id is not None:
                devices.add(asset_id)
    detail = dict(observations=rows, devices=len(devices), products=sorted(affected))
    if labels:
        detail.update(labels)
        detail["evidence_hash"] = evidence_hash.hexdigest()
    if apply:
        if confirm:
            confirm(detail)
        db.add(SoftwareMapping(company_id=scope.company, kind=kind, lookup=lookup, target=target,
                               previous=before.get((kind, lookup)), actor=actor, changed_at=utcnow(), detail=detail))
        db.execute(update(SoftwareDecision).where(SoftwareDecision.company_id == scope.company,
                   SoftwareDecision.product.in_(affected)).values(needs_review=True))
        db.flush()
    return detail


PERSONAL_DATA = {"yes": "Yes", "no": "No"}
AI_USE = {"none": "None", "feature": "AI feature", "service": "AI service"}


class DecisionValidationError(ValueError):
    """Validation error carrying the form field name for accessible error attribution (WCAG 3.3.1)."""

    def __init__(self, message: str, field: str = "decision"):
        super().__init__(message)
        self.field = field


def _clean_url(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    if len(text) > 500 or any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise DecisionValidationError("Enter a valid https:// link (up to 500 characters).", "service_desk_url")
    parsed = urlparse(text)
    if parsed.scheme != "https" or not parsed.hostname:
        raise DecisionValidationError("Enter a valid https:// link (up to 500 characters).", "service_desk_url")
    return text


def decision_history(db, company_id: int, decision_id: int) -> list[SoftwareDecisionHistory]:
    """Return immutable decision & review history for one SoftwareDecision, newest first."""
    return list(
        db.scalars(
            select(SoftwareDecisionHistory)
            .where(
                SoftwareDecisionHistory.company_id == company_id,
                SoftwareDecisionHistory.decision_id == decision_id,
            )
            .order_by(SoftwareDecisionHistory.recorded_at.desc(), SoftwareDecisionHistory.id.desc())
        )
    )


def decide(
    db,
    scope,
    product,
    decision,
    *,
    next_review=None,
    personal_data=None,
    ai_use=None,
    notes=None,
    conditions=None,
    decision_date=None,
    reviewer_id=None,
    business_app_id=None,
    supplier_id=None,
    service_desk_ref=None,
    service_desk_url=None,
    title=None,
    publisher=None,
    pre_install=None,
    stage="decision",
    allow_pre_install=False,
    reject_existing=False,
    actor=None,
):
    """Record a company software decision (discovered or pre-install) and append immutable review history.

    The assessment details (next review, personal data, AI use, notes, conditions, links) are
    replaced as given when supplied.
    """
    _reviewer(db, scope)
    if decision not in {"approved", "denied"}:
        raise DecisionValidationError("Unknown software decision.", "decision")
    if next_review is not None and not isinstance(next_review, date):
        raise DecisionValidationError("Next review must be a date.", "next_review")
    if decision_date is not None and not isinstance(decision_date, date):
        raise DecisionValidationError("Decision date must be a date.", "decision_date")
    if personal_data not in {None, *PERSONAL_DATA}:
        raise DecisionValidationError("Unknown personal data answer.", "personal_data")
    if ai_use not in {None, *AI_USE}:
        raise DecisionValidationError("Unknown AI use answer.", "ai_use")
    notes = (notes or "").strip() or None
    if notes and len(notes) > 2000:
        raise DecisionValidationError("Keep notes to 2,000 characters.", "notes")
    conditions = (conditions or "").strip() or None
    if conditions and len(conditions) > 2000:
        raise DecisionValidationError("Keep conditions to 2,000 characters.", "conditions")
    service_desk_ref = (service_desk_ref or "").strip() or None
    if service_desk_ref and len(service_desk_ref) > 120:
        raise DecisionValidationError("Keep service desk reference to 120 characters.", "service_desk_ref")
    service_desk_url = _clean_url(service_desk_url)
    title_clean = (title or "").strip()[:300] or None
    publisher_clean = (publisher or "").strip()[:300] or None

    app_row = None
    if business_app_id is not None:
        app_row = db.scalar(
            select(BusinessApplication)
            .join(User, User.id == BusinessApplication.owner_id)
            .where(
                BusinessApplication.id == business_app_id,
                BusinessApplication.company_id == scope.company,
                User.company_id == scope.company,
                User.is_active.is_(True),
            )
        )
        if app_row is None:
            raise DecisionValidationError(
                "Choose a business application with an active owner in this company.",
                "business_app_id",
            )
    if supplier_id is not None:
        sup_row = db.get(Supplier, supplier_id)
        if sup_row is None:
            raise DecisionValidationError("Choose a supplier from the register.", "supplier_id")
    if reviewer_id is not None:
        from app.platform.services import ownership

        rev_row = db.get(User, reviewer_id)
        if rev_row is None or not (rev_row.company_id == scope.company or ownership.is_owner(rev_row)):
            raise DecisionValidationError("Choose a reviewer in this company.", "decision")

    db.execute(select(Company.id).where(Company.id == scope.company).with_for_update())
    existing = db.scalar(
        select(SoftwareDecision).where(
            SoftwareDecision.company_id == scope.company,
            SoftwareDecision.product == product,
        )
    )
    if reject_existing and existing is not None:
        raise DecisionValidationError(
            "A decision already exists for this product in the catalogue. Open it from Software to update it.",
            "title",
        )
    matched = next((item for item in evidence(db, scope) if item.product == product and item.match != "unknown"), None)
    has_discovered = matched is not None
    if not has_discovered and existing is None and not allow_pre_install:
        raise DecisionValidationError("No confirmed product identity.", "decision")

    now = utcnow()
    prev_business_app_id = existing.business_app_id if existing is not None else None
    row = existing
    if row is None:
        row = SoftwareDecision(company_id=scope.company, product=product)
        db.add(row)
    row.decision = decision
    row.needs_review = False
    row.next_review, row.personal_data, row.ai_use, row.notes = next_review, personal_data, ai_use, notes
    row.conditions = conditions
    row.decision_date = decision_date or today_utc()
    if reviewer_id is not None:
        row.reviewer_id = reviewer_id
    row.business_app_id = business_app_id
    row.supplier_id = supplier_id
    row.service_desk_ref = service_desk_ref
    row.service_desk_url = service_desk_url
    if title_clean is not None:
        row.title = title_clean
    elif matched is not None and not row.title:
        row.title = (matched.observation.title or "").strip()[:300] or None
    if publisher_clean is not None:
        row.publisher = publisher_clean
    elif matched is not None and not row.publisher:
        row.publisher = (matched.observation.publisher or "").strip()[:300] or None
    if has_discovered:
        row.pre_install = False
    elif pre_install is not None:
        row.pre_install = bool(pre_install)
    elif existing is None:
        row.pre_install = True
    row.decided_by, row.decided_at = actor, now
    db.flush()

    db.add(
        SoftwareDecisionHistory(
            company_id=scope.company,
            decision_id=row.id,
            stage=(stage or "decision")[:40],
            decision=decision,
            reviewer_id=reviewer_id,
            reviewer_name=(actor or "")[:254],
            notes=notes,
            conditions=conditions,
            recorded_at=now,
        )
    )
    event = None
    if actor:
        from app.platform.services import audit

        event = audit.record(
            db,
            actor,
            "update",
            "software_decision",
            row.id,
            f"Software decision for company {scope.company}: {decision}"
            + (f" ({row.title})" if row.title else "")
            + (f", next review {next_review.isoformat()}" if next_review else ""),
            {
                "product": product,
                "decision": decision,
                "next_review": next_review.isoformat() if next_review else None,
                "personal_data": personal_data,
                "ai_use": ai_use,
                "conditions": conditions,
                "service_desk_ref": service_desk_ref,
                "business_app_id": business_app_id,
                "supplier_id": supplier_id,
            },
        )
    if prev_business_app_id is not None and prev_business_app_id != business_app_id:
        removed = db.execute(
            delete(SoftwareApplicationLink).where(
                SoftwareApplicationLink.company_id == scope.company,
                SoftwareApplicationLink.product == product,
                SoftwareApplicationLink.application_id == prev_business_app_id,
            )
        ).rowcount or 0
        if removed and actor:
            from app.platform.services import audit

            audit.record(
                db,
                actor,
                "unlink",
                "business_application",
                prev_business_app_id,
                f"Unlinked software product {row.title or product} from business application {prev_business_app_id}",
                {"product": product, "application_id": prev_business_app_id},
            )
    if business_app_id is not None:
        existing_link = db.scalar(
            select(SoftwareApplicationLink.id).where(
                SoftwareApplicationLink.company_id == scope.company,
                SoftwareApplicationLink.product == product,
                SoftwareApplicationLink.application_id == business_app_id,
            )
        )
        if existing_link is None:
            link_event = event
            if actor:
                from app.platform.services import audit

                link_event = audit.record(
                    db,
                    actor,
                    "link",
                    "business_application",
                    business_app_id,
                    f"Linked software product {row.title or product} to business application {app_row.name if app_row else business_app_id}",
                    {"product": product, "application_id": business_app_id},
                )
            if link_event is not None:
                db.add(
                    SoftwareApplicationLink(
                        company_id=scope.company,
                        application_id=business_app_id,
                        product=product,
                        audit_id=link_event.id,
                    )
                )
    db.flush()
    return row


def create_pre_install_decision(
    db,
    scope,
    *,
    title: str,
    publisher: str,
    decision: str,
    next_review=None,
    personal_data=None,
    ai_use=None,
    notes=None,
    conditions=None,
    decision_date=None,
    reviewer_id=None,
    business_app_id=None,
    supplier_id=None,
    service_desk_ref=None,
    service_desk_url=None,
    actor=None,
) -> SoftwareDecision:
    """Create a pre-installation decision in the Software Catalogue before any device reports it."""
    clean_title = (title or "").strip()
    clean_publisher = (publisher or "").strip()
    if not clean_title:
        raise DecisionValidationError("Enter the software title.", "title")
    if not clean_publisher:
        raise DecisionValidationError("Enter the publisher or vendor name.", "publisher")
    if len(clean_title) > 300:
        raise DecisionValidationError("Keep the title to 300 characters.", "title")
    if len(clean_publisher) > 300:
        raise DecisionValidationError("Keep the publisher name to 300 characters.", "publisher")
    key = product_key(clean_publisher, clean_title)
    return decide(
        db,
        scope,
        key,
        decision,
        next_review=next_review,
        personal_data=personal_data,
        ai_use=ai_use,
        notes=notes,
        conditions=conditions,
        decision_date=decision_date,
        reviewer_id=reviewer_id,
        business_app_id=business_app_id,
        supplier_id=supplier_id,
        service_desk_ref=service_desk_ref,
        service_desk_url=service_desk_url,
        title=clean_title,
        publisher=clean_publisher,
        pre_install=True,
        stage="pre_install",
        allow_pre_install=True,
        reject_existing=True,
        actor=actor,
    )
