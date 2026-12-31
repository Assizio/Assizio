"""Shared company-scoped installed software projection, before pagination or export."""
from dataclasses import dataclass, field, replace
from datetime import datetime
import re

from fastapi import HTTPException
from sqlalchemy import select

from app.connectors.services import freshness, software_catalogue as catalogue
from app.constants import INACTIVE_STAGES
from app.models import Asset, Integration, SoftwareDecision, SoftwareSnapshot, User
from app.platform.services import permissions
from app.register.services import supplier_directory, supplier_policy as policy

EXCEPTIONS = {"denied", "review"}
KINDS = {"application": "Application", "runtime": "Runtime", "component": "Operating system component",
         "update": "Update", "unknown": "Unknown"}


def category(title, known):
    if not known:
        return "unknown"
    name = catalogue.normal(title)
    for kind, pattern in (("runtime", r"\b(runtime|redistributable|jre|framework)\b"),
                          ("update", r"\b(update|patch|hotfix|kb[0-9]+)\b"),
                          ("component", r"\b(driver|operating system|system component|language pack)\b")):
        if re.search(pattern, name):
            return kind
    return "application"


@dataclass
class Observation:
    asset_id: int
    source: str
    version: str | None
    observed: datetime | None
    imported: datetime
    state: str
    tag: str
    hostname: str
    assigned: str | None
    person_id: int | None  # the assigned user, else the owner, of an active asset

    # One observation read as a Tally of one, so a Product counts either kind of row the same way.
    count = 1

    @property
    def asset_ids(self):
        return (self.asset_id,)

    @property
    def people_ids(self):
        return (self.person_id,)


@dataclass
class Tally:
    """The visible observations of one product that share a connection, version and import time.

    Lists and counts use these instead of one Observation per installation. They carry no device tag or name, so a
    view that filters or shows devices reads Observations."""
    asset_ids: list[int]
    people_ids: list[int | None]
    source: str
    version: str | None
    imported: datetime
    state: str
    asset_id: int  # the highest of asset_ids, whose observed time this is
    observed: datetime | None
    tag = hostname = ""

    @property
    def count(self):
        return len(self.asset_ids)


@dataclass
class Product:
    key: str
    title: str
    publisher: str
    profile: str | None
    supplier_id: int | None
    kind: str
    outcome: str = "review"
    explanation: str = "Publisher unverified"
    new: bool = False
    rows: list[Observation | Tally] = field(default_factory=list)
    pre_install: bool = False

    @property
    def devices(self):
        return set().union(*(r.asset_ids for r in self.rows))

    @property
    def observations(self):
        return sum(r.count for r in self.rows)

    @property
    def people(self):
        return len({person for r in self.rows for person in r.people_ids if person})

    @property
    def sources(self):
        return sorted({r.source for r in self.rows}, key=str.casefold)


def reader(db, user, params):
    if (not isinstance(user, User) or not user.id or (user.id < 0 and user.company_id is None)
            or not user.is_active or not permissions.can(db, user, "assets")):
        raise HTTPException(403, "An authorised asset reader is required.")
    scope = supplier_directory.scope_for_user(db, user, params.get("company_id", user.company_id),
                                              require_supplier=False)
    return replace(scope, reconcile=False, review=False)


def has_feed(db, scope):
    return db.scalar(select(SoftwareSnapshot.id).join(Integration).where(
        SoftwareSnapshot.company_id == scope.company, Integration.company_id == scope.company,
        SoftwareSnapshot.complete.is_(True)).limit(1)) is not None


def _sources(db, scope, items, now):
    ids = {i.observation.integration_id for i in items}
    if not ids:
        return {}
    tools = {s.integration_id: s for s in freshness.for_scope(db, scope, now=now)}
    latest, complete = {}, {}
    for row in db.execute(select(SoftwareSnapshot.integration_id, SoftwareSnapshot.complete,
                                 SoftwareSnapshot.imported_at, SoftwareSnapshot.id).distinct(SoftwareSnapshot.integration_id,
                                                                        SoftwareSnapshot.complete).where(
            SoftwareSnapshot.company_id == scope.company, SoftwareSnapshot.integration_id.in_(ids))
            .order_by(SoftwareSnapshot.integration_id, SoftwareSnapshot.complete, SoftwareSnapshot.id.desc())):
        if row.integration_id not in latest or row.id > latest[row.integration_id].id:
            latest[row.integration_id] = row
        if row.complete:
            complete.setdefault(row.integration_id, row.imported_at)
    result = {}
    for source in db.scalars(select(Integration).where(Integration.company_id == scope.company, Integration.id.in_(ids))):
        tool = tools.get(source.id)
        status = source.last_status
        if source.id in latest and not latest[source.id].complete and status not in ("error", "running"):
            status = "partial"
        state = freshness.import_state(status, complete.get(source.id), tool.cutoff) if tool else "unknown"
        result[source.id] = (source.name or source.kind, state)
    return result


def products(db, scope, context="internal", delivery="installed", *, people=False, now=None, unseen=False,
             collect=None, profiles=None, compact=False, memo=None, only=None):
    """``compact`` gives Tally rows. ``memo`` is a dict that lets one request read the evidence only once.

    ``only`` returns that one product, if visible, and reads installations for it alone. Every identity is still
    read, because a mapping or a second publisher can change the product's name and outcome."""
    if not scope.allowed():
        return []
    scope = replace(scope, reconcile=False, review=False)
    compact = compact and collect is None
    if only is not None and collect is None and delivery != "saas":
        identities = catalogue.grouped(db, scope, installations=False)
        visible = policy.directory(db, scope, context, delivery, history=False, include_unseen=unseen,
                                   items=identities)
        titles = {item.observation.title for item in identities if item.product == only}
        evidence = [item for item in catalogue.evidence(db, scope, titles=titles)
                    if item.product == only] if titles else []
    elif compact and delivery != "saas":
        memo = {} if memo is None else memo
        key = "evidence", scope.company
        if key not in memo:
            memo[key] = catalogue.grouped(db, scope, by=("version", "imported_at"), observed=True)
        evidence = memo[key]
        visible = policy.directory(db, scope, context, delivery, history=False, include_unseen=unseen, items=evidence)
    else:
        evidence = []
        visible = policy.directory(db, scope, context, delivery, history=False, collect=evidence,
                                   include_unseen=unseen)
    if collect is not None:
        collect.extend(evidence)
    if profiles is not None:
        profiles.update(visible)
    result = {}
    for profile in visible.values():
        for product in profile.products:
            p = result.setdefault(product.key, Product(product.key, product.title, profile.name, profile.key,
                                                       profile.supplier_id, category(product.title, True),
                                                       product.outcome, product.explanation, product.new))
            if p.profile != profile.key:
                p.profile = p.supplier_id = None
                p.publisher = "Multiple publishers"
                if p.outcome != product.outcome:
                    p.outcome, p.explanation = "review", "Conflicting publisher decisions"
    if only is not None:
        result = {key: product for key, product in result.items() if key == only}
    # The company's own recorded decision on a product outranks the supplier policy outcome.
    # Pre-install decisions (recorded before any device reports the software) also appear in the catalogue
    # for unrestricted company readers so approvals and refusals exist before installation.
    dec_query = select(SoftwareDecision).where(SoftwareDecision.company_id == scope.company)
    if only is not None:
        dec_query = dec_query.where(SoftwareDecision.product == only)
    for d in db.scalars(dec_query):
        if d.product in result:
            result[d.product].outcome = "review" if d.needs_review else d.decision
            result[d.product].explanation = "Needs review" if d.needs_review else "Recorded company decision"
            if d.supplier_id and not result[d.product].supplier_id:
                result[d.product].supplier_id = d.supplier_id
        elif d.pre_install and delivery != "saas" and scope.unrestricted and d.title:
            result[d.product] = Product(
                d.product,
                d.title,
                d.publisher or "Pre-install catalogue",
                None,
                d.supplier_id,
                category(d.title, True),
                "review" if d.needs_review else d.decision,
                "Needs review" if d.needs_review else "Pre-installation catalogue decision",
                pre_install=True,
            )
    sources = _sources(db, scope, evidence, now)
    ids = set().union(*(item.asset_ids for item in evidence))
    query = select(Asset.id, Asset.asset_tag, Asset.hostname, Asset.assigned_user_id, Asset.owner_id,
                   Asset.lifecycle_stage).where(
        Asset.id.in_(ids), Asset.company_id == scope.company)
    seen_assets = {} if memo is None else memo.setdefault(("assets", scope.company), {})
    if ids - seen_assets.keys():
        seen_assets.update((a.id, a) for a in db.execute(query))
    assets = {ident: seen_assets[ident] for ident in ids if ident in seen_assets}
    person = {a.id: None if a.lifecycle_stage in INACTIVE_STAGES else a.assigned_user_id or a.owner_id
              for a in assets.values()}
    assigned = {}
    if people:
        assigned = dict(db.execute(select(User.id, User.display_name).where(
            User.id.in_({a.assigned_user_id for a in assets.values() if a.assigned_user_id}),
            User.company_id == scope.company)).all())
    def product_of(item):
        return result.setdefault(item.product, Product(item.product, item.observation.title, "Unknown", None, None,
                                                       "unknown"))

    for item in evidence:
        obs = item.observation
        if isinstance(item, catalogue.Group):
            seen = [(ident, when) for ident, when in zip(item.asset_ids, item.observed) if ident in assets]
            if not seen or obs.integration_id not in sources:
                continue
            devices = [ident for ident, _ in seen]
            last, observed = max(seen, key=lambda pair: pair[0])
            source, state = sources[obs.integration_id]
            product_of(item).rows.append(Tally(devices, [person[ident] for ident in devices], source, obs.version,
                                               obs.imported_at, state, last, observed))
            continue
        asset = assets.get(item.asset_id)
        if not asset or obs.integration_id not in sources:
            continue
        source, state = sources[obs.integration_id]
        product_of(item).rows.append(Observation(
            asset.id, source, obs.version, obs.observed_at, obs.imported_at, state, asset.asset_tag,
            asset.hostname or "", assigned.get(asset.assigned_user_id), person[asset.id]))
    return sorted(result.values(), key=lambda p: (p.title.casefold(), p.publisher.casefold(), p.key))


def names(db, scope):
    """The installed products with visible evidence, to match by name: key, title and publisher as ``products``
    gives them, in its order, without reading installations."""
    if not scope.allowed():
        return []
    scope = replace(scope, reconcile=False, review=False)
    evidence = catalogue.grouped(db, scope, installations=False)
    result = {}
    for profile in policy.directory(db, scope, history=False, items=evidence).values():
        for product in profile.products:
            publisher = result.get(product.key, (product.title, profile.name, profile.key))
            if publisher[2] != profile.key:
                publisher = (publisher[0], "Multiple publishers", publisher[2])
            result[product.key] = publisher
    # Evidence with no publisher has no profile. It is still listed, as Unknown.
    for item in evidence:
        result.setdefault(item.product, (item.observation.title, "Unknown", None))
    return sorted((Product(key, title, publisher, None, None, "application")
                   for key, (title, publisher, _) in result.items()),
                  key=lambda p: (p.title.casefold(), p.publisher.casefold(), p.key))


def exceptions(db, user):
    scope = reader(db, user, {})
    if not has_feed(db, scope):
        return None
    return [p for p in products(db, scope) if p.rows and p.outcome in EXCEPTIONS]


def filtered(items, params, *, report=False):
    tab = params.get("tab", "discovered")
    decision = params.get("decision", "")
    state = params.get("freshness", "")
    kind = params.get("kind", "")
    missing = params.get("unknown_version", "")
    version = params.get("version", "")
    new = params.get("new", "")
    if (tab not in {"approved", "discovered"} or decision not in {"", "exceptions", *policy.OUTCOMES}
            or state not in {"", "stale", *freshness.LABELS} or kind not in {"", *KINDS}
            or missing not in {"", "1"} or new not in {"", "1"} or (missing and version)):
        raise HTTPException(400, "Choose compatible software filters.")
    q, publisher, device = (catalogue.normal(params.get(k)) for k in ("q", "publisher", "device"))
    source = params.get("source")
    device_id = params.get("asset_id")
    result, omitted = [], 0
    for p in items:
        if report and p.outcome not in EXCEPTIONS:
            continue
        if tab == "approved" and p.outcome in EXCEPTIONS:
            continue
        if decision and (p.outcome not in EXCEPTIONS if decision == "exceptions" else p.outcome != decision):
            continue
        if (new and not p.new) or q not in catalogue.normal(p.title) or publisher not in catalogue.normal(p.publisher):
            continue
        rows = [r for r in p.rows if (not version or r.version == version) and (not missing or not r.version)
                and (not source or catalogue.normal(source) == catalogue.normal(r.source))
                and (not state or r.state == state or state == "stale" and r.state != "current")
                and (not device_id or str(r.asset_id) == device_id)
                and device in catalogue.normal(f"{r.tag} {r.hostname}")]
        if not rows and (
            report
            or any((version, missing, source, state, device_id, device))
            or (tab != "approved" and not p.pre_install)
        ):
            continue
        if kind and p.kind != kind:
            omitted += 1
            continue
        result.append(replace(p, rows=rows))
    return result, omitted
