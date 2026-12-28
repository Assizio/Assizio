"""Synthetic installed software acceptance cases.

Core's tests. Those that need ee/ are in ee/tests/test_software_query.py.
"""

from dataclasses import replace

from app.models import AssetTag, SoftwareRequest, Tag
from app.register.services import software_query as query
from tests.test_supplier_policy import mapped, save  # noqa: F401


def test_only_tagged_services_have_visible_installations(db):
    connection, scope, vendor = mapped(db)
    tag = Tag(name="One", name_key="one")
    db.add(tag)
    db.flush()
    device, = query.products(db, scope)[0].devices
    db.add(AssetTag(asset_id=device, tag_id=tag.id))
    db.commit()
    service = replace(scope, identity="service", review=False, reconcile=False)
    assert not query.products(db, service)
    authorised = replace(service, unrestricted=False, tags=frozenset({tag.id}))
    assert len(query.products(db, authorised)) == 3
    for denied in (replace(authorised, review=True), replace(authorised, reconcile=True),
                   replace(authorised, tags=frozenset()), replace(authorised, unrestricted=True)):
        assert not query.products(db, denied)


def test_verified_requests_and_ambiguity(db, make_asset):
    _, scope, supplier = mapped(db, names=("Writer",))
    manual = make_asset(category="software", name="Writer", supplier_id=supplier.id)
    def request(outcome, supplier_id):
        db.add(SoftwareRequest(asset_id=manual.id, application_name="Writer", supplier_id=supplier_id,
                               purpose="internal", deployment="installed", decision=outcome))
        db.commit()

    request("approved", None)
    assert query.products(db, scope)[0].outcome == "review"
    request("denied", supplier.id)
    assert query.products(db, scope)[0].outcome == "denied"
    save(db, scope, "standing", "approved")
    db.commit()
    assert query.products(db, scope)[0].outcome == "denied"
    request("approved", supplier.id)
    assert query.products(db, scope)[0].outcome == "review"
    assert manual.name == "Writer"
