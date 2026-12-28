"""The governance signal registry (3.11.0, issue #521 Phase 2, Slice 2C, Scalability Contract #3).

Each check is written once in app/platform/services/signals.py and returns a standard GovernanceSignal tagged with the
framework controls it is evidence for; a batch costs a fixed number of statements however many entities it holds.

Core's tests. Those that need ee/ are in ee/tests/test_governance_signals.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from app.models import BusinessApplication, DeviceSecurity, DeviceSoftwarePosture, Supplier, User, today_utc, utcnow
from app.platform.services import signals
from app.platform.services.signals import GovernanceSignal, GovernanceSignalRegistry, risk_score


def _statements(db, run) -> int:
    conn = db.connection()
    seen = []

    def count(conn_, cursor, statement, *args):  # noqa: ARG001 - SQLAlchemy's signature
        seen.append(statement)

    event.listen(conn, "before_cursor_execute", count)
    try:
        run()
    finally:
        event.remove(conn, "before_cursor_execute", count)
    return len(seen)


@pytest.fixture()
def risky(db, make_asset, make_contract):
    today = today_utc()
    owner = User(email="leaver.signals@example.test", display_name="Lea Ver", role="viewer", is_active=False)
    db.add(owner)
    db.commit()
    supplier = Supplier(name="Acme Cloud Ltd", processes_personal_data=True, dpa_in_place=False)
    db.add(supplier)
    db.commit()
    app_ = BusinessApplication(name="Payroll", name_key="payroll", processes_pii=True, supplier_id=supplier.id,
                               owner_id=owner.id)
    db.add(app_)
    vulnerable = make_asset(name="Vulnerable server", owner_id=owner.id, classification=None,
                            support_end=today - timedelta(days=3))
    cert = make_asset(name="www.example.test", category="certificate", end_of_life=today + timedelta(days=10))
    expired = make_asset(name="old.example.test", category="certificate", end_of_life=today - timedelta(days=1))
    contract = make_contract(name="Hosting", end_date=today + timedelta(days=20), annual_cost=145000)
    calm = make_contract(name="Far away", end_date=today + timedelta(days=400))
    db.add_all([DeviceSecurity(asset_id=vulnerable.id, source="tenable", synced_at=utcnow(), critical=3, high=2),
                DeviceSoftwarePosture(company_id=vulnerable.company_id, asset_id=vulnerable.id,
                                      source_system="defender", external_url="https://security.microsoft.com/x",
                                      eos_software_count=2, last_synced_at=utcnow())])
    db.commit()
    return {"owner": owner, "supplier": supplier, "app": app_, "vulnerable": vulnerable, "cert": cert,
            "expired": expired, "contract": contract, "calm": calm}


def _refs(r):
    return [("person", r["owner"].id), ("supplier", r["supplier"].id), ("business_app", r["app"].id),
            ("asset", r["vulnerable"].id), ("certificate", r["cert"].id), ("certificate", r["expired"].id),
            ("contract", r["contract"].id), ("contract", r["calm"].id)]


def test_every_signal_is_registered_once_with_framework_controls():
    assert signals.SIGNAL_KEYS == ("dpa_missing", "critical_vulns", "eos_software", "coverage_gap",
                                   "owner_unconfirmed", "unclassified", "expiring_contract", "expiring_cert",
                                   "inactive_leaver")
    for entry in signals.REGISTRY.values():
        assert entry.framework_controls and all(":" in c for c in entry.framework_controls)
        assert any(c.startswith("ISO27001:A.") for c in entry.framework_controls)
    assert "ISO27001:A.5.19" in signals.REGISTRY["dpa_missing"].framework_controls


def test_the_registry_returns_standard_signals_for_each_check(db, risky):
    found = GovernanceSignalRegistry().evaluate(db, _refs(risky))
    assert all(isinstance(s, GovernanceSignal) for s in found)
    got = {(s.signal_key, s.entity_type, s.entity_id): s for s in found}
    r = risky
    assert set(got) == {
        ("dpa_missing", "supplier", r["supplier"].id),
        ("dpa_missing", "business_app", r["app"].id),
        ("critical_vulns", "asset", r["vulnerable"].id),
        ("eos_software", "asset", r["vulnerable"].id),
        ("owner_unconfirmed", "asset", r["vulnerable"].id),
        ("owner_unconfirmed", "business_app", r["app"].id),
        ("unclassified", "asset", r["vulnerable"].id),
        ("unclassified", "business_app", r["app"].id),
        ("expiring_contract", "contract", r["contract"].id),
        ("expiring_cert", "certificate", r["cert"].id),
        ("expiring_cert", "certificate", r["expired"].id),
        ("inactive_leaver", "person", r["owner"].id),
    }
    vulns = got[("critical_vulns", "asset", r["vulnerable"].id)]
    assert vulns.severity == "critical" and vulns.metrics["critical_vuln_count"] == 3
    assert vulns.framework_controls == ("ISO27001:A.8.8",)
    assert vulns.deep_links[0] == {"label": "Open in Assizio", "url": f"/assets/{r['vulnerable'].id}",
                                   "source": "assizio"}
    assert {"label": "Open Tenable", "url": "https://cloud.tenable.com", "source": "tenable"} in vulns.deep_links
    eos = got[("eos_software", "asset", r["vulnerable"].id)]
    assert eos.metrics["eos_software_count"] == 2 and "vendor support has ended" in eos.reason
    assert got[("expiring_contract", "contract", r["contract"].id)].metrics == {
        "days_to_expiry": 20, "annual_cost": 145000.0, "currency": "GBP"}
    assert got[("expiring_cert", "certificate", r["expired"].id)].severity == "critical"
    assert got[("expiring_cert", "certificate", r["cert"].id)].severity == "high"
    as_json = got[("dpa_missing", "supplier", r["supplier"].id)].as_dict()
    assert set(as_json) == {"signal_key", "severity", "reason", "framework_controls", "deep_links"}
    assert as_json["framework_controls"][0] == "ISO27001:A.5.19"


def test_a_signal_needs_its_condition(db, make_asset):
    signed = Supplier(name="Signed Ltd", processes_personal_data=True, dpa_in_place=True)
    no_pd = Supplier(name="No PD Ltd", processes_personal_data=False, dpa_in_place=False)
    db.add_all([signed, no_pd])
    active = User(email="here.signals@example.test", display_name="Still Here", role="viewer", is_active=True)
    db.add(active)
    db.commit()
    asset = make_asset(name="Quiet laptop")
    db.add(DeviceSecurity(asset_id=asset.id, source="tenable", synced_at=utcnow(), critical=0, high=5))
    db.commit()
    refs = [("supplier", signed.id), ("supplier", no_pd.id), ("person", active.id), ("asset", asset.id)]
    assert GovernanceSignalRegistry().evaluate(db, refs) == []


def test_a_batch_costs_the_same_statements_however_many_entities(db, make_asset):
    def batch(n):
        assets = [make_asset(name=f"Batch {n} {i}", classification=None) for i in range(n)]
        for a in assets:
            db.add(DeviceSecurity(asset_id=a.id, source="tenable", synced_at=utcnow(), critical=1))
        db.commit()
        return [("asset", a.id) for a in assets]

    small, large = batch(3), batch(60)
    registry = GovernanceSignalRegistry()
    few = _statements(db, lambda: registry.evaluate(db, small))
    many = _statements(db, lambda: registry.evaluate(db, large))
    assert few == many
    assert len(registry.evaluate(db, large)) == 120  # critical_vulns and unclassified on each


def test_unknown_signal_keys_are_refused_and_risk_buckets():
    with pytest.raises(KeyError):
        GovernanceSignalRegistry(["made_up"])

    def sig(severity):
        return GovernanceSignal("x", severity, "asset", 1, "", ())

    assert risk_score([]) == "none"
    assert risk_score([sig("low"), sig("medium")]) == "low"
    assert risk_score([sig("high"), sig("low")]) == "elevated"
    assert risk_score([sig("critical")]) == "critical"


def test_the_day_can_be_fixed(db, make_contract):
    contract = make_contract(name="Renews in spring", end_date=datetime(2027, 3, 1).date())
    registry = GovernanceSignalRegistry(["expiring_contract"])
    assert registry.evaluate(db, [("contract", contract.id)], today=datetime(2026, 6, 1).date()) == []
    found = registry.evaluate(db, [("contract", contract.id)], today=datetime(2027, 2, 20).date())
    assert found[0].metrics["days_to_expiry"] == 9
