"""Company, tenant and asset scope for reviewed Entra service links."""

from dataclasses import replace
from datetime import datetime

import pytest

from app.connectors.services.saas_identity import DirectoryLink, Service, configurations
from app.connectors.services.software_catalogue import Scope
from app.models import AssetTag, CompanyTenant, DirectoryApp, Tag
from app.platform.services import access
from tests.helpers_collector_foundation import _company  # noqa: F401


TENANT = "11111111-1111-4111-8111-111111111111"


OTHER = "22222222-2222-4222-8222-222222222222"


CLIENT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


OBJECT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


@pytest.fixture
def directory(db, make_asset):
    company = _company(db).id
    service = Service(company, "studio-cloud", "Studio", "Studio family", 17, TENANT, "studio-east")
    scope = Scope(company, read=True, unrestricted=True)
    tag = Tag(name="Visible", name_key="visible")
    db.add(tag)
    apps = []
    for tenant in (TENANT, OTHER):
        asset = make_asset(category="enterprise_app", company_id=company)
        db.add(CompanyTenant(tenant_id=tenant, company_id=company))
        app = DirectoryApp(tenant_id=tenant, object_id=OBJECT, app_id=CLIENT, asset_id=asset.id, kind="app",
                           display_name="Studio", assignments_known=True, assigned_users=2)
        db.add(app)
        apps.append(app)
    db.add(AssetTag(asset_id=apps[0].asset_id, tag_id=tag.id))
    db.commit()
    return scope, service, apps, tag.id


def test_exact_tenant_and_reviewed_alias(db, directory):
    scope, service, (app, second), tag = directory
    link = DirectoryLink(service, CLIENT.upper())
    alias = DirectoryLink(replace(service, tenant_id=OTHER), object_id=OBJECT, sso="SAML")
    first, = configurations(db, scope, [link])
    assert first.tenant_id == TENANT and first.assignment == "Assigned" and first.link.sso is None
    assert not list(configurations(db, scope, []))
    rows = {c.tenant_id: c for c in configurations(db, scope, [link, alias])}
    assert rows[OTHER].link.sso == "SAML" and alias.service.product != service.product
    app.display_name = "Renamed"
    app.assignments_known = False
    db.flush()
    first, = configurations(db, scope, [link])
    assert first.name == "Renamed" and first.assignment == "Assignment unknown"
    app.assignments_known = True
    app.assigned_users = 0
    db.flush()
    first, = configurations(db, scope, [link])
    assert first.assignment == "No direct user assignments"
    app.gone_at = datetime(2026, 12, 10)
    db.flush()
    assert not list(configurations(db, scope, [link]))


def test_uncertain_or_changed_identifiers_require_reconciliation(db, directory):
    scope, service, apps, tag = directory
    link = DirectoryLink(service, CLIENT)
    conflict = DirectoryLink(replace(service, service_key="different"), object_id=OBJECT)
    assert not list(configurations(db, scope, [link, conflict]))
    assert all(c.link is None for c in configurations(db, replace(scope, reconcile=True), [link, conflict]))
    assert not list(configurations(db, scope, [DirectoryLink(service, OTHER, OBJECT)]))
    with pytest.raises(ValueError):
        list(configurations(db, scope, [DirectoryLink(service, "Studio")]))
    with pytest.raises(ValueError):
        list(configurations(db, scope, [DirectoryLink(service)]))


def test_directory_visibility(db, directory):
    scope, service, (app, second), tag = directory
    links = [DirectoryLink(replace(service, tenant_id=t), CLIENT) for t in (TENANT, OTHER)]
    for identity in ("person", "service"):
        limited = replace(scope, identity=identity, unrestricted=False, tags=frozenset({tag}))
        row, = configurations(db, limited, links)
        assert row.asset_id == app.asset_id
        assert not list(configurations(db, replace(limited, tags=frozenset()), links))
        assert not list(configurations(db, replace(limited, unrestricted=True), links))
        assert not list(configurations(db, replace(limited, tags=frozenset({True})), links))
    for change in (dict(identity="unsupported"), dict(read=False), dict(identity="service"),
                   dict(company=True), dict(reconcile="yes"), dict(company=scope.company + 1)):
        assert not list(configurations(db, replace(scope, **change), links))
    db.info[access.INFO_KEY] = frozenset({tag})
    assert [c.asset_id for c in configurations(db, scope, links)] == [app.asset_id]
    db.info.pop(access.INFO_KEY)
    second.asset_id = None
    db.flush()
    assert [c.asset_id for c in configurations(db, scope, links)] == [app.asset_id]
    assert {c.asset_id for c in configurations(db, replace(scope, reconcile=True), links)} == {app.asset_id, None}


def test_both_tenant_and_asset_must_belong_to_company(db, directory):
    scope, service, (app, second), tag = directory
    other = _company(db, "Elsewhere")
    db.query(CompanyTenant).filter_by(tenant_id=TENANT).one().company_id = other.id
    db.flush()
    for grant in (scope, replace(scope, company=other.id)):
        link = DirectoryLink(replace(service, company_id=grant.company), CLIENT)
        assert not list(configurations(db, grant, [link]))
