"""Scoped projection of reviewed cloud identities, directory state and provider metadata."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime

from sqlalchemy import select

from app.connectors.services.saas_identity import (DirectoryLink, Service, configurations, readable,
                                                   reconciliation, visible_assets)
from app.connectors.services.saas_import import Observation
from app.models import Integration, SourceRecord


@dataclass(frozen=True)
class Page:
    company_id: int
    integration_id: int
    records: tuple[Observation, ...]


@dataclass(frozen=True)
class SourceLink:
    integration_id: int
    product_ref: str
    service: Service


@dataclass(frozen=True)
class InstalledLink:
    """A reviewed source reference to the catalogue product, separate from the cloud service."""
    company_id: int
    integration_id: int
    product_ref: str
    product: str
    title: str


@dataclass(frozen=True)
class Decision:
    """Effective company policy for one reviewed product, including its exact tenant and workspace."""
    company_id: int
    product: str
    purpose: str
    outcome: str


@dataclass(frozen=True, kw_only=True)
class OperatorEvidence:
    company_id: int
    supplier_id: int | None
    product: str | None
    title: str
    tenant_id: str | None
    workspace_id: str | None
    asset_id: int | None
    source: str
    kind: str
    observed_at: datetime | None
    confidence: str
    imported_at: datetime | None = None
    delivery: str = "saas"
    purpose: str = "unknown"
    ownership: str = "unknown"
    decision: str = "review"
    window_start: datetime | None = None
    window_end: datetime | None = None
    last_activity: datetime | None = None
    metric: str | None = None
    unit: str | None = None
    value: int | None = None
    ai: str = "unknown"
    risk: str | None = None
    sanction: str | None = None
    integration_id: int | None = None
    record_id: str | None = None
    assignment: str | None = None
    assigned_users: int | None = None
    configured_name: str | None = None
    enabled: bool | None = None
    sso: str | None = None
    provider: str | None = None
    stream_id: str | None = None
    transactions: int | None = None
    upload_bytes: int | None = None
    download_bytes: int | None = None
    source_risk: int | None = None
    edition: str | None = None
    module: str | None = None
    publisher_ref: str | None = None
    subscribed_seats: int | None = None
    assigned_accounts: int | None = None
    channel: str | None = None
    feature_ref: str | None = None
    model_developer_ref: str | None = None

    @property
    def measured(self):
        return self.kind == "activity" and self.value is not None and self.value > 0


def _decision(service, purpose, decisions):
    if not service or not (service.tenant_id or service.workspace_id) or purpose == "unknown":
        return "review"
    outcomes = decisions.get((service.product, purpose), set())
    if len(outcomes) == 1 and outcomes <= {"approved", "conditional", "denied"}:
        return next(iter(outcomes))
    return "review"


def _directory(db, scope, links, *, include_agents=False):
    for config in configurations(db, scope, links, include_agents=include_agents):
        service = config.link.service if config.link else None
        fields = dict(company_id=scope.company, supplier_id=service.operator_id if service else None,
                      product=service.product if service else None, title=service.title if service else config.name,
                      tenant_id=config.tenant_id, workspace_id=service.workspace_id if service else None,
                      asset_id=config.asset_id, source="Entra", observed_at=config.observed_at,
                      confidence="high" if service else "unknown", record_id=config.object_id,
                      configured_name=config.name, enabled=config.enabled, sso=config.link.sso if config.link else None,
                      assigned_users=config.assigned_users, assignment=config.assignment)
        yield OperatorEvidence(**fields, kind="configuration")
        if config.assigned_users:
            yield OperatorEvidence(**fields, kind="assignment")


@dataclass(frozen=True)
class EvidenceSet:
    """Validated pages and reviewed links supplied by the server, never by the importing client."""
    directory_links: tuple[DirectoryLink, ...] = ()
    source_links: tuple[SourceLink, ...] = ()
    decisions: tuple[Decision, ...] = ()
    pages: tuple[Page, ...] = ()
    installed_links: tuple[InstalledLink, ...] = ()
    imported: dict[tuple[int, str], datetime] = field(default_factory=dict)

    def __post_init__(self):
        # Replays can cross page boundaries. Reject conflicts before returning even the first record.
        seen = {}
        pages = []
        for page in self.pages:
            records = []
            for row in page.records:
                key = page.company_id, page.integration_id, row.record_id
                if key not in seen:
                    seen[key] = row
                    records.append(row)
                elif seen[key] != row:
                    raise ValueError("Conflicting source record.")
            if records:
                pages.append(Page(page.company_id, page.integration_id, tuple(records)))
        object.__setattr__(self, "pages", tuple(pages))

    def evidence(self, db, scope, *, delivery="saas", include_agents=False):
        if delivery not in ("installed", "saas"):
            raise ValueError("Choose installed software or SaaS.")
        if not readable(scope):
            return
        if delivery == "saas":
            yield from _directory(db, scope, self.directory_links, include_agents=include_agents)
        if not self.pages:
            return
        review = reconciliation(db, scope)
        yield from self._project(scope, delivery, review, self._page_records(db, scope, review))

    def _page_records(self, db, scope, review):
        connections = {page.integration_id for page in self.pages if page.company_id == scope.company}
        sources = dict(db.execute(select(Integration.id, Integration.name).where(
            Integration.company_id == scope.company, Integration.id.in_(connections))).all())
        for page in self.pages:
            connection_id, rows = page.integration_id, page.records
            if page.company_id != scope.company or connection_id not in sources:
                continue
            devices = {row.device_ref for row in rows if row.device_ref}
            # A device linked to a different company must never reappear as unmatched evidence.
            record = SourceRecord
            assets = {}
            if devices:
                assets = {ref: (asset, allowed) for ref, asset, allowed in db.execute(
                    select(record.external_id, record.asset_id, record.asset_id.in_(visible_assets(db, scope)))
                    .where(record.integration_id == connection_id, record.external_id.in_(devices)))}
            for row in rows:
                asset, allowed = assets.get(row.device_ref, (None, False))
                if not allowed and (asset is not None or not review):
                    continue
                yield connection_id, sources[connection_id], asset, row, self.imported.get((connection_id, row.record_id))

    def _project(self, scope, delivery, review, records):
        """Resolve authorised pages and streamed database rows against the same exact reviewed links."""
        links, decisions = defaultdict(set), defaultdict(set)
        for link in self.source_links:
            service = link.service
            if service.company_id == scope.company:
                links[link.integration_id, link.product_ref, service.tenant_id, service.workspace_id].add(service)
        installed = defaultdict(set)
        for link in self.installed_links:
            if link.company_id == scope.company:
                installed[link.integration_id, link.product_ref].add(link)
        for policy in self.decisions:
            if policy.company_id == scope.company:
                decisions[policy.product, policy.purpose].add(policy.outcome)
        for connection_id, source, asset, row, imported_at in records:
            if row.delivery != delivery:
                continue
            if delivery == "saas":
                candidates = links.get((connection_id, row.product_ref, row.tenant_id, row.workspace_id), set())
            else:
                candidates = installed.get((connection_id, row.product_ref), set())
            target = next(iter(candidates)) if len(candidates) == 1 else None
            if not target and not review:
                continue
            service = target if isinstance(target, Service) else None
            yield OperatorEvidence(
                company_id=scope.company, supplier_id=service.operator_id if service else None,
                product=target.product if target else None, title=target.title if target else row.product_ref,
                asset_id=asset, source=source, integration_id=connection_id,
                decision=_decision(service, row.purpose, decisions),
                imported_at=imported_at,
                **row.model_dump(exclude={"product_ref", "device_ref", "account_ref"}))

    def operator_evidence(self, db, scope, *, supplier_id, product=None, tenant_id=None, workspace_id=None):
        if type(supplier_id) is not int or supplier_id <= 0:
            return
        for item in self.evidence(db, scope):
            if (item.supplier_id == supplier_id and (product is None or item.product == product)
                    and (tenant_id is None or item.tenant_id == tenant_id)
                    and (workspace_id is None or item.workspace_id == workspace_id)):
                yield item


def evidence(db, scope):
    """Apply explicit tenant decisions for the reported purpose, never the operator's standing rule."""
    from app.connectors.services import saas_store
    from app.register.services import supplier_policy

    if not readable(scope):
        return
    rows = tuple(saas_store.load(db, scope).evidence(db, scope))
    outcomes = {}
    for purpose in {r.purpose for r in rows if r.product and r.purpose != "unknown"}:
        profiles = supplier_policy.saas_profiles(db, scope, purpose, rows, history=False)
        for profile in profiles.values():
            for product in profile.products:
                outcomes[product.key, purpose] = product.outcome
    for row in rows:
        yield replace(row, decision=outcomes.get((row.product, row.purpose), "review"))


def operator_evidence(db, scope, *, supplier_id, product=None, tenant_id=None, workspace_id=None):
    """Explorer consumes this exact projection. Never infer a user from an assignment or device."""
    if type(supplier_id) is not int or supplier_id <= 0:
        return
    for item in evidence(db, scope):
        if (item.supplier_id == supplier_id and (product is None or item.product == product)
                and (tenant_id is None or item.tenant_id == tenant_id)
                and (workspace_id is None or item.workspace_id == workspace_id)):
            yield item
