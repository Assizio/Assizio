"""Reviewed SaaS identities and current Entra configuration, independent of activity."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

from sqlalchemy import and_, select

from app.connectors.entra import guid
from app.connectors.services.software_catalogue import Scope
from app.connectors.services.software_inventory import digest
from app.models import Asset, CompanyTenant, DirectoryApp
from app.platform.services import access


@dataclass(frozen=True)
class Service:
    """A reviewed identity. The operator is independent of the subscriber, publisher and reseller."""
    company_id: int
    service_key: str
    title: str
    family: str
    operator_id: int | None
    tenant_id: str | None
    workspace_id: str | None

    @property
    def product(self):
        return digest("saas", self.company_id, self.service_key, self.tenant_id, self.workspace_id)


@dataclass(frozen=True)
class DirectoryLink:
    """A reviewed tenant-local client ID or an explicit alias for a service principal object."""
    service: Service
    application_id: str | None = None
    object_id: str | None = None
    sso: str | None = None


@dataclass(frozen=True)
class Configuration:
    tenant_id: str
    object_id: str
    application_id: str
    name: str
    asset_id: int | None
    enabled: bool
    assigned_users: int | None
    observed_at: datetime
    link: DirectoryLink | None

    @property
    def assignment(self):
        if self.assigned_users is None:
            return "Assignment unknown"
        return "Assigned" if self.assigned_users else "No direct user assignments"


def readable(scope: Scope):
    """Reject contradictory or malformed grants, including on the pre-policy catalogue."""
    return (scope.allowed() and type(scope.company) is int and 0 < scope.company <= 2147483647
            and all(type(tag) is int and 0 < tag <= 2147483647 for tag in scope.tags)
            and type(scope.review) is bool and type(scope.reconcile) is bool
            and (scope.identity == "person" or (not scope.unrestricted and not scope.reconcile and not scope.review)))


def reconciliation(db, scope):
    return (readable(scope) and scope.unrestricted and scope.reconcile and access.current(db) is None)


def visible_assets(db, scope):
    """One set for all projections. The session limit can only narrow the caller's grant."""
    query = select(Asset.id)
    if not readable(scope):
        return query.where(False)
    query = query.where(Asset.company_id == scope.company)
    installed = access.current(db)
    if installed is not None:
        query = query.where(access.asset_clause(installed))
    if not scope.unrestricted:
        query = query.where(access.asset_clause(scope.tags))
    return query


def _index(links, company):
    index = defaultdict(set)
    for link in links:
        tenant = guid(link.service.tenant_id)
        if not tenant or link.service.company_id != company:
            continue
        app_id, object_id = guid(link.application_id), guid(link.object_id)
        if (link.application_id is not None and not app_id) or (link.object_id is not None and not object_id):
            raise ValueError("Invalid reviewed directory identifier.")
        if object_id:
            index[tenant, "object", object_id].add(link)
        elif app_id:
            index[tenant, "application", app_id].add(link)
        else:
            raise ValueError("Choose an application or object identifier.")
    return index


def configurations(db, scope: Scope, links: Iterable[DirectoryLink], *, include_agents=False):
    """Read the existing directory snapshot in one query. Never match on a name or publisher."""
    if not readable(scope):
        return
    index = _index(links, scope.company)
    review = reconciliation(db, scope)
    app = DirectoryApp
    permitted = app.asset_id.in_(visible_assets(db, scope))
    if review:
        permitted = permitted | app.asset_id.is_(None)
    query = (select(app).join(CompanyTenant, and_(CompanyTenant.tenant_id == app.tenant_id,
                                                 CompanyTenant.company_id == scope.company))
             .where(app.gone_at.is_(None), app.kind.in_(("app", "agent") if include_agents else ("app",)), permitted))
    for item in db.scalars(query.execution_options(yield_per=500, populate_existing=True)):
        tenant, client, oid = guid(item.tenant_id), guid(item.app_id), guid(item.object_id)
        candidates = index.get((tenant, "application", client), set()) | index.get((tenant, "object", oid), set())
        link = next(iter(candidates)) if len(candidates) == 1 and oid else None
        if link and link.application_id and guid(link.application_id) != client:
            link = None
        if link or review:
            yield Configuration(item.tenant_id, item.object_id, item.app_id, item.display_name, item.asset_id,
                                item.account_enabled, item.assigned_users if item.assignments_known else None,
                                item.last_seen_at, link)
