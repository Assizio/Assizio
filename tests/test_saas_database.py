"""Shared SaaS operator fixture. No external provider or real tenant is needed.

Core's tests. Those that need ee/ are in ee/tests/test_saas_database.py.
"""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.connectors.services import saas_store as store
from app.connectors.services.saas_evidence import operator_evidence
from app.connectors.services.saas_identity import Service
from app.models import AssetTag, CompanyTenant, Contract, DirectoryApp, SoftwareActivity, SourceRecord, Supplier, Tag
from app.register.services import software_links, supplier_policy
from tests.helpers_collector_foundation import _company, _connection  # noqa: F401
from tests.test_saas_identity import CLIENT, OBJECT, OTHER, TENANT  # noqa: F401
from tests.test_saas_import import SAMPLE, page  # noqa: F401
from tests.test_software_inventory import grant  # noqa: F401


def seed_saas(db, make_asset):
    connection = _connection(db, "defender", name="Studio activity")
    scope = grant(connection)
    operator, reseller = Supplier(name="Atlas Cloud"), Supplier(name="Studio Reseller")
    tag = Tag(name="East", name_key="east")
    db.add_all([operator, reseller, tag])
    db.flush()
    contract = Contract(name="Studio subscription", kind="subscription", status="upcoming",
                        company_id=scope.company, supplier_id=reseller.id)
    db.add(contract)
    db.flush()
    east = Service(scope.company, "studio-cloud", "Studio", "Studio family", operator.id, TENANT, "studio-east")
    west = replace(east, tenant_id=OTHER, workspace_id="studio-west")
    apps = []
    for service in (east, west):
        asset = make_asset(category="enterprise_app", name=service.workspace_id, company_id=scope.company)
        app = DirectoryApp(tenant_id=service.tenant_id, object_id=OBJECT, app_id=CLIENT, asset_id=asset.id,
                           kind="app", display_name="Studio", assignments_known=True, assigned_users=3)
        apps.append(app)
        db.add_all([app, CompanyTenant(company_id=scope.company, tenant_id=service.tenant_id)])
        db.flush()
        store.register(db, scope, service, actor="reviewer", contract_id=contract.id)
        store.link(db, scope, service.product, actor="reviewer", application_id=CLIENT, sso="SAML")
    device = make_asset(name="East laptop", hostname="east-pc", company_id=scope.company)
    db.add_all([SourceRecord(integration_id=connection.id, source=connection.kind, external_id="pc-a",
                             asset_id=device.id), AssetTag(asset_id=device.id, tag_id=tag.id)])
    store.link(db, scope, east.product, actor="reviewer", integration_id=connection.id, product_ref="studio")
    data = page(dict(SAMPLE, device_ref="pc-a", metric="launches", unit="launches", value=4, record_id="use"),
                dict(SAMPLE, purpose="customer", device_ref="pc-a", kind="network", record_id="network",
                     metric=None, unit=None, value=None, last_activity=None), SAMPLE)
    store.ingest(db, scope, connection.id, data, actor="importer")
    db.commit()
    return SimpleNamespace(scope=scope, east=east, west=west, apps=apps, operator=operator, reseller=reseller,
                           device=device, tag=tag, connection=connection, data=data, contract=contract)


def decide(db, f, purpose, outcome):
    key = f"s-{f.operator.id}"
    view = supplier_policy.directory(db, f.scope, purpose, "saas")[key]
    supplier_policy.decide(db, f.scope, key, purpose, "saas", actor="reviewer", reason="Explicit review",
                           version=view.version, mode="product", outcome=outcome, products=[f.east.product], apply=True)


def test_tenant_activity_and_decisions(db, make_asset):
    f = seed_saas(db, make_asset)
    decide(db, f, "internal", "approved")
    decide(db, f, "customer", "denied")
    db.commit()
    reader = replace(f.scope, review=False, reconcile=False)

    def rows(scope=reader, **kwargs):
        return list(operator_evidence(db, scope, supplier_id=f.operator.id, **kwargs))

    assert {r.kind for r in rows(tenant_id=OTHER)} == {"configuration", "assignment"}
    assert not rows(tenant_id=OTHER, workspace_id=f.east.workspace_id)
    assert not rows(product=f.east.product, tenant_id=OTHER)
    assert not list(operator_evidence(db, f.scope, supplier_id=f.reseller.id))
    activity, = (r for r in rows() if r.measured)
    assert activity.product == f.east.product and activity.asset_id == f.device.id
    assert activity.decision == "approved" and activity.ownership == "customer" and activity.imported_at
    network, = (r for r in rows() if r.kind == "network")
    assert network.decision == "denied"
    assert all(r.decision == "review" for r in rows() if r.purpose == "unknown")
    aggregate, = (r for r in rows(f.scope) if r.asset_id is None)
    assert aggregate.metric == "active_users" and aggregate.value == 12
    assert software_links.additional_products(db, reader) == {f.east.product, f.west.product}
    f.apps[0].assigned_users = 0
    db.flush()
    assert [r for r in rows() if r.measured] == [activity]
    assert not any(r.kind == "assignment" for r in rows(tenant_id=TENANT))
    for identity in ("person", "service"):
        limited = replace(reader, unrestricted=False, identity=identity, tags=frozenset({f.tag.id}))
        assert {r.asset_id for r in rows(limited)} == {f.device.id}
        assert software_links.additional_products(db, limited) == {f.east.product}
        assert not rows(replace(limited, tags=frozenset()))
        assert not rows(replace(limited, company=_company(db, "Other " + identity).id))
    assert not rows(replace(reader, identity="service"))
    assert not rows(replace(reader, read=False))


def test_atomic_replay_and_company_guards(db, make_asset):
    f = seed_saas(db, make_asset)
    assert store.ingest(db, f.scope, f.connection.id, f.data, actor="importer") == 0
    with pytest.raises(ValueError, match="Conflicting"):
        store.ingest(db, f.scope, f.connection.id, page(dict(SAMPLE, record_id="new"), dict(SAMPLE, value=30)),
                     actor="importer")
    assert db.query(SoftwareActivity).count() == 3
    other = replace(f.scope, company=_company(db, "Other").id)
    with pytest.raises(ValueError):
        store.ingest(db, other, f.connection.id, f.data, actor="importer")
    with pytest.raises(ValueError):
        store.register(db, other, replace(f.east, company_id=other.company), actor="reviewer", contract_id=f.contract.id)
    with pytest.raises(PermissionError):
        store.ingest(db, replace(f.scope, identity="service"), f.connection.id, f.data, actor="importer")
    with pytest.raises(ValueError):
        store.link(db, f.scope, f.west.product, actor="reviewer", product_ref="studio",
                   integration_id=f.connection.id, application_id=CLIENT)
    f.connection.company_id = other.company
    db.flush()
    for scope in (f.scope, other):
        assert not any(r.measured for r in operator_evidence(db, scope, supplier_id=f.operator.id))


def test_detached_sources_are_never_replayed_or_combined(db, make_asset):
    from app.models import AuditEvent

    f = seed_saas(db, make_asset)
    second = _connection(db, "snow")
    original = {f.connection.id, second.id}
    with pytest.raises(ValueError):
        store.ingest(db, f.scope, None, f.data, actor="importer")
    assert store.ingest(db, f.scope, second.id, page(SAMPLE), actor="importer") == 1
    assert store.ingest(db, f.scope, second.id, page(SAMPLE), actor="importer") == 0
    db.delete(second)
    db.delete(f.connection)
    db.commit()
    archived = db.query(SoftwareActivity).filter_by(record_id=SAMPLE["record_id"], integration_id=None).all()
    assert len(archived) == 2
    assert {db.get(AuditEvent, row.audit_id).entity_id for row in archived} == original
    assert not any(r.measured for r in operator_evidence(db, f.scope, supplier_id=f.operator.id))
    replacement = _connection(db, "defender", name="Studio activity")
    assert store.ingest(db, f.scope, replacement.id, page(SAMPLE), actor="importer") == 1
    assert not list(operator_evidence(db, f.scope, supplier_id=f.operator.id, product=f.east.product,
                                      workspace_id="unrelated"))
    assert not any(r.measured for r in operator_evidence(db, f.scope, supplier_id=f.operator.id))
