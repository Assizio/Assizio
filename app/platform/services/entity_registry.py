"""The entity registry (3.11.0, #521 Phase 2, Scalability Contract #2). FINAL for Slice 2A.

Every entity type the relationship graph (app/register/models.py EntityLink) and the query spine know is declared here
once: its key, its label, the model behind it, the company column it is tenant-scoped by, the rows of that model it
covers, the page that shows one, how the Explorer draws it, and the hooks later slices fill in (2C: search and risk).
Code that needs to tell entity types apart looks them up here, never in an ``if kind == "asset"`` chain.

Rules:
- ``ENTITY_TYPES`` in app/constants.py is the closed list; ``REGISTRY`` has exactly one entry per key, in that order.
- A certificate is an ``Asset`` in the "certificate" category (the TLS connector and the register write them there),
  so ``certificate`` and ``asset`` share the model and split it by ``scope``; ``entity_type_for_asset`` says which one
  an asset is.
- Supplier, team and location are shared across companies (no ``company_id``): ``tenant_column`` is None and an edge
  touching one takes its company from the caller.
- ``explorer_meta.icon`` is a key of app/register/services/category_icons.py ``ICONS``; ``color_token`` is a CSS custom
  property already in app/static/css/app.css (AGENTS.md rule 6: tokens only, no new colours).
- ``search_adapter`` and ``risk_hydrator`` are None until a later slice registers one with ``set_hooks``. Slice 2C
  (app/register/services/explorer.py) registers both for every type: the search adapter answers the Explorer omnibox
  and the risk hydrator loads a batch of nodes (label, criticality, personal data, metrics, links) in one statement.
- 3.11.0 (#521 Slice 2C): ``plural`` is the lower-case plural used in sentences ("55 more assets"); ``scope_kind`` is
  the app/register/services/search_scope.py kind whose access decides who may see the type (a business application
  and a certificate are seen by whoever may see assets). ``explorer_meta_payload`` is the Explorer's
  ``entity_types_meta``: the front end draws every type from it, with no list of types of its own.
- 3.11.0 (migration 0061): ``licence`` is a Microsoft 365 product (``LicenceProduct``). It has no company column:
  it belongs to the company its tenant is listed for (``CompanyTenant``), and an unlisted tenant to the first
  company, as app/platform/services/companies.py ``company_for_tenant`` and the entra rule's ``_tenants`` say. So its
  ``tenant_column`` is ``tenant_id`` and ``company_sql`` gives the company as SQL; code that needs a type's company
  calls ``company_column()``, never ``getattr(model, tenant_column)``.
- 3.13.0 (#186 Business service views, migration 0070): ``business_service`` (``BusinessService``) is the tenth type,
  company-scoped, seen by whoever may see assets; its page is ``/services/<id>``.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import constants
from app.models import (
    Asset,
    BusinessApplication,
    BusinessService,
    Company,
    CompanyTenant,
    Contract,
    LicenceProduct,
    Location,
    Supplier,
    Team,
    User,
)

CERTIFICATE_CATEGORY = "certificate"


@dataclass(frozen=True)
class ExplorerMeta:
    icon: str  # category_icons.ICONS key
    color_token: str  # an existing CSS custom property, e.g. "--accent"
    flow_layer_rank: int  # 0 = people and teams, then applications, infrastructure, commercial, physical


@dataclass(frozen=True)
class EntityDef:
    key: str
    label: str
    model: type
    detail_url_builder: Callable[[int], str]
    explorer_meta: ExplorerMeta
    plural: str = ""
    scope_kind: str = "asset"
    scope_area: str = ""  # optional permission area (e.g. "apps") checked via SearchScope.allows_area()
    tenant_column: str | None = "company_id"
    scope: Callable[[], Any] | None = None  # a SQL criterion narrowing ``model`` to this entity type
    company_sql: Callable[[], Any] | None = None  # the company as SQL, for a type whose tenant column is not one
    search_adapter: Callable[..., Any] | None = None
    risk_hydrator: Callable[..., Any] | None = None
    entitlement: str = ""  # optional commercial module key required to read this type

    def company_column(self) -> Any:
        """The company a row belongs to, as a column or SQL expression; None for a type every company shares."""
        if self.company_sql is not None:
            return self.company_sql()
        return getattr(self.model, self.tenant_column) if self.tenant_column is not None else None

    def criteria(self, company_id: int | None = None) -> list:
        """The WHERE clauses that make a row of ``model`` one of this type in ``company_id``."""
        out = []
        if self.scope is not None:
            out.append(self.scope())
        if company_id is not None and self.tenant_column is not None:
            out.append(self.company_column() == company_id)
        return out

    def existing_ids(self, db: Session, ids: Iterable[int], company_id: int | None = None) -> set[int]:
        """Which of ``ids`` are rows of this type (in ``company_id`` where the type is tenant-scoped): one query."""
        wanted = {int(i) for i in ids}
        if not wanted:
            return set()
        query = select(self.model.id).where(self.model.id.in_(wanted), *self.criteria(company_id))
        return set(db.execute(query).scalars())


def _licence_company():
    """The company of a licence product: its tenant's listed company, else the first company (one SQL value)."""
    listed = (select(CompanyTenant.company_id)
              .where(CompanyTenant.tenant_id == func.lower(LicenceProduct.tenant_id))
              .correlate(LicenceProduct).scalar_subquery())
    return func.coalesce(listed, select(func.min(Company.id)).scalar_subquery())


REGISTRY: dict[str, EntityDef] = {
    entry.key: entry
    for entry in (
        EntityDef("asset", "Asset", Asset, lambda i: f"/assets/{i}", ExplorerMeta("server", "--info", 2),
                  plural="assets", scope=lambda: Asset.category != CERTIFICATE_CATEGORY),
        EntityDef("business_app", "Business application", BusinessApplication, lambda i: f"/business-apps/{i}",
                  ExplorerMeta("app", "--accent", 1), plural="business applications"),
        EntityDef("person", "Person", User, lambda i: f"/people/{i}", ExplorerMeta("person", "--aur-lilac", 0),
                  plural="people", scope_kind="person"),
        EntityDef("supplier", "Supplier", Supplier, lambda i: f"/suppliers/{i}",
                  ExplorerMeta("orgs", "--aur-peach", 3), plural="suppliers", scope_kind="supplier",
                  tenant_column=None),
        EntityDef("contract", "Contract", Contract, lambda i: f"/contracts/{i}", ExplorerMeta("contract", "--warn", 3),
                  plural="contracts", scope_kind="contract"),
        EntityDef("team", "Team", Team, lambda i: f"/teams/{i}", ExplorerMeta("people", "--aur-violet", 0),
                  plural="teams", scope_kind="team", tenant_column=None),
        # Locations have no page of their own; their record is the edit form.
        EntityDef("location", "Location", Location, lambda i: f"/locations/{i}/edit",
                  ExplorerMeta("building", "--aur-sea", 4), plural="locations", scope_kind="location",
                  tenant_column=None),
        EntityDef("certificate", "Certificate", Asset, lambda i: f"/assets/{i}", ExplorerMeta("cert", "--ok", 2),
                  plural="certificates", scope=lambda: Asset.category == CERTIFICATE_CATEGORY),
        EntityDef("licence", "Microsoft 365 licence", LicenceProduct, lambda i: f"/licences/{i}",
                  ExplorerMeta("licence", "--accent-ink", 3), plural="Microsoft 365 licences", scope_kind="licence",
                  tenant_column="tenant_id", company_sql=_licence_company),
        # 3.13.0 (#186, migration 0070): seen by whoever may see assets, as business applications are.
        EntityDef("business_service", "Business service", BusinessService, lambda i: f"/services/{i}",
                  ExplorerMeta("layers", "--aur-violet", 1), plural="business services"),
    )
}


def get(key: str) -> EntityDef:
    """The entry for ``key``; a KeyError for anything outside the closed list."""
    return REGISTRY[key]


def is_entity_type(key: object) -> bool:
    return isinstance(key, str) and key in REGISTRY


def entity_type_for_asset(category: str | None) -> str:
    """``certificate`` for an asset in the certificate category, else ``asset``."""
    return "certificate" if category == CERTIFICATE_CATEGORY else "asset"


def detail_url(key: str, entity_id: int) -> str:
    return get(key).detail_url_builder(int(entity_id))


def set_hooks(key: str, *, search_adapter: Callable[..., Any] | None = None,
              risk_hydrator: Callable[..., Any] | None = None) -> EntityDef:
    """Register (or replace) a type's search adapter and risk hydrator; the rest of the entry stays as declared."""
    changes: dict[str, Any] = {}
    if search_adapter is not None:
        changes["search_adapter"] = search_adapter
    if risk_hydrator is not None:
        changes["risk_hydrator"] = risk_hydrator
    REGISTRY[key] = replace(get(key), **changes)
    return REGISTRY[key]


def explorer_meta_payload() -> dict[str, dict]:
    """``entity_types_meta`` for the Explorer API: every readable type, in registry order, as the front end draws it."""
    from app.platform.services import entitlements

    return {key: {"label": e.label, "plural": e.plural, "icon": e.explorer_meta.icon,
                  "color_token": e.explorer_meta.color_token, "flow_layer_rank": e.explorer_meta.flow_layer_rank,
                  "tenant_scoped": e.tenant_column is not None}
            for key, e in REGISTRY.items()
            if not e.entitlement or entitlements.active_can_read(e.entitlement)}


assert tuple(REGISTRY) == constants.ENTITY_TYPES, "the registry must declare every entity type, in order"


def register_entity_type(entry: EntityDef) -> EntityDef:
    """Register an additional entity type contributed by an extension package (e.g. Phase 2 ee.identity)."""
    if entry.key in REGISTRY:
        return REGISTRY[entry.key]
    REGISTRY[entry.key] = entry
    return entry


def sync_extension_entity_types() -> None:
    """Synchronize ``REGISTRY`` with entity types declared by currently loaded extensions."""
    from app.platform import extensions

    for key in [k for k in REGISTRY if k not in constants.ENTITY_TYPES]:
        REGISTRY.pop(key, None)
    for entry in extensions.load().entity_types():
        register_entity_type(entry)


def product_applications(db: Session, company_id: int, visible_products: set[str]) -> dict[str, set[int]]:
    """Only software_links.reviewed_apps supplies the already authorised opaque keys."""
    from app.models import SoftwareApplicationLink as Link

    definition = get("business_app")
    pairs = db.query(Link.product, Link.application_id).join(
        definition.model, definition.model.id == Link.application_id).filter(
        Link.company_id == company_id, Link.product.in_(visible_products), *definition.criteria(company_id))
    result = {}
    for product, app_id in pairs:
        result.setdefault(product, set()).add(app_id)
    return result
