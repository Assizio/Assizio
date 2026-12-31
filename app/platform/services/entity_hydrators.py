"""Core entity hydration and visibility helpers registered on ``entity_registry``.

Used by Core suggestion rules/inbox and shared with the Assizio Intelligence Explorer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import constants
from app.models import (
    Asset,
    BusinessApplication,
    BusinessService,
    Contract,
    DeviceSecurity,
    DeviceSoftwarePosture,
    LicenceHolder,
    LicenceProduct,
    Location,
    Supplier,
    Team,
    User,
)
from app.platform.services import entity_registry
from app.register.services.search_scope import LEVEL_REGISTER, SearchScope

CRITICALITY: dict[int, str] = {4: "critical", 3: "high", 2: "medium", 1: "low"}

ENTITY_AREAS: dict[str, str] = {
    "asset": "assets",
    "certificate": "assets",
    "business_app": "assets",
    "business_service": "assets",  # 3.13.0 (#186)
    "location": "assets",
    "person": "people",
    "team": "people",
    "contract": "contracts",
    "supplier": "suppliers",
    "identity": "apps",
}


def type_visible(scope: SearchScope, entity_type: str) -> bool:
    """The reader may see records of this type: a register reader whose scope and entitlement allow its kind."""
    from app.platform.services import entitlements

    if not entity_registry.is_entity_type(entity_type):
        return False
    entry = entity_registry.get(entity_type)
    if entry.entitlement and not entitlements.active_can_read(entry.entitlement):
        return False
    if scope.level != LEVEL_REGISTER:
        return False
    if entry.scope_area:
        return scope.allows_area(entry.scope_area)
    return scope.allows(entry.scope_kind)


def visible_types(scope: SearchScope) -> tuple[str, ...]:
    return tuple(t for t in entity_registry.REGISTRY if type_visible(scope, t))


@dataclass
class NodeInfo:
    label: str
    subtitle: str = ""
    criticality: str = "unclassified"
    has_pii: bool = False
    company_id: int | None = None
    metrics: dict = field(default_factory=dict)
    external_links: list = field(default_factory=list)
    icon: str | None = None
    subtype_label: str = ""


def _crit(value) -> str:
    return CRITICALITY.get(value, "unclassified")


def _ext(label: str, url: str | None, source: str) -> dict | None:
    return {"label": label, "url": url, "source": source} if url and url.startswith("https://") else None


def _hydrate_assets(db: Session, ids: list[int], scope: SearchScope, today: date) -> dict[int, NodeInfo]:
    from app.connectors.services.device_security import LINKS
    from app.register.services import category_icons

    tools = (
        select(func.string_agg(DeviceSecurity.source, ","))
        .where(DeviceSecurity.asset_id == Asset.id)
        .scalar_subquery()
    )
    posture = DeviceSoftwarePosture
    software = (
        select(func.json_agg(func.json_build_array(posture.source_system, posture.external_url)))
        .where(
            posture.asset_id == Asset.id,
            posture.company_id == Asset.company_id,
            posture.external_url.like("https://%"),
        )
        .scalar_subquery()
    )
    rows = db.execute(
        select(
            Asset.id,
            Asset.name,
            Asset.asset_tag,
            Asset.category,
            Asset.subtype,
            Asset.hostname,
            Asset.criticality,
            Asset.contains_personal_data,
            Asset.company_id,
            Asset.end_of_life,
            tools,
            software,
        ).where(Asset.id.in_(ids))
    ).all()
    out: dict[int, NodeInfo] = {}
    for aid, name, tag, category, subtype, hostname, crit, pii, company, eol, sources, soft in rows:
        links = [_ext(f"Open {s.title()}", LINKS.get(s), s) for s in sorted(set((sources or "").split(","))) if s]
        for source, url in sorted({(s, u) for s, u in (soft or [])}):
            links.append(_ext(f"Software in {source.title()}", url, source))
        metrics = {}
        if category == entity_registry.CERTIFICATE_CATEGORY and eol is not None:
            metrics["days_to_expiry"] = (eol - today).days
        base_icon = category_icons.BUILT_IN.get(category or "", "server")
        icon = category_icons.icon_for(base_icon, category, subtype)
        if icon == "chip":
            icon = "server"
        sub_label = (subtype or "").strip() or (category or "").replace("_", " ").capitalize()
        out[aid] = NodeInfo(
            name or tag,
            hostname or tag or "",
            _crit(crit),
            bool(pii),
            company,
            metrics,
            [link for link in links if link],
            icon=icon,
            subtype_label=sub_label,
        )
    return out


def _hydrate_apps(db: Session, ids: list[int], scope: SearchScope, today: date) -> dict[int, NodeInfo]:
    rows = db.execute(
        select(
            BusinessApplication.id,
            BusinessApplication.name,
            BusinessApplication.hosting_type,
            BusinessApplication.criticality,
            BusinessApplication.processes_pii,
            BusinessApplication.company_id,
            BusinessApplication.entra_app_id,
        ).where(BusinessApplication.id.in_(ids))
    ).all()
    entra = "https://entra.microsoft.com/#view/Microsoft_AAD_IAM/ManagedAppMenuBlade/~/Overview/appId/{}"
    out: dict[int, NodeInfo] = {}
    for aid, name, hosting, crit, pii, company, app_id in rows:
        link = _ext("Open in Entra", entra.format(app_id) if app_id else None, "entra")
        out[aid] = NodeInfo(
            name,
            (hosting or "").replace("_", " "),
            _crit(crit),
            bool(pii),
            company,
            {},
            [link] if link else [],
        )
    return out


def _hydrate_people(db: Session, ids: list[int], scope: SearchScope, today: date) -> dict[int, NodeInfo]:
    rows = db.execute(
        select(User.id, User.display_name, User.email, User.company_id).where(User.id.in_(ids))
    ).all()
    return {uid: NodeInfo(name or email, email or "", company_id=company) for uid, name, email, company in rows}


def _hydrate_suppliers(db: Session, ids: list[int], scope: SearchScope, today: date) -> dict[int, NodeInfo]:
    rows = db.execute(
        select(
            Supplier.id,
            Supplier.name,
            Supplier.country,
            Supplier.criticality,
            Supplier.processes_personal_data,
            Supplier.website,
            Supplier.trust_url,
        ).where(Supplier.id.in_(ids))
    ).all()
    detail = "website" in scope.fields("supplier")  # the supplier's links are on the Editor view only (2.40.0)
    out: dict[int, NodeInfo] = {}
    for sid, name, country, crit, pii, website, trust in rows:
        links = [_ext("Website", website, "supplier"), _ext("Trust centre", trust, "supplier")] if detail else []
        out[sid] = NodeInfo(name, country or "", _crit(crit), bool(pii), None, {}, [x for x in links if x])
    return out


def _hydrate_contracts(db: Session, ids: list[int], scope: SearchScope, today: date) -> dict[int, NodeInfo]:
    rows = db.execute(
        select(
            Contract.id,
            Contract.name,
            Contract.reference,
            Contract.company_id,
            Contract.annual_cost,
            Contract.currency,
            Contract.end_date,
            Contract.external_url,
            Contract.source_system,
        ).where(Contract.id.in_(ids))
    ).all()
    out: dict[int, NodeInfo] = {}
    for cid, name, ref, company, cost, currency, end, url, source in rows:
        metrics: dict = {"annual_cost": float(cost) if cost is not None else None, "currency": currency}
        if end is not None:
            metrics["days_to_expiry"] = (end - today).days
        link = _ext(f"Open in {(source or '').title()}", url, source or "") if source != "manual" else None
        out[cid] = NodeInfo(name, ref or "", company_id=company, metrics=metrics, external_links=[link] if link else [])
    return out


def _hydrate_teams(db: Session, ids: list[int], scope: SearchScope, today: date) -> dict[int, NodeInfo]:
    return {tid: NodeInfo(name) for tid, name in db.execute(select(Team.id, Team.name).where(Team.id.in_(ids))).all()}


def _hydrate_locations(db: Session, ids: list[int], scope: SearchScope, today: date) -> dict[int, NodeInfo]:
    rows = db.execute(select(Location.id, Location.name, Location.kind).where(Location.id.in_(ids))).all()
    return {lid: NodeInfo(name, kind or "") for lid, name, kind in rows}


def _hydrate_licences(db: Session, ids: list[int], scope: SearchScope, today: date) -> dict[int, NodeInfo]:
    """A Microsoft 365 product: its name, its SKU and the number of register people holding it."""
    company = entity_registry.get("licence").company_column()
    holders = (
        select(func.count(LicenceHolder.id))
        .where(LicenceHolder.product_id == LicenceProduct.id, LicenceHolder.user_id.isnot(None))
        .correlate(LicenceProduct)
        .scalar_subquery()
    )
    rows = db.execute(
        select(
            LicenceProduct.id,
            LicenceProduct.product_name,
            LicenceProduct.sku_part_number,
            LicenceProduct.gone_at,
            company,
            holders,
        ).where(LicenceProduct.id.in_(ids))
    ).all()
    out: dict[int, NodeInfo] = {}
    for pid, name, part, gone, company_id, held in rows:
        metrics = {"holders": int(held or 0), "gone": gone is not None}
        out[pid] = NodeInfo(name or part or f"Licence {pid}", part or "", company_id=company_id, metrics=metrics)
    return out


def _hydrate_services(db: Session, ids: list[int], scope: SearchScope, today: date) -> dict[int, NodeInfo]:
    """A business service (#186): its name, its status and its criticality; RTO in ``metrics`` when recorded."""
    rows = db.execute(
        select(
            BusinessService.id,
            BusinessService.name,
            BusinessService.status,
            BusinessService.criticality,
            BusinessService.company_id,
            BusinessService.rto_minutes,
        ).where(BusinessService.id.in_(ids))
    ).all()
    out: dict[int, NodeInfo] = {}
    for sid, name, status_, crit, company, rto in rows:
        metrics = {"rto_minutes": rto} if rto is not None else {}
        out[sid] = NodeInfo(
            name,
            constants.SERVICE_STATUSES.get(status_, status_ or ""),
            _crit(crit),
            False,
            company,
            metrics,
        )
    return out


HYDRATORS = {
    "asset": _hydrate_assets,
    "certificate": _hydrate_assets,
    "business_app": _hydrate_apps,
    "person": _hydrate_people,
    "supplier": _hydrate_suppliers,
    "contract": _hydrate_contracts,
    "team": _hydrate_teams,
    "location": _hydrate_locations,
    "licence": _hydrate_licences,
    "business_service": _hydrate_services,
}

for _type, _fn in HYDRATORS.items():
    if entity_registry.is_entity_type(_type):
        entity_registry.set_hooks(_type, risk_hydrator=_fn)
