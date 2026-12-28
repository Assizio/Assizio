"""Synthetic evidence from independent connections, with no live vendor calls.

Core's tests. Those that need ee/ are in ee/tests/test_software_inventory.py.
"""

from dataclasses import replace

import pytest

from app.connectors.base import DiscoveredSoftware
from app.connectors.reconcile import execute_sync
from app.connectors.services import software_catalogue as cat
from app.models import Asset, AssetTag, SoftwareDecision, SoftwareMapping, SoftwareObservation, Tag
from app.register.services import asset_merge
from tests.helpers_collector_foundation import _company, _connection, _device  # noqa: F401
from tests.replay import PushConnector  # noqa: F401
from tests.test_asset_merge import _user  # noqa: F401


def grant(connection):
    return cat.Scope(connection.company_id, read=True, unrestricted=True, review=True, reconcile=True)


def product(source="defender", device="pc", publisher="Microsoft", version="1", **fields):
    return DiscoveredSoftware(source, publisher, "Example", version, device, **fields)


def feed(db, connection, rows, device="pc", serial="S1", complete=True):
    devices = [_device(1, source=connection.kind, external_id=device, serial_number=serial,
                       hostname=device, mac_addresses=[], is_virtual=False)] if device else []
    connector = PushConnector(connection.kind, devices, rows, True)
    connector.inventory_complete = complete
    run = execute_sync(db, connection, connector, "fixture")
    assert run.status == ("ok" if complete else "error"), run.error
    return run


def test_replay_and_absence_apply_to_completed_device_and_connection_only(db):
    a, b = _connection(db, "defender"), _connection(db, "snow")
    feed(db, a, [product(), product(), product(device="unknown")])
    feed(db, a, [product()])
    feed(db, b, [product("snow")])
    feed(db, a, [], complete=False)
    feed(db, a, [], device=None)
    assert db.query(SoftwareObservation).filter_by(closed_at=None).count() == 3
    feed(db, a, [])
    assert {(e.observation.integration_id, e.observation.device) for e in cat.evidence(db, grant(a))} == {
        (a.id, "unknown"), (b.id, "pc")}
    feed(db, a, [product()])
    assert db.query(SoftwareObservation).count() == 4


def test_two_sources_two_versions_one_merged_laptop_and_one_decision(db):
    a, b = _connection(db, "defender"), _connection(db, "snow")
    scope = grant(a)
    feed(db, a, [product(), product(version="2")])
    feed(db, b, [product("snow", "pc2")], device="pc2", serial="S2")
    key = cat.product_key("Microsoft", "Example")
    ids = sorted(cat.counts(db, scope)[key]["devices"])
    assert len(ids) == 2
    asset_merge.merge(db, db.get(Asset, ids[1]), db.get(Asset, ids[0]), _user(db))
    cat.decide(db, scope, key, "approved")
    db.commit()
    assert cat.counts(db, scope)[key] == dict(devices={ids[0]}, observations=3, versions={"1", "2"})
    assert {e.decision for e in cat.evidence(db, scope)} == {"approved"}


@pytest.mark.parametrize("identity", ["person", "service"])
def test_visibility_before_counts_and_reconciliation(db, identity):
    connection = _connection(db, "defender")
    scope = grant(connection)
    feed(db, connection, [product(), product(device="unknown")])
    feed(db, connection, [product(device="second")], device="second", serial="S2")
    target = next(e.asset_id for e in cat.evidence(db, scope) if e.observation.device == "pc")
    tag = Tag(name="Allowed", name_key="allowed")
    db.add(tag)
    db.flush()
    db.add(AssetTag(asset_id=target, tag_id=tag.id))
    db.commit()
    limited = replace(scope, unrestricted=False, tags=frozenset({tag.id}), identity=identity,
                      reconcile=False, review=False)
    assert [e.asset_id for e in cat.evidence(db, limited)] == [target]
    assert list(cat.counts(db, limited).values()) == [dict(devices={target}, observations=1, versions={"1"})]
    assert len(list(cat.evidence(db, scope))) == 3
    if identity == "service":
        for denied in (replace(limited, tags=frozenset(), unrestricted=True),
                       replace(limited, reconcile=True), replace(limited, review=True)):
            assert not denied.allowed() and not cat.counts(db, denied)
        with pytest.raises(PermissionError):
            cat.change(db, replace(scope, identity="service"), "publisher", "A", "B", actor="service", apply=True)
    assert len(list(cat.evidence(db, replace(scope, reconcile=False)))) == 2
    for denied in [replace(scope, unrestricted=False), replace(scope, read=False),
                   replace(limited, unrestricted=True), replace(scope, identity="unknown")]:
        assert not denied.allowed()
        assert not cat.counts(db, denied)
        assert not db.execute(cat.membership(db, denied)).all()
    with pytest.raises(PermissionError):
        cat.change(db, limited, "publisher", "A", "B", actor="reviewer", apply=True)


def test_alias_corrections_and_split_are_company_specific(db):
    a = _connection(db, "defender")
    b = _connection(db, "defender", company=_company(db, "Other"))
    for connection in (a, b):
        feed(db, connection, [product(), product(publisher="Microsoft Corporation"),
                              product(publisher="Microsoft Ltd"), product(publisher=None)])
    scope = grant(a)
    assert cat.suggestions("Microsoft")
    assert len(cat.counts(db, scope)) == 4
    args = db, scope, "publisher", "Microsoft Corporation", "Microsoft"
    assert cat.change(*args, actor="reviewer")["observations"] == 1
    assert db.query(SoftwareMapping).count() == 0
    cat.change(*args, apply=True, actor="reviewer")
    assert len(cat.counts(db, scope)) == 3 and len(cat.counts(db, grant(b))) == 4
    key = cat.product_key("Microsoft", "Example")
    decision = SoftwareDecision(company_id=a.company_id, product=key, decision="approved", needs_review=False)
    db.add(decision)
    db.commit()
    assert {e.observation.publisher for e in cat.evidence(db, scope) if e.decision} == {
        "Microsoft", "Microsoft Corporation"}
    cat.change(db, scope, "publisher", "Microsoft Corporation", None, apply=True, actor="reviewer")
    db.commit()
    assert decision.needs_review and not any(e.decision for e in cat.evidence(db, scope))
    assert len(cat.counts(db, scope)) == 4
    assert db.query(SoftwareMapping).order_by(SoftwareMapping.id.desc()).first().previous == "microsoft"


def test_reviewed_identifier_product_merge_and_split_preserve_versions_and_variants(db):
    connection = _connection(db, "defender")
    scope = grant(connection)
    feed(db, connection, [product(application_id="app"), product(application_id="app", version="2"),
                          product(application_id="app", edition="Pro"), product(platform="Linux"),
                          product(publisher="Other"), product(publisher=None)])
    entries = list(cat.evidence(db, scope))
    unknown = next(e.product for e in entries if e.match == "unknown")
    with pytest.raises(ValueError):
        cat.decide(db, scope, unknown, "approved")
    source = cat.source_key(next(e.observation for e in entries if e.observation.version == "2"))
    target = cat.product_key("Other", "Example")
    assert len(cat.counts(db, scope)) == 5
    for kind, lookup in [("source", source), ("product", cat.product_key("Microsoft", "Example"))]:
        detail = cat.change(db, scope, kind, lookup, target, actor="reviewer", apply=True)
        assert detail["observations"] == 2
        assert len(cat.counts(db, scope)) == 4
        cat.change(db, scope, kind, lookup, None, actor="reviewer", apply=True)
        assert len(cat.counts(db, scope)) == 5
    cat.change(db, scope, "reseller", "Microsoft", "Other", actor="reviewer", apply=True)
    assert len(cat.counts(db, scope)) == 5


def test_an_installed_limit_also_applies_during_reconciliation(db):
    from app.platform.services import access

    connection = _connection(db, "defender")
    feed(db, connection, [product(), product(device="missing")])
    scope = grant(connection)
    db.info[access.INFO_KEY] = frozenset({9999})
    try:
        assert list(cat.evidence(db, scope)) == []
    finally:
        db.info.pop(access.INFO_KEY)


def test_partial_listing_never_reports_current_inventory(db):
    connection = _connection(db, "defender")
    scope = grant(connection)
    connection.last_status = "partial"
    assert cat.status(db, scope, connection.id) == "pending"
    feed(db, connection, [product()])
    assert cat.status(db, scope, connection.id) == "current"
    connection.last_status = "partial"
    assert cat.status(db, scope, connection.id) == "stale"
    assert len(cat.counts(db, scope)) == 1
