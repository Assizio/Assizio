"""Company-wide installed name corrections. Only observed names can be grouped."""
from dataclasses import replace

from sqlalchemy import select

from app.connectors.services import software_catalogue as catalogue
from app.connectors.services.software_inventory import digest
from app.models import Company, SoftwareMapping
from app.platform.services import access, audit, permissions


class Changed(Exception):
    """The reviewer must preview current evidence again."""


def permitted(db, scope, user):
    return (scope.allowed() and scope.identity == "person" and scope.unrestricted
            and access.current(db) is None and permissions.can(db, user, "assets", "edit")
            and permissions.can(db, user, "suppliers", "edit"))


def _latest(db, company):
    rows = db.scalars(select(SoftwareMapping).where(SoftwareMapping.company_id == company)
                      .order_by(SoftwareMapping.id))
    return {(row.kind, row.lookup): row for row in rows}


def current(db, scope, product, mappings=None):
    """A publisher alias remains reversible from its other products if the original one disappears."""
    if mappings is None:
        mappings = _latest(db, scope.company)
    active = [row for row in mappings.values() if row.target and row.detail.get("anchor")
              and row.kind in {"publisher", "product"}]
    if not active:
        return []
    publishers = set()
    for row in catalogue.grouped(db, scope, installations=False):
        if row.product == product and row.match != "unknown":
            raw = catalogue.normal(row.observation.publisher)
            alias = mappings.get(("publisher", raw))
            publishers.add(alias.target if alias and alias.target else raw)
    return [row for row in active if row.detail.get("publisher") in publishers
            and (row.kind == "publisher" or row.target == product)]


def _match(db, scope, product, kind, name, mappings):
    """Resolve typed text against the same visible inventory as the product page, never a submitted key."""
    if kind not in {"product", "publisher"} or not name or len(name) > 300 or "\x00" in name:
        raise ValueError("Enter a discovered product or publisher name of up to 300 characters.")
    rows = catalogue.grouped(db, scope, installations=False)
    anchor = next((row.observation for row in rows if row.product == product and row.match == "exact"), None)
    if not anchor:
        raise ValueError("Choose a product with a currently observed name and publisher.")
    normal = catalogue.normal
    publisher = normal(anchor.publisher)
    if kind == "product":
        target = product
        label = anchor.title
        lookup = catalogue.product_key(publisher, name, anchor.edition, anchor.platform)
        source = next((row.observation for row in rows if row.product == lookup and row.match == "exact"), None)
        if not source:
            raise ValueError("Enter a title recorded for this publisher, edition and platform.")
        original = source.title
    else:
        target = publisher
        label = anchor.publisher
        lookup = normal(name)
        source = next((row.observation for row in rows
                       if normal(row.observation.publisher) == lookup and row.match == "exact"), None)
        if not source:
            raise ValueError("Enter a publisher name recorded for this company.")
        original = source.publisher
        if any(row.kind == "product" and row.target and row.detail.get("publisher") in {publisher, lookup}
               for row in mappings.values()):
            raise ValueError("Undo product corrections for these publishers before grouping their names.")
    if (kind, lookup) in mappings and mappings[kind, lookup].target:
        raise ValueError("Undo the existing correction for this name first.")
    return lookup, target, dict(original=original, label=label, publisher=publisher, anchor=product)


def review(db, scope, user, product, proposal, *, expected=None):
    """Resolve the proposed change again on confirmation. Reject even equal-sized evidence replacements."""
    if not permitted(db, scope, user):
        raise PermissionError
    if expected is not None:
        db.execute(select(Company.id).where(Company.id == scope.company).with_for_update())
    mappings = _latest(db, scope.company)
    revision = max((row.id for row in mappings.values()), default=0)
    kind, name, undo = proposal
    if undo:
        saved = next((row for row in current(db, scope, product, mappings) if str(row.id) == undo), None)
        if not saved:
            raise Changed
        kind, lookup, target = saved.kind, saved.lookup, None
        display = {key: saved.detail[key] for key in ("original", "label", "publisher", "anchor")}
    else:
        lookup, target, display = _match(db, scope, product, kind, name, mappings)

    def version(detail):
        return digest(revision, kind, lookup, target, detail)

    def confirm(detail):
        if expected != version(detail):
            raise Changed

    detail = catalogue.change(db, replace(scope, review=True, reconcile=True), kind, lookup, target,
                              actor=user.email, apply=expected is not None, labels=display, confirm=confirm)
    if not detail["observations"] and not undo:
        raise ValueError("Choose another discovered name. This change affects no observations.")
    if expected is not None:
        audit.record(db, user.email, "update", "software", None,
                     ("Undid" if undo else "Applied") + f" a {kind} name correction for company {scope.company}",
                     changes={"mapping": [lookup, target]})
    return dict(detail, kind=kind, undo=bool(undo), version=version(detail))
