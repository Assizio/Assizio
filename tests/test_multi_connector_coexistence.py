"""Wave 11 Slice 11.2: Multi-connector coexistence on DeviceSecurity*, DeviceSoftwarePosture*,
asset_merge, and Wave 10 dropped-table verification."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import inspect

from app.connectors.base import SecurityCounts
from app.connectors.services import device_security
from app.models import (
    DeviceSecurity,
    DeviceSecurityHistory,
    DeviceSoftwarePosture,
    Integration,
    SourceRecord,
    User,
    utcnow,
)
from app.platform.services import companies
from app.register.services import asset_merge

NOW = datetime(2026, 12, 30, 12, 0, 0)


def _integration(db, kind: str, name: str) -> Integration:
    row = Integration(
        kind=kind,
        name=name,
        name_key=name.lower(),
        company_id=companies.first_company(db).id,
        enabled=True,
        settings={},
    )
    db.add(row)
    db.flush()
    return row


def _link(db, integration: Integration, external_id: str, asset_id: int) -> SourceRecord:
    sr = SourceRecord(
        integration_id=integration.id,
        source=integration.kind,
        external_id=external_id,
        asset_id=asset_id,
        payload={},
    )
    db.add(sr)
    db.flush()
    return sr


def test_wave10_tables_are_dropped_in_migrated_schema(app):
    tables = set(inspect(app.state.engine).get_table_names())
    retired_w10 = {
        "quick_answer_lookups",
        "quick_answer_drafts",
        "problem_report_replies",
        "feature_request_supporters",
        "problem_reports",
        "support_operators",
        "telemetry_warnings",
        "telemetry_daily",
        "telemetry_errors",
        "telemetry_events",
    }
    assert retired_w10.isdisjoint(tables), retired_w10 & tables


def test_two_tenable_instances_coexist_and_aggregate_without_overwriting(db, make_asset):
    asset = make_asset(name="Dual-Scanned Server")
    tenable_us = _integration(db, "tenable", "Tenable US")
    tenable_eu = _integration(db, "tenable", "Tenable EU")
    _link(db, tenable_us, "us-host-1", asset.id)
    _link(db, tenable_eu, "eu-host-1", asset.id)
    db.commit()

    assert device_security.store(
        db, "tenable",
        {"us-host-1": SecurityCounts(critical=2, high=3, medium=1, low=0)},
        {"us-host-1"},
        now=NOW - timedelta(hours=2),
        integration_id=tenable_us.id,
    ) == 1
    assert device_security.store(
        db, "tenable",
        {"eu-host-1": SecurityCounts(critical=1, high=4, medium=2, low=5)},
        {"eu-host-1"},
        now=NOW,
        integration_id=tenable_eu.id,
    ) == 1
    db.commit()

    # Both rows coexist distinctly keyed by integration_id.
    rows = db.query(DeviceSecurity).filter_by(asset_id=asset.id, source="tenable").order_by(DeviceSecurity.integration_id).all()
    assert [(r.integration_id, r.critical, r.high) for r in rows] == [
        (tenable_us.id, 2, 3),
        (tenable_eu.id, 1, 4),
    ]
    hist = db.query(DeviceSecurityHistory).filter_by(asset_id=asset.id, source="tenable").all()
    assert {h.integration_id for h in hist} == {tenable_us.id, tenable_eu.id}

    # Updating US never touches EU; for_asset aggregates both cleanly.
    assert device_security.store(
        db, "tenable",
        {"us-host-1": SecurityCounts(critical=5, high=0, medium=0, low=0)},
        {"us-host-1"},
        now=NOW + timedelta(hours=1),
        integration_id=tenable_us.id,
    ) == 1
    db.commit()

    summary = device_security.for_asset(db, asset.id, now=NOW + timedelta(hours=1))["tenable"]
    assert summary.counts["critical"] == 6
    assert summary.counts["high"] == 4
    assert summary.counts["medium"] == 2
    assert summary.counts["low"] == 5
    assert summary.evidence_state == device_security.STATE_MEASURED

    # Marking US incomplete preserves US prior counts AND leaves EU measured_zero/measured untouched.
    assert device_security.mark_incomplete(
        db, "tenable", {"us-host-1"}, now=NOW + timedelta(hours=2), integration_id=tenable_us.id
    ) == 1
    db.commit()
    db.expire_all()
    by_int = {r.integration_id: r for r in db.query(DeviceSecurity).filter_by(asset_id=asset.id).all()}
    assert by_int[tenable_us.id].evidence_state == device_security.STATE_INCOMPLETE_IMPORT
    assert by_int[tenable_us.id].critical == 5
    assert by_int[tenable_eu.id].evidence_state == device_security.STATE_MEASURED
    assert by_int[tenable_eu.id].critical == 1
    # Combined state surfaces the unverified state honestly.
    assert device_security.for_asset(db, asset.id, now=NOW + timedelta(hours=2))["tenable"].evidence_state == (
        device_security.STATE_INCOMPLETE_IMPORT
    )
    assert device_security.unverified_by_asset(db, [asset.id], now=NOW + timedelta(hours=2))[asset.id]["tenable"] == (
        device_security.STATE_INCOMPLETE_IMPORT
    )


def test_asset_merge_preserves_distinct_integrations_and_dedupes_same_integration(db, make_asset):
    editor = db.query(User).filter_by(email="admin@example.test").one()
    survivor = make_asset(name="Survivor Host")
    duplicate = make_asset(name="Duplicate Host")
    ten_a = _integration(db, "tenable", "Tenable Merge A")
    ten_b = _integration(db, "tenable", "Tenable Merge B")
    def_a = _integration(db, "defender", "Defender Merge A")
    def_b = _integration(db, "defender", "Defender Merge B")

    db.add_all([
        # Same integration on both -> survivor wins, duplicate deduped.
        DeviceSecurity(asset_id=survivor.id, integration_id=ten_a.id, source="tenable", synced_at=NOW, critical=1),
        DeviceSecurity(asset_id=duplicate.id, integration_id=ten_a.id, source="tenable", synced_at=NOW, critical=9),
        # Distinct integration on duplicate -> preserved on survivor!
        DeviceSecurity(asset_id=duplicate.id, integration_id=ten_b.id, source="tenable", synced_at=NOW, critical=4),
        # Same for DeviceSoftwarePosture.
        DeviceSoftwarePosture(company_id=survivor.company_id, asset_id=survivor.id, integration_id=def_a.id,
                              source_system="defender", installed_app_count=10, last_synced_at=NOW),
        DeviceSoftwarePosture(company_id=duplicate.company_id, asset_id=duplicate.id, integration_id=def_a.id,
                              source_system="defender", installed_app_count=99, last_synced_at=NOW),
        DeviceSoftwarePosture(company_id=duplicate.company_id, asset_id=duplicate.id, integration_id=def_b.id,
                              source_system="defender", installed_app_count=25, last_synced_at=NOW),
    ])
    db.commit()

    asset_merge.merge(db, duplicate, survivor, editor)
    db.commit()

    sec_rows = {r.integration_id: r.critical for r in db.query(DeviceSecurity).filter_by(asset_id=survivor.id).all()}
    assert sec_rows == {ten_a.id: 1, ten_b.id: 4}

    pos_rows = {
        r.integration_id: r.installed_app_count
        for r in db.query(DeviceSoftwarePosture).filter_by(asset_id=survivor.id).all()
    }
    assert pos_rows == {def_a.id: 10, def_b.id: 25}


def test_legacy_null_integration_rows_still_upsert_cleanly(db, make_asset):
    asset = make_asset(name="Legacy Unscoped Device")
    db.add(SourceRecord(source="tenable", external_id="legacy-1", asset_id=asset.id, payload={}))
    db.commit()

    assert device_security.store(
        db, "tenable", {"legacy-1": SecurityCounts(critical=1)}, {"legacy-1"}, now=NOW, integration_id=None
    ) == 1
    assert device_security.store(
        db, "tenable", {"legacy-1": SecurityCounts(critical=3)}, {"legacy-1"}, now=NOW + timedelta(minutes=5),
        integration_id=None,
    ) == 1
    db.commit()

    row = db.query(DeviceSecurity).filter_by(asset_id=asset.id, source="tenable").one()
    assert row.integration_id is None and row.critical == 3
    assert utcnow() is not None


def test_deleting_two_integrations_cascades_without_unique_violation_or_ghost_rows(db, make_asset):
    """C1: deleting two integrations of the same kind sharing an asset must never raise
    UniqueViolation or leave immortal ghost double-count rows."""
    asset = make_asset(name="Cascade Host")
    ten_a = _integration(db, "tenable", "Tenable Delete A")
    ten_b = _integration(db, "tenable", "Tenable Delete B")
    _link(db, ten_a, "ta-1", asset.id)
    _link(db, ten_b, "tb-1", asset.id)
    db.commit()

    device_security.store(db, "tenable", {"ta-1": SecurityCounts(critical=3)}, {"ta-1"}, now=NOW, integration_id=ten_a.id)
    device_security.store(db, "tenable", {"tb-1": SecurityCounts(critical=4)}, {"tb-1"}, now=NOW, integration_id=ten_b.id)
    db.commit()

    for row in (ten_a, ten_b):
        db.delete(row)
    db.commit()
    db.expire_all()

    assert db.query(DeviceSecurity).filter_by(asset_id=asset.id).count() == 0
    assert db.query(DeviceSecurityHistory).filter_by(asset_id=asset.id).count() == 2


def test_real_integration_store_retires_legacy_null_row_preventing_double_count(db, make_asset):
    """C2: when an upgraded DB has a legacy integration_id IS NULL row and a real integration later syncs
    that asset, the legacy NULL row is retired so for_asset/signals never double-count it."""
    asset = make_asset(name="Upgraded Legacy Host")
    db.add(DeviceSecurity(asset_id=asset.id, integration_id=None, source="tenable", synced_at=NOW - timedelta(days=2),
                          critical=5))
    ten = _integration(db, "tenable", "Tenable Upgraded")
    _link(db, ten, "tu-1", asset.id)
    db.commit()

    device_security.store(db, "tenable", {"tu-1": SecurityCounts(critical=2)}, {"tu-1"}, now=NOW, integration_id=ten.id)
    db.commit()
    db.expire_all()

    sec_rows = db.query(DeviceSecurity).filter_by(asset_id=asset.id, source="tenable").all()
    assert len(sec_rows) == 1 and sec_rows[0].integration_id == ten.id and sec_rows[0].critical == 2


def test_for_asset_honest_state_and_stale_timestamp(db, make_asset):
    """H3: multi-instance Defender with (measured_zero + measured/None eos) does not misreport measured_zero;
    mixed fresh + stale reports the stale timestamp."""
    asset = make_asset(name="Multi Instance Honest")
    def_a = _integration(db, "defender", "Defender P2")
    def_b = _integration(db, "defender", "Defender Business")
    db.add_all([
        DeviceSecurity(asset_id=asset.id, integration_id=def_a.id, source="defender", synced_at=NOW,
                       evidence_state=device_security.STATE_MEASURED_ZERO, last_measured_at=NOW, eos=0, weaknesses=0),
        DeviceSecurity(asset_id=asset.id, integration_id=def_b.id, source="defender", synced_at=NOW,
                       evidence_state=device_security.STATE_MEASURED, last_measured_at=NOW, eos=None, weaknesses=0),
    ])
    db.commit()

    summary = device_security.for_asset(db, asset.id, now=NOW)["defender"]
    assert summary.evidence_state == device_security.STATE_MEASURED

    stale_at = NOW - timedelta(days=45)
    fresh_at = NOW - timedelta(hours=1)
    db.query(DeviceSecurity).filter_by(asset_id=asset.id, integration_id=def_a.id).update(
        {"synced_at": stale_at, "last_measured_at": stale_at, "evidence_state": device_security.STATE_MEASURED}
    )
    db.query(DeviceSecurity).filter_by(asset_id=asset.id, integration_id=def_b.id).update(
        {"synced_at": fresh_at, "last_measured_at": fresh_at}
    )
    db.commit()
    stale_summary = device_security.for_asset(db, asset.id, now=NOW)["defender"]
    assert stale_summary.evidence_state == device_security.STATE_STALE_OBSERVATION
    assert stale_summary.last_measured_at == stale_at
