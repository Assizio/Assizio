"""Cross-surface product, device and request journeys on a synthetic register.

Core's tests. Those that need ee/ are in ee/tests/test_software_pages.py.
"""

import re

from lxml.html import document_fromstring

from app.models import Asset, AuditEvent, BusinessApplication, SoftwareApplicationLink, User
from app.register.services import software_links, software_query
from tests.helpers_collector_foundation import _company  # noqa: F401
from tests.html_query import one  # noqa: F401
from tests.test_supplier_policy import mapped, save  # noqa: F401


def test_link_create_and_unlink_preserve_policy(db, admin_client):
    _, scope, supplier = mapped(db, names=("Payroll",))
    save(db, scope, "product", "denied", ["Payroll"])
    db.commit()
    p, = software_query.products(db, scope)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    path = f"/software/{p.key}/applications"
    form = dict(company_id=scope.company, csrf_token=admin_client.csrf_token,
                action="create", name="Payroll", owner_id=admin.id)
    assert admin_client.post(path, data=form).status_code == 400
    form.update(confirm="yes")
    assert admin_client.post(path, data=form).status_code == 303
    app = db.query(BusinessApplication).filter_by(name="Payroll").one()
    assert app.supplier_id is None and app.owner_id == admin.id
    assert "Possible duplicate" in admin_client.get(f"/software/{p.key}").text
    other = BusinessApplication(name="Elsewhere", company_id=_company(db, "Other").id)
    db.add(other)
    db.commit()
    form.update(action="link", application_id=other.id)
    assert admin_client.post(path, data=form).status_code == 404
    form.update(application_id=app.id)
    assert admin_client.post(path, data=form).status_code == 303
    assert db.query(SoftwareApplicationLink).count() == 1
    assert software_links.reviewed_apps(db, scope, [p.key]) == {p.key: {app.id}}
    form.update(action="unlink")
    assert admin_client.post(path, data=form).status_code == 303
    assert software_links.reviewed_apps(db, scope, [p.key]) == {}
    assert software_query.products(db, scope)[0].outcome == "denied"
    assert db.query(AuditEvent).filter_by(entity_type="business_application", action="unlink").count() == 1


def test_search_and_paging_keep_device_evidence_and_the_original_filters(db, admin_client):
    from app.models import SoftwareObservation, SourceRecord
    from sqlalchemy import select

    connection, scope, vendor = mapped(db, names=("Writer",))
    sample = db.scalar(select(SoftwareObservation))
    original = db.scalar(select(Asset))
    for i in range(101):
        device = Asset(name=f"Laptop {i}", hostname=f"laptop-{i:03d}", category="hardware",
                       asset_tag=f"PC-{i:03d}", company_id=scope.company)
        db.add(device)
        db.flush()
        db.add(SourceRecord(asset_id=device.id, integration_id=connection.id, source=connection.kind,
                            external_id=device.asset_tag))
        db.add(SoftwareObservation(integration_id=connection.id, company_id=scope.company,
                                   device=device.asset_tag, fingerprint=device.asset_tag, title=sample.title,
                                   publisher=sample.publisher, version="1", imported_at=sample.imported_at,
                                   opened_at=sample.opened_at, snapshot_id=sample.snapshot_id))
    db.commit()
    item, = software_query.products(db, scope)
    params = "?publisher=micro&search=laptop&page=2"
    path = f"/software/{item.key}"
    first = admin_client.get(path + params)
    doc = document_fromstring(first.text)
    groups = doc.xpath("//table/tbody[@data-asset-id]")
    assert len(groups) == 100 and groups == doc.xpath("//*[@data-asset-id]")
    ids = [group.get("data-asset-id") for group in groups]
    assert len(set(ids)) == 100 and all(ident.isdecimal() for ident in ids)
    # Count even malformed or commented markers that the HTML parser drops.
    assert re.findall(r"""data-asset-id\s*=\s*["']?(\d*)""", first.text, re.I) == ids
    for group, ident in zip(groups, ids, strict=True):
        assert group.xpath(".//th[@scope='rowgroup']//a[@href=$url]", url=f"/assets/{ident}")
    section = one(groups[0].xpath("ancestor::section[1]"), "device list")
    assert section.xpath(".//tbody[@data-asset-id]") == groups
    assert section.xpath(".//a[@rel='next' and @href]")
    final = admin_client.get(path + params + "&device_page=2")
    assert "laptop-100" in final.text and "publisher=micro" in final.text and "page=2" in final.text
    api = admin_client.get(f"/api/v1/software/{item.key}/devices" + params)
    assert api.json()["total"] == 101 and len(api.json()["items"]) == 1
    assert original.id not in {row["asset_id"] for row in api.json()["items"]}
