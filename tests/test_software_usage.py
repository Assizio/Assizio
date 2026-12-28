"""Reports must retain source windows without inferring usage or adding overlapping figures."""

from dataclasses import replace
from datetime import datetime

import pytest

from app.connectors.services.saas_evidence import EvidenceSet, InstalledLink, Page
from app.connectors.services.saas_import import parse_batch
from app.connectors.services.software_catalogue import product_key
from app.connectors.services.software_usage import product_evidence, report, usage
from tests.helpers_collector_foundation import _connection  # noqa: F401
from tests.test_saas_evidence import scenario  # noqa: F401
from tests.test_saas_import import SAMPLE, page  # noqa: F401
from tests.test_software_inventory import feed, grant, product  # noqa: F401
from tests.test_saas_identity import directory  # noqa: F401  (fixtures)


def test_assignment_and_network_are_not_activity(db, scenario):
    evidence, scope, service, apps, tag = scenario
    visible = replace(scope, reconcile=False)
    rows = list(product_evidence(db, visible, evidence, product=service.product, delivery="saas"))
    assert {r.kind for r in rows} == {"assignment", "network", "configuration"}
    assert usage(rows).status == "Usage unknown" and not usage(rows).measurements
    assigned, = product_evidence(db, visible, evidence, product=service.product, delivery="saas", kind="assignment")
    assert assigned.assignment == "Assigned" and assigned.assigned_users == 2 and not assigned.measured
    assert not list(product_evidence(db, visible, evidence, product=service.product, delivery="saas", kind="activity"))
    with pytest.raises(ValueError):
        list(product_evidence(db, scope, evidence, product=service.product, delivery="saas", kind="unknown"))
    with pytest.raises(ValueError):
        list(product_evidence(db, scope, evidence, product=service.product, delivery="unknown"))


def test_overlapping_sources_keep_separate_windows_and_units(db, scenario):
    evidence, scope, service, apps, tag = scenario
    records = parse_batch(page(
        dict(SAMPLE, record_id="minutes", metric="active_time", unit="minutes", value=40),
        dict(SAMPLE, record_id="adjacent", window_start="2026-12-10T00:00:00Z",
             window_end="2026-12-10T10:00:00Z", last_activity=None, value=2)))
    extra = replace(evidence.pages[0], records=records)
    evidence = replace(evidence, pages=evidence.pages + (extra,))
    rows = list(product_evidence(db, scope, evidence, product=service.product, delivery="saas", kind="activity"))
    report = usage(rows)
    assert report.status == "Measured usage"
    assert sorted((m.unit, m.value, m.overlaps) for m in report.measurements) == [
        ("minutes", 40, False), ("users", 2, False), ("users", 10, True),
        ("users", 12, True), ("users", 12, True)]
    assert len({m.source for m in report.measurements}) == 2
    assert all(m.asset_id is None for m in report.measurements)
    assert all(m.last_activity == datetime(2026, 12, 7, 14, 21) for m in report.measurements if m.overlaps)
    with pytest.raises(ValueError):
        usage(evidence.evidence(db, scope))


def test_installed_product_needs_a_measured_source(db):
    connection = _connection(db, "defender")
    scope = grant(connection)
    feed(db, connection, [product()])
    key = product_key("Microsoft", "Example")
    link = InstalledLink(scope.company, connection.id, "client", key, "Example")

    def report(evidence):
        return list(product_evidence(db, scope, evidence, product=key, delivery="installed"))

    fresh, = report(EvidenceSet())
    assert fresh.imported_at and not fresh.last_activity and fresh.kind == "installation"
    assert usage([fresh]).status == "Usage unknown"
    sample = dict(record_id="event", product_ref="client", delivery="installed", kind="activity", device_ref="pc",
                  metric="launches", unit="launches", value=0, observed_at=SAMPLE["observed_at"],
                  window_start=SAMPLE["window_start"], window_end=SAMPLE["window_end"])
    zero = Page(scope.company, connection.id, parse_batch(page(sample)))
    evidence = EvidenceSet(installed_links=(link,), pages=(zero,))
    assert usage(report(evidence)).status == "Zero reported in measured periods"
    positive = replace(zero, records=parse_batch(page(dict(sample, value=3, last_activity=SAMPLE["last_activity"]))))
    current = replace(evidence, pages=(positive,))
    events = report(current)
    assert {r.asset_id for r in events} == {fresh.asset_id}
    measurement, = usage(events).measurements
    assert (measurement.unit, measurement.value) == ("launches", 3)
    assert measurement.window_start == datetime(2026, 12, 1)
    assert measurement.window_end == datetime(2026, 12, 8)
    assert measurement.last_activity == datetime(2026, 12, 7, 14, 21)
    assert not list(current.evidence(db, scope, delivery="saas"))
    assert usage(report(replace(current, installed_links=()))).status == "Usage unknown"
    assert not list(product_evidence(db, replace(scope, read=False), current, product=key, delivery="installed"))


def test_filtered_view_export_and_panel_use_same_rows(app, db, scenario):
    evidence, scope, service, apps, tag = scenario
    panel = app.state.templates.get_template("_software_usage.html").module.software_usage

    def view(grant, **filters):
        return report(db, grant, evidence, product=service.product, delivery="saas", **filters)

    full = view(scope)
    html = str(panel(full))
    assert "Assigned (2 direct)" in html and "Single sign-on unknown" in html
    assert "Internal · Approved" in html and "Customer · Not approved" in html
    assert "Last activity 7 Dec 2026 14:21 UTC" in html and html.count("Overlapping period") == 3
    assert len(full.rows) == len(list(full.export_rows())) == 6
    assert full.assets == {apps[0].asset_id}
    cloud = view(scope, purpose="internal", ai="feature", search="StUdIo-EAST")
    exported = list(cloud.export_rows())
    assert len(exported) == 3 and all(row["overlap"] and row["asset_id"] is None for row in exported)
    assert not cloud.assets
    for identity in ("person", "service"):
        limited = replace(scope, identity=identity, unrestricted=False, tags=frozenset({tag}), reconcile=False)
        filtered = view(limited)
        assert filtered.assets == {apps[0].asset_id} == {row["asset_id"] for row in filtered.export_rows()}
        assert filtered.usage.status == "Usage unknown" and not filtered.overlaps
        assert not view(limited, search=cloud.rows[0].source, kind="activity").rows
        assert "Measured usage" not in panel(filtered)
        denied = view(replace(limited, tags=frozenset()))
        assert not list(denied.export_rows()) and not denied.assets and not denied.rows


@pytest.mark.parametrize("grants", [
    {"review": True}, {"reconcile": True}, {"review": True, "reconcile": True}, {"unrestricted": True},
])
def test_conflicting_service_grants_block_linked_evidence_and_totals(db, scenario, grants):
    evidence, scope, service, apps, tag = scenario
    limited = replace(scope, identity="service", unrestricted=False, tags=frozenset({tag}), reconcile=False)
    assert list(evidence.operator_evidence(db, limited, supplier_id=service.operator_id))
    blocked = replace(limited, **grants)
    assert not list(evidence.operator_evidence(db, blocked, supplier_id=service.operator_id))
    view = report(db, blocked, evidence, product=service.product, delivery="saas")
    assert not view.rows and not view.assets and not list(view.export_rows())
    assert not view.usage.measurements
