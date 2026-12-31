"""Count scoped product exceptions without building the device catalogue on Home."""
from sqlalchemy import select

from app.connectors.services import software_catalogue as catalogue
from app.models import PublisherLink, SoftwareDecision, SoftwareMapping, SoftwareObservation
from app.register.services import software_query, supplier_policy as policy


def exception_count(db, scope):
    if not scope.allowed():
        return 0
    rules, corrected = {}, {}
    for item in db.scalars(select(SoftwareMapping).filter_by(company_id=scope.company).order_by(SoftwareMapping.id)):
        rules[item.kind, item.lookup] = item.target
        for product in item.detail.get("products", ()):
            corrected[product] = item.id
    links = dict(db.execute(select(PublisherLink.publisher, PublisherLink.supplier_id).filter_by(
        company_id=scope.company, role="publisher")).all())
    all_decisions = db.execute(
        select(SoftwareDecision.product, SoftwareDecision.decision, SoftwareDecision.needs_review).filter_by(
            company_id=scope.company
        )
    ).all()
    decisions = {prod: dec for prod, dec, needs_rev in all_decisions if not needs_rev}

    # Leave installed scope, tag limits and company joins in the membership query.
    # Device, version and observation timestamps do not distinguish a product here.
    obs = SoftwareObservation
    query = catalogue.membership(db, scope).with_only_columns(
        obs.integration_id, obs.application_id, obs.publisher, obs.title, obs.edition, obs.platform
    ).distinct().execution_options(yield_per=256)
    unknown, profiles, seen = set(), {}, set()
    for row in db.execute(query):
        product, match = catalogue._resolve(row, rules)
        if match == "unknown":
            unknown.add(product)
            continue
        publisher = catalogue.normal(row.publisher)
        publisher = catalogue.digest(rules.get(("publisher", publisher)) or publisher)
        supplier = links.get(publisher)
        key = f"s-{supplier}" if supplier else f"p-{publisher}"
        if (key, product) in seen:
            continue
        seen.add((key, product))
        if key not in profiles:
            profiles[key] = policy.Profile(key, "", supplier)
        # A named supplier is required before a request can be matched by title.
        title = " · ".join(filter(None, (row.title, row.edition, row.platform))) if supplier else ""
        profiles[key].products.append(policy.Product(product, title, evidence=decisions.get(product)))
    policy._apply_revisions(db, scope, profiles, "internal", "installed", corrected, False)
    outcomes = {}
    for profile in profiles.values():
        for item in profile.products:
            if outcomes.setdefault(item.key, item.outcome) != item.outcome:
                outcomes[item.key] = "review"
    # Match software_query.products(): a company's direct SoftwareDecision takes precedence over supplier revisions.
    for prod, dec, needs_rev in all_decisions:
        if prod in outcomes:
            outcomes[prod] = "review" if needs_rev else dec
    return len(unknown - outcomes.keys()) + sum(value in software_query.EXCEPTIONS for value in outcomes.values())
