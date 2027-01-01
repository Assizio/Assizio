"""Company policy on the visible software catalogue. Callers commit the review and its audit event together."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date

from sqlalchemy import select

from app.connectors.services import software_catalogue as catalogue
from app.connectors.services.software_inventory import digest
from app.models import (AuditEvent, Company, PortfolioRevision, PublisherLink, SaasService, SoftwareDecision, SoftwareMapping,
                        Supplier, today_utc)
from app.platform.services import access, audit

CONTEXTS = {"internal": "Internal", "customer": "Customer", "partner": "Partner", "vendor": "Vendor"}
DELIVERIES = {"installed": "Installed", "saas": "SaaS", "hosted": "Hosted"}
OUTCOMES = {"approved": "Approved", "conditional": "Approved with conditions",
            "denied": "Not approved", "review": "Needs review"}
MODES = {"selected": "Selected products", "all": "All current products", "standing": "Standing rule",
         "product": "Product override", "clear": "Clear override", "remove": "Remove standing rule",
         "acknowledge": "Acknowledge new product"}
ROLES = {"publisher": "Publisher", "operator": "Service operator", "reseller": "Reseller"}
DIRECTORY_ROLES = {"supplier": "Supplier", **ROLES}
ROLE_MATCHES = {"any": "Match any", "all": "Match all"}


class Conflict(Exception):
    """The reviewed set or a decision changed before the save."""


NO_DECISION = "No decision for this use and delivery type."


@dataclass
class Product:
    key: str
    title: str
    devices: set[int] = field(default_factory=set)
    outcome: str = "review"
    explanation: str = NO_DECISION
    override: bool = False
    independent: bool = False
    protected: bool = False
    new: bool = False
    evidence: str | None = None
    previous: str | None = None
    unscoped: bool = False
    ai: set[str] = field(default_factory=set)


@dataclass
class Profile:
    key: str
    name: str
    supplier_id: int | None
    products: list[Product] = field(default_factory=list)
    devices: set[int] = field(default_factory=set)
    counts: dict = field(default_factory=lambda: dict.fromkeys(OUTCOMES, 0))
    rule: str = "No rule"
    exceptions: int = 0
    publishers: dict = field(default_factory=dict)
    roles: list[str] = field(default_factory=lambda: ["Publisher"])
    links: dict = field(default_factory=dict)
    publisher_devices: dict[str, set[int]] = field(default_factory=dict)
    link_labels: dict = field(default_factory=dict)
    history: list[str] = field(default_factory=list)
    version: str = ""
    standing: PortfolioRevision | None = None
    standing_outcome: str | None = None
    mapping_revision: int = 0
    link_revision: int = 0


def _reviewer(db, scope):
    return (scope.allowed() and scope.identity == "person" and scope.review is True
            and scope.unrestricted and access.current(db) is None)


def _prepare(db, scope, actor, reason, *, lock):
    if not _reviewer(db, scope) or not actor.strip():
        raise PermissionError("An unrestricted supplier reviewer is required.")
    if not reason.strip() or len(reason) > 1000:
        raise ValueError("Give a reason of up to 1,000 characters.")
    if lock:
        # Same serialisation point as catalogue corrections, including first writes (no existing policy row).
        db.execute(select(Company.id).where(Company.id == scope.company).with_for_update()).scalar_one()


def _check(profile, version):
    if not profile or not version or profile.version != version:
        raise Conflict("The products, links or decisions have changed. Review the current portfolio and try again.")


def _catalogue_decision_evidence(db, scope, profiles):
    """Drive product-level previous evidence from SoftwareDecision rows (Wave 15, Item 1)."""
    by_key = {product.key: product for profile in profiles.values() for product in profile.products}
    if not by_key:
        return
    rows = db.scalars(
        select(SoftwareDecision).where(
            SoftwareDecision.company_id == scope.company,
            SoftwareDecision.product.in_(list(by_key)),
        )
    )
    for dec in rows:
        product = by_key.get(dec.product)
        if product is not None:
            product.previous = "review" if dec.needs_review else dec.decision


def _resolve(product, rule, decision, acknowledged, corrected, today, reviewer):
    product.override = decision is not None and decision.mode == "product"
    product.independent = decision is not None
    product.protected = bool(decision and (product.override or decision.outcome != "approved"))
    effective = decision or rule
    # A fresh catalogue approval can renew this product under an older approval rule.
    # It must never weaken a denial, a condition or an individual portfolio decision.
    renewed = rule is not None and rule.outcome == "approved" and corrected > rule.mapping_revision
    if not decision and product.previous and (not rule or product.previous != "approved" or renewed):
        product.outcome = product.previous
        # Catalogue decisions already reflect needs_review. Only portfolio revisions below
        # need a separate comparison against the last correction.
        if product.evidence and product.evidence != product.previous:
            product.outcome = "review"
        product.explanation = "Needs review" if product.outcome == "review" else "Recorded catalogue decision"
        product.independent = product.protected = product.outcome != "approved"
        return
    if not effective:
        if product.evidence:
            product.explanation = "Earlier evidence has no use context. Review it before deciding."
        return
    if decision is None:
        product.new = product.key not in acknowledged
    product.outcome = effective.outcome
    product.explanation = MODES[effective.mode]
    if reviewer:
        product.explanation += f" · {effective.reason}"
    if effective.outcome == "conditional":
        product.explanation += f" · Review by {effective.review_date.isoformat()}"
        if reviewer:
            product.explanation += f" · {effective.conditions} · Owner {effective.owner}"
        if effective.review_date < today:
            product.outcome = "review"
            product.explanation += " · Conditions expired"
    if corrected > effective.mapping_revision:
        product.outcome = "review"
        product.explanation += " · Product identity changed"
    if product.evidence and product.outcome != "review":
        local = "approved" if product.outcome == "conditional" else product.outcome
        if product.evidence != local:
            product.outcome = "review"
            product.explanation += " · Conflicting evidence requires review"


def _apply_revisions(db, scope, profiles, context, delivery, corrected, history, *, unseen=False):
    """Fold revisions in order. A cleared override resumes inheritance. A hold is a decision."""
    rules, decisions, acknowledged = {}, {}, {}
    reviewer = _reviewer(db, scope)
    today = today_utc()
    last = 0
    query = (select(PortfolioRevision, AuditEvent.actor, AuditEvent.at)
             .join(AuditEvent, PortfolioRevision.audit_id == AuditEvent.id)
             .where(PortfolioRevision.company_id == scope.company, PortfolioRevision.context == context,
                    PortfolioRevision.delivery == delivery).order_by(PortfolioRevision.id))
    histories, labels = {}, {}
    # An individual decision follows its product when a publisher is linked or unlinked.
    visible = {}
    if reviewer and history:
        for profile in profiles.values():
            for product in profile.products:
                visible.setdefault(product.key, {})[profile.key] = product.title
    for rev, actor, at in db.execute(query.execution_options(yield_per=200)):
        last = rev.id
        if unseen:
            for product_key in rev.products:
                title, publisher = (rev.product_labels or {}).get(
                    product_key, ("Reviewed product " + product_key[:12], "Earlier review"))
                labels[product_key] = (rev.profile, title, publisher)
        if rev.mode == "standing":
            rules[rev.profile] = rev
            acknowledged[rev.profile] = set(rev.products)
        elif rev.mode == "remove":
            rules.pop(rev.profile, None)
        elif rev.mode == "acknowledge":
            acknowledged.setdefault(rev.profile, set()).update(rev.products)
        else:
            for key in rev.products:
                if rev.mode == "clear":
                    decisions.pop(key, None)
                else:
                    decisions[key] = rev
        if reviewer and history:
            result = f" · {OUTCOMES[rev.outcome]}" if rev.outcome else ""
            entry = (f"{at:%d %b %Y %H:%M} UTC · {actor} · {CONTEXTS[context]} · {DELIVERIES[delivery]}"
                     f" · {MODES[rev.mode]} ({len(rev.products)}){result} · {rev.reason}")
            destinations = {rev.profile}
            if rev.mode in {"selected", "all", "product", "clear"}:
                for key in rev.products:
                    destinations.update(visible.get(key, {}))
            for destination in destinations:
                names = [visible[key][destination] for key in rev.products if destination in visible.get(key, {})]
                detail = ", ".join(names[:5])
                if len(names) > 5:
                    detail += f" and {len(names) - 5} more"
                histories.setdefault(destination, []).append(f"{entry} · {detail}" if detail else entry)
    if unseen:
        current = {p.key for profile in profiles.values() for p in profile.products}
        for product_key in labels.keys() - current:
            key, title, publisher = labels[product_key]
            if product_key in decisions or key in rules:
                supplier_id = int(key[2:]) if key.startswith("s-") else None
                profile = profiles.setdefault(key, Profile(key, publisher, supplier_id))
                profile.products.append(Product(product_key, title))
    managed: dict[str, tuple[str, str]] = {}
    if delivery != "saas":
        _catalogue_decision_evidence(db, scope, profiles)
    elif context == "internal":
        from app.platform import extensions

        project = extensions.load().capability("saas.entra_projection")
        if callable(project):
            managed = project(db, scope, context)
    for profile in profiles.values():
        rule = profile.standing = None if delivery == "saas" else rules.get(profile.key)
        profile.history = histories.get(profile.key, [])[::-1]
        modes = set()
        for product in profile.products:
            decision = None if product.unscoped else decisions.get(product.key)
            if decision:
                modes.add(decision.mode)
            _resolve(product, rule, decision, acknowledged.get(profile.key, set()),
                     corrected.get(product.key, 0), today, reviewer)
            # A live product decision, including a hold or refusal, always wins.
            if decision is None and not product.unscoped and product.key in managed:
                product.outcome, product.explanation = managed[product.key]
            profile.counts[product.outcome] += 1
            if rule and product.independent:
                profile.exceptions += 1
        if rule:
            profile.rule = MODES["standing"]
            profile.standing_outcome = "review" if rule.review_date and rule.review_date < today else rule.outcome
        elif modes:
            profile.rule = MODES["all" if modes == {"all"} else "selected"]
        if reviewer:
            profile.version = digest(scope.company, context, delivery, profile.key, profile.name,
                                     last, profile.mapping_revision, profile.link_revision, today.isoformat(),
                                     sorted(profile.links.items()), sorted(profile.publishers),
                                     [(p.key, p.title, p.evidence, p.previous, sorted(p.devices)) for p in profile.products])
            if managed:
                applied = [(p.key, managed[p.key]) for p in profile.products if p.key in managed]
                if applied:
                    profile.version = digest(profile.version, applied)


def publisher_keys(db, scope):
    """Company-confirmed aliases only. Unmapped strings retain their own normalised digest."""
    if not scope.allowed():
        return {}
    return {row.lookup: digest(row.target or row.lookup) for row in db.scalars(select(SoftwareMapping).where(
        SoftwareMapping.company_id == scope.company, SoftwareMapping.kind == "publisher").order_by(SoftwareMapping.id))}


def saas_profiles(db, scope, context, rows, *, history):
    """Rows have passed company and asset checks. A supplier is the reviewed operator here."""
    profiles, grouped = {}, {}
    ids = {r.supplier_id for r in rows if r.supplier_id and r.product}
    names = dict(db.execute(select(Supplier.id, Supplier.name).where(Supplier.id.in_(ids))).all()) if ids else {}
    for row in rows:
        if row.supplier_id not in names or not row.product:
            continue
        key = f"s-{row.supplier_id}"
        if key not in profiles:
            profiles[key] = Profile(key, names[row.supplier_id], row.supplier_id, roles=["Service operator"])
        profile = profiles[key]
        if row.product not in grouped:
            title = " · ".join(filter(None, (row.title, row.tenant_id, row.workspace_id)))
            grouped[row.product] = Product(row.product, title, unscoped=not (row.tenant_id or row.workspace_id))
            profile.products.append(grouped[row.product])
        product = grouped[row.product]
        product.ai.add(row.ai)
        if row.asset_id is not None:
            product.devices.add(row.asset_id)
            profile.devices.add(row.asset_id)
    for profile in profiles.values():
        profile.products.sort(key=lambda p: (p.title.casefold(), p.key))
    if profiles:
        _apply_revisions(db, scope, profiles, context, "saas", {}, history)
    return profiles


def directory(db, scope, context="internal", delivery="installed", *, history=True,
              include_unseen=False, collect=None, items=None):
    """One projection for the tabs, search, totals, device links, previews and saves.

    ``items`` supplies installed evidence the caller has already read. ``collect`` receives it one observation at a
    time."""
    if context not in CONTEXTS or delivery not in DELIVERIES:
        raise ValueError("Choose a supported use context and delivery type.")
    if not scope.allowed():
        return {}
    # Reconciliation is a separate action. Its unmatched rows never enter a supplier portfolio.
    if delivery == "saas":
        from app.connectors.services import saas_store

        linked = replace(scope, reconcile=False)
        rows = tuple(saas_store.load(db, linked).evidence(db, linked))
        if collect is not None:
            collect.extend(rows)
        return saas_profiles(db, scope, context, rows, history=history)
    mappings = db.scalars(select(SoftwareMapping).where(
        SoftwareMapping.company_id == scope.company).order_by(SoftwareMapping.id))
    corrected, aliases = {}, {}
    latest = {}
    revision = 0
    for mapping in mappings:
        revision = mapping.id
        latest[mapping.kind, mapping.lookup] = mapping
        if mapping.kind == "publisher":
            aliases[mapping.lookup] = mapping.target
        for key in mapping.detail.get("products", []):
            corrected[key] = revision
    names = {(m.kind, m.target): m.detail["label"] for m in latest.values()
             if m.target and m.detail.get("label")}
    links = {}
    for row, name in db.execute(select(PublisherLink, Supplier.name).join(Supplier).where(
            PublisherLink.company_id == scope.company).execution_options(populate_existing=True)):
        links[row.publisher, row.role] = (row.supplier_id, name, row.audit_id)
    profiles, grouped = {}, {}
    if items is None:
        read = catalogue.evidence if collect is not None else catalogue.grouped
        items = read(db, replace(scope, reconcile=False))
    for item in items:
        if collect is not None:
            collect.append(item)
        obs = item.observation
        raw = catalogue.normal(obs.publisher)
        if not raw or not item.asset_ids:
            continue
        canonical = aliases.get(raw) or raw
        publisher = digest(canonical)
        display = names.get(("publisher", canonical)) or aliases.get(raw) or obs.publisher.strip()
        supplier_id, name, _ = links.get((publisher, "publisher"), (None, None, None))
        key = f"s-{supplier_id}" if supplier_id else f"p-{publisher}"
        if key not in profiles:
            profiles[key] = Profile(key, name or display, supplier_id,
                                    mapping_revision=revision)
            grouped[key] = {}
        profile = profiles[key]
        if publisher not in profile.publishers:
            profile.publishers[publisher] = display
            for role in ROLES:
                if target := links.get((publisher, role)):
                    profile.link_revision = max(profile.link_revision, target[2])
                    profile.links[publisher, role] = target[0]
                    if role != "publisher":
                        label = f"{ROLES[role]} · {target[1]}"
                        profile.link_labels[publisher, role] = label
                        if label not in profile.roles:
                            profile.roles.append(label)
        title = " · ".join(filter(None, (names.get(("product", item.product), obs.title), obs.edition, obs.platform)))
        product = grouped[key].setdefault(item.product, Product(item.product, title, evidence=item.decision))
        profile.publisher_devices.setdefault(publisher, set()).update(item.asset_ids)
        product.devices.update(item.asset_ids)
        profile.devices.update(item.asset_ids)
    for key, profile in profiles.items():
        profile.products = sorted(grouped[key].values(), key=lambda p: (p.title.casefold(), p.key))
    _apply_revisions(db, scope, profiles, context, delivery, corrected, history,
                     unseen=include_unseen and scope.unrestricted and scope.identity == "person"
                     and access.current(db) is None)
    return profiles


def has_links(db, supplier_id):
    return (db.scalar(select(PublisherLink.id).where(PublisherLink.supplier_id == supplier_id).limit(1)) is not None
            or db.scalar(select(SaasService.id).where(SaasService.operator_id == supplier_id).limit(1)) is not None)


def link(db, scope, publisher_key, supplier_id, role, *, actor, reason, version,
         context="internal", delivery="installed"):
    """Changing a relationship never edits a supplier, contract, source record or approval."""
    _prepare(db, scope, actor, reason, lock=True)
    if role not in ROLES:
        raise ValueError("Choose a publisher, reseller or service operator.")
    profiles = directory(db, scope, context, delivery, history=False)
    profile = next((p for p in profiles.values() if publisher_key in p.publishers), None)
    _check(profile, version)
    if supplier_id is not None and (type(supplier_id) is not int or not 0 < supplier_id <= 2147483647
                                    or not db.get(Supplier, supplier_id)):
        raise LookupError("Choose an existing supplier.")
    current = db.scalar(select(PublisherLink).where(
        PublisherLink.company_id == scope.company, PublisherLink.publisher == publisher_key,
        PublisherLink.role == role))
    before = current.supplier_id if current else None
    if before == supplier_id:
        raise ValueError("Choose a different relationship.")
    changes = {"supplier_id": [before, supplier_id], "publisher": [None, profile.publishers[publisher_key]],
               "company_id": [None, scope.company], "role": [None, role], "reason": [None, reason.strip()]}
    event = audit.record(db, actor, "update", "publisher_link", supplier_id or before,
                         f"{ROLES[role]} relationship changed for company {scope.company}", changes)
    if supplier_id is None:
        db.delete(current)
    else:
        if current is None:
            current = PublisherLink(company_id=scope.company, publisher=publisher_key, role=role)
            db.add(current)
        current.supplier_id = supplier_id
        current.audit_id = event.id
    db.flush()


def _targets(profile, mode, products):
    visible = {p.key: p for p in profile.products}
    selected = set(products)
    if mode not in MODES or selected - visible.keys():
        raise ValueError("Choose a valid action and products from this portfolio.")
    if mode in {"standing", "remove"} and not profile.supplier_id:
        raise ValueError("Link this publisher to a supplier before setting a standing rule.")
    if mode == "remove" and not profile.standing:
        raise ValueError("There is no standing rule to remove.")
    if mode in {"standing", "remove", "all"}:
        return profile.products
    if not selected or (mode != "selected" and len(selected) != 1):
        raise ValueError("Select products for a bulk decision or one product for an individual change.")
    chosen = [p for p in profile.products if p.key in selected]
    if mode == "clear" and not chosen[0].independent:
        raise ValueError("Select a product with an override.")
    if mode == "acknowledge" and not chosen[0].new:
        raise ValueError("Select a product marked New since approval.")
    return chosen


def _condition_date(conditions, owner, review_date):
    if not conditions.strip() or not owner.strip() or not review_date:
        raise ValueError("Enter the conditions, owner and review date.")
    if len(conditions) > 2000 or len(owner) > 254:
        raise ValueError("Use up to 2,000 characters for conditions and 254 for the owner.")
    try:
        due = date.fromisoformat(review_date)
    except ValueError:
        raise ValueError("Enter a valid review date.") from None
    if due < today_utc():
        raise ValueError("Choose a review date from today onwards.")
    return due


def decide(db, scope, key, context, delivery, *, actor, reason, version, mode, outcome, products,
           conditions="", owner="", review_date="", apply=False):
    """Preview by default, then verify the same snapshot under a company lock on confirmation."""
    _prepare(db, scope, actor, reason, lock=apply)
    profile = directory(db, scope, context, delivery, history=False).get(key)
    _check(profile, version)
    if delivery == "saas" and mode in {"standing", "acknowledge", "remove"}:
        raise ValueError("Review the specific tenants or workspaces.")
    targets = _targets(profile, mode, products)
    if any(p.unscoped for p in targets):
        raise ValueError("Verify a tenant or workspace before deciding.")
    if mode in {"remove", "clear", "acknowledge"}:
        outcome = None
    elif outcome not in OUTCOMES:
        raise ValueError("Choose a decision.")
    due = _condition_date(conditions, owner, review_date) if outcome == "conditional" else None
    changes, affected, before = [], [], {}
    for product in targets:
        keep = ((mode in {"selected", "all"} and product.protected)
                or (mode in {"standing", "remove"} and product.independent))
        if keep:
            after = "Keep product decision"
        elif mode == "acknowledge":
            after = "Acknowledge without changing the decision"
        elif mode == "clear":
            after = "Return to the standing rule" if profile.standing else "Needs review"
            if delivery == "saas" and context == "internal":
                from app.platform import extensions
                from app.platform.services import entitlements

                if (entitlements.active_can_write(entitlements.INTELLIGENCE)
                        and extensions.load().capability("saas.entra_reviewed")):
                    after = "Recheck any Entra policy or return to review"
        elif mode == "remove":
            after = "Needs review"
        else:
            after = OUTCOMES[outcome]
            if product.evidence and product.evidence != ("approved" if outcome == "conditional" else outcome):
                after = "Needs review (conflicting evidence)"
        changes.append(f"{product.title} · {OUTCOMES[product.outcome]} → {after}")
        if not keep or mode == "standing":
            affected.append(product.key)
            before[product.key] = product.outcome
    if mode == "standing":
        changes.append(f"Future products will inherit {OUTCOMES[outcome]} in this scope.")
    if not affected and mode in {"all", "selected"}:
        raise ValueError("All selected products have protected decisions. Set a product override to change one.")
    if not apply:
        return changes
    detail = {"company_id": scope.company, "context": context, "delivery": delivery, "profile": key,
              "mode": mode, "reason": reason.strip(), "outcome": outcome, "products": affected,
              "conditions": conditions.strip() if due else None, "owner": owner.strip() if due else None,
              "review_date": due.isoformat() if due else None}
    event = audit.record(db, actor, mode, "portfolio_decision", profile.supplier_id,
                         f"{MODES[mode]} · {profile.name} · {scope.company} · {context} · {delivery}",
                         {**audit.diff({}, detail), "previous_outcomes": [before, None]})
    db.add(PortfolioRevision(**{**detail, "review_date": due}, audit_id=event.id,
                             product_labels={p.key: [p.title, profile.name] for p in targets if p.key in before},
                             mapping_revision=profile.mapping_revision))
    db.flush()
    if delivery == "saas":
        from app.platform import extensions

        reviewed = extensions.load().capability("saas.entra_reviewed")
        if callable(reviewed):
            reviewed(db, scope.company, actor=actor, products=set(affected))
    return changes
