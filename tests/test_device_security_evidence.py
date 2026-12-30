"""Core Three-Valued Evidence States (#115, #166).

Pins:
- Explicit states: measured, measured_zero, missing_row, incomplete_import, stale_observation.
- Listed device absent from sparse export (missing_row) NEVER overwrites prior dated counts with 0;
  preserves last valid counts and last_measured_at.
- Listed device never measured keeps NULL counts (not fake 0) and is never shown as Healthy.
- Incomplete imports (complete=False / mark_incomplete) preserve prior counts and flag incomplete_import.
- Observations older than STALE_OBSERVATION_DAYS (30 days) resolve as stale_observation and never show Healthy.
- Batched PostgreSQL ON CONFLICT DO UPDATE upsert handles multiple batches (> UPSERT_BATCH_SIZE) cleanly.
- suggestion_inbox.evaluate() blocks auto-closure of open vulnerability/posture suggestions when evidence
  is missing_row, incomplete_import, or stale_observation, and auto-resolves once verified measured_zero arrives.
- Asset Detail UI shows Option A honest badges, last-measured stamp, and Case guard notice.
"""
from __future__ import annotations

from datetime import timedelta

from app.collaboration.services import suggestion_inbox
from app.connectors.base import SecurityCounts
from app.connectors.services import device_security as ds
from app.models import Company, DeviceSecurity, Integration, SourceRecord, Suggestion, utcnow
from app.platform.services import signals


def _record(db, asset, source: str, ext: str, *, integration_id: int | None = None, at=None):
    db.add(
        SourceRecord(
            source=source,
            integration_id=integration_id,
            external_id=ext,
            asset_id=asset.id,
            synced_at=at or utcnow(),
        )
    )
    db.flush()


def test_missing_row_preserves_prior_dated_counts_and_never_zeroes(db, make_asset):
    now = utcnow().replace(microsecond=0)
    day1 = now - timedelta(days=5)
    asset = make_asset(name="Payroll API")
    _record(db, asset, "tenable", "t-1", at=day1)
    db.commit()

    # Sync 1: Tenable reports 2 critical, 4 high
    ds.store(db, "tenable", {"t-1": SecurityCounts(critical=2, high=4, medium=1, low=0)}, {"t-1"}, day1)
    db.commit()
    s1 = ds.for_asset(db, asset.id, now=day1)["tenable"]
    assert s1.evidence_state == ds.STATE_MEASURED
    assert s1.last_measured_at == day1
    assert s1.is_verified is True
    assert ds.health_for_assets(db, [asset.id], now=day1)[asset.id] == ds.Health("bad", "Critical")

    # Sync 2: Device still listed in Tenable asset inventory, but ABSENT from 30-day vuln export!
    ds.store(db, "tenable", {}, {"t-1"}, now)
    db.commit()
    s2 = ds.for_asset(db, asset.id, now=now)["tenable"]
    assert s2.evidence_state == ds.STATE_MISSING_ROW
    assert s2.is_verified is False
    assert s2.synced_at == now
    assert s2.last_measured_at == day1  # preserved original measurement timestamp
    assert s2.counts["critical"] == 2 and s2.counts["high"] == 4  # NEVER overwritten with 0!
    assert ds.health_for_assets(db, [asset.id], now=now)[asset.id] == ds.Health("bad", "Unverified · Critical")

    # Sync 3: Tenable explicitly confirms 0 open vulnerabilities -> measured_zero & Healthy
    later = now + timedelta(hours=2)
    ds.store(db, "tenable", {"t-1": SecurityCounts(critical=0, high=0, medium=0, low=0)}, {"t-1"}, later)
    db.commit()
    s3 = ds.for_asset(db, asset.id, now=later)["tenable"]
    assert s3.evidence_state == ds.STATE_MEASURED_ZERO
    assert s3.is_verified is True
    assert s3.last_measured_at == later
    assert ds.health_for_assets(db, [asset.id], now=later)[asset.id] == ds.Health("ok", "Healthy")


def test_unverified_states_never_show_healthy_on_asset_list(db, make_asset):
    now = utcnow().replace(microsecond=0)
    a_missing = make_asset(name="Never Scanned")
    a_incomplete = make_asset(name="Partial Import")
    a_stale = make_asset(name="Aged Clean Scan")
    a_clean = make_asset(name="Fresh Clean Scan")
    for a, ext in ((a_missing, "m1"), (a_incomplete, "i1"), (a_stale, "s1"), (a_clean, "c1")):
        _record(db, a, "tenable", ext, at=now)
    db.commit()

    ds.store(db, "tenable", {}, {"m1"}, now)
    ds.mark_incomplete(db, "tenable", {"i1"}, now)
    ds.store(db, "tenable", {"s1": SecurityCounts(critical=0, high=0, medium=0, low=0)}, {"s1"}, now - timedelta(days=45))
    ds.store(db, "tenable", {"c1": SecurityCounts(critical=0, high=0, medium=0, low=0)}, {"c1"}, now)
    db.commit()

    health = ds.health_for_assets(db, [a_missing.id, a_incomplete.id, a_stale.id, a_clean.id], now=now)
    assert health[a_missing.id] == ds.Health("warn", "Not in recent export")
    assert health[a_incomplete.id] == ds.Health("warn", "Incomplete import")
    assert health[a_stale.id] == ds.Health("muted", "Stale evidence")
    assert health[a_clean.id] == ds.Health("ok", "Healthy")

    assert ds.for_asset(db, a_stale.id, now=now)["tenable"].evidence_state == ds.STATE_STALE_OBSERVATION
    assert ds.for_asset(db, a_missing.id, now=now)["tenable"].has_counts is False


def test_batched_upsert_handles_multiple_batches_without_duplicates(db, make_asset, monkeypatch):
    monkeypatch.setattr(ds, "UPSERT_BATCH_SIZE", 2)
    now = utcnow().replace(microsecond=0)
    assets = [make_asset(name=f"Batch-{i}") for i in range(5)]
    for i, a in enumerate(assets):
        _record(db, a, "tenable", f"b-{i}", at=now)
    db.commit()

    counts = {f"b-{i}": SecurityCounts(critical=i, high=0, medium=0, low=0) for i in range(5)}
    written = ds.store(db, "tenable", counts, {f"b-{i}" for i in range(5)}, now)
    db.commit()
    assert written == 5
    assert db.query(DeviceSecurity).filter_by(source="tenable").count() == 5

    # Re-upsert in batches: row count stays 5, no duplicate key error
    written2 = ds.store(db, "tenable", {"b-0": SecurityCounts(critical=0, high=0, medium=0, low=0)},
                        {f"b-{i}" for i in range(5)}, now + timedelta(hours=1))
    db.commit()
    assert written2 == 5
    assert db.query(DeviceSecurity).filter_by(source="tenable").count() == 5
    assert ds.for_asset(db, assets[0].id, now=now + timedelta(hours=1))["tenable"].evidence_state == ds.STATE_MEASURED_ZERO
    assert ds.for_asset(db, assets[3].id, now=now + timedelta(hours=1))["tenable"].evidence_state == ds.STATE_MISSING_ROW
    assert ds.for_asset(db, assets[3].id, now=now + timedelta(hours=1))["tenable"].counts["critical"] == 3


def test_suggestion_inbox_blocks_auto_closure_on_unverified_evidence(db, make_asset):
    now = utcnow().replace(microsecond=0)
    company = db.query(Company).order_by(Company.id).first()
    asset = make_asset(name="PII DB", contains_personal_data=True)
    _record(db, asset, "tenable", "pii-1", at=now)
    # Seed an open suggestion referencing critical_vulns, while current DeviceSecurity row is missing_row (NULL counts)
    ds.store(db, "tenable", {}, {"pii-1"}, now)
    row = Suggestion(
        company_id=company.id,
        tier="deterministic",
        rule_key="compound_pii_risk",
        fingerprint=f"compound_pii_risk:asset:{asset.id}",
        severity="critical",
        entity_type="asset",
        entity_id=asset.id,
        title="Personal-data asset has critical vulnerabilities",
        rationale="2 open critical vulnerabilities",
        evidence_json={"signal_keys": ["critical_vulns"]},
        status="pending",
        created_at=now - timedelta(days=2),
        updated_at=now - timedelta(days=2),
    )
    db.add(row)
    db.commit()

    # Evaluate compound_pii_risk: because Tenable evidence is missing_row, auto-closure MUST be blocked!
    res = suggestion_inbox.evaluate(db, company.id, rule_keys=["compound_pii_risk"], now=now)
    db.commit()
    db.refresh(row)
    assert res.auto_resolved == 0
    assert row.status == "pending"
    assert (row.evidence_json or {}).get("auto_close_blocked") == ds.STATE_MISSING_ROW

    # Mark incomplete_import -> still blocked!
    ds.mark_incomplete(db, "tenable", {"pii-1"}, now + timedelta(hours=1))
    db.commit()
    suggestion_inbox.evaluate(db, company.id, rule_keys=["compound_pii_risk"], now=now + timedelta(hours=1))
    db.commit()
    db.refresh(row)
    assert row.status == "pending"
    assert (row.evidence_json or {}).get("auto_close_blocked") == ds.STATE_INCOMPLETE_IMPORT

    # Fresh verified measured_zero arrives -> NOW auto-resolves cleanly!
    later = now + timedelta(hours=2)
    ds.store(db, "tenable", {"pii-1": SecurityCounts(critical=0, high=0, medium=0, low=0)}, {"pii-1"}, later)
    db.commit()
    res_clear = suggestion_inbox.evaluate(db, company.id, rule_keys=["compound_pii_risk"], now=later)
    db.commit()
    db.refresh(row)
    assert res_clear.auto_resolved == 1
    assert row.status == "auto_resolved"


def test_asset_detail_and_signals_render_option_a_honest_evidence(admin_client, db, make_asset):
    now = utcnow().replace(microsecond=0)
    day1 = now - timedelta(days=10)
    db.add(Integration(kind="tenable", enabled=True, settings={}, first_synced_at=day1))
    asset = make_asset(name="FIN-APP-04")
    _record(db, asset, "tenable", "fin-4", at=day1)
    ds.store(db, "tenable", {"fin-4": SecurityCounts(critical=2, high=4, medium=0, low=0)}, {"fin-4"}, day1)
    ds.store(db, "tenable", {}, {"fin-4"}, now)
    db.commit()

    # Governance signal qualifies preserved count with missing_row state
    sigs = signals.GovernanceSignalRegistry(["critical_vulns"]).evaluate(db, [("asset", asset.id)], today=now.date())
    assert len(sigs) == 1
    assert "not in recent export" in sigs[0].reason.lower()
    assert sigs[0].metrics["evidence_state"] == ds.STATE_MISSING_ROW

    # Asset Detail page renders Option A badges, preserved counts, last-measured date, and Case guard
    page = admin_client.get(f"/assets/{asset.id}").text
    assert "Not in recent export" in page
    assert "Case guard" in page
    assert "Critical: 2" in page
    assert "None critical or high" not in page


def test_hardening_all_none_same_tx_co_linked_partial_and_cross_tool(db, make_asset):
    """Pins adversarial review findings #1, #2, #3, #4, #5, #6, #7, #10."""
    from app.register.services import verdict as verdict_service

    now = utcnow().replace(microsecond=0)
    day1 = now - timedelta(days=3)

    # #1 & #2: Same-transaction Core upsert visibility + all-None SecurityCounts treated as missing_row
    a1 = make_asset(name="SameTx-And-AllNone")
    _record(db, a1, "tenable", "st-1", at=day1)
    ds.store(db, "tenable", {"st-1": SecurityCounts(critical=4, high=1, medium=0, low=0)}, {"st-1"}, day1)
    # No db.commit() here! Next store() passes all-None / negative SecurityCounts -> must preserve crit=4 as missing_row
    ds.store(db, "tenable", {"st-1": SecurityCounts(critical=-1, high=None, medium=None, low=None)}, {"st-1"}, now)
    s_same_tx = ds.for_asset(db, a1.id, now=now)["tenable"]
    assert s_same_tx.evidence_state == ds.STATE_MISSING_ROW
    assert s_same_tx.counts["critical"] == 4
    assert s_same_tx.last_measured_at == day1
    # Now explicitly clear to 0 in SAME transaction -> must NOT resurrect crit=4 on subsequent read or missing_row
    later = now + timedelta(hours=1)
    ds.store(db, "tenable", {"st-1": SecurityCounts(critical=0, high=0, medium=0, low=0)}, {"st-1"}, later)
    assert ds.for_asset(db, a1.id, now=later)["tenable"].evidence_state == ds.STATE_MEASURED_ZERO
    assert ds.for_asset(db, a1.id, now=later)["tenable"].counts["critical"] == 0

    # #5: Merged asset with two Tenable records where ext-1=0 and ext-2 is absent from 30d export -> preserves prior crit=3
    a_merged = make_asset(name="Merged-Host")
    _record(db, a_merged, "tenable", "m-1", at=day1)
    _record(db, a_merged, "tenable", "m-2", at=day1)
    ds.store(db, "tenable", {"m-1": SecurityCounts(critical=0, high=0, medium=0, low=0),
                             "m-2": SecurityCounts(critical=3, high=0, medium=0, low=0)}, {"m-1", "m-2"}, day1)
    ds.store(db, "tenable", {"m-1": SecurityCounts(critical=0, high=0, medium=0, low=0)}, {"m-1", "m-2"}, now)
    s_merged = ds.for_asset(db, a_merged.id, now=now)["tenable"]
    assert s_merged.evidence_state == ds.STATE_MISSING_ROW
    assert s_merged.counts["critical"] == 3 and s_merged.last_measured_at == day1

    # #6: Partial sync (complete=False) with truncated counts preserves prior valid counts & timestamp
    a_partial = make_asset(name="Partial-Host")
    _record(db, a_partial, "defender", "p-1", at=day1)
    ds.store(db, "defender", {"p-1": SecurityCounts(eos=5, eos_upcoming=0, weaknesses=10)}, {"p-1"}, day1, complete=True)
    ds.store(db, "defender", {"p-1": SecurityCounts(eos=0, eos_upcoming=0, weaknesses=0)}, {"p-1"}, now, complete=False)
    s_partial = ds.for_asset(db, a_partial.id, now=now)["defender"]
    assert s_partial.evidence_state == ds.STATE_INCOMPLETE_IMPORT
    assert s_partial.counts["eos"] == 5 and s_partial.last_measured_at == day1

    # #10: Freshly verified Tenable Critical stays "Critical" even if Defender is missing_row
    a_cross = make_asset(name="CrossTool-Host")
    _record(db, a_cross, "tenable", "ct-t", at=now)
    _record(db, a_cross, "defender", "ct-d", at=now)
    ds.store(db, "tenable", {"ct-t": SecurityCounts(critical=2, high=0, medium=0, low=0)}, {"ct-t"}, now)
    ds.store(db, "defender", {}, {"ct-d"}, now)
    assert ds.health_for_assets(db, [a_cross.id], now=now)[a_cross.id] == ds.Health("bad", "Critical")

    # #7: asset_verdict never returns QUIET when tenable evidence is unverified
    a_unver = make_asset(name="Unverified-Clean")
    _record(db, a_unver, "tenable", "uv-1", at=now)
    ds.store(db, "tenable", {}, {"uv-1"}, now)
    verdicts = verdict_service.asset_verdict(a_unver, None, [], ds.for_asset(db, a_unver.id, now=now), now.date())
    assert any("unverified" in s.text.lower() for s in verdicts)

    # #3 & #4: compound_pii_risk triggered ONLY by owner_unconfirmed resolves even if Tenable is missing_row,
    # and auto_close_blocked is cleaned up on resolution
    company = db.query(Company).order_by(Company.id).first()
    a_owner = make_asset(name="PII-OwnerOnly", contains_personal_data=True)
    _record(db, a_owner, "tenable", "po-1", at=now)
    ds.store(db, "tenable", {}, {"po-1"}, now)
    sugg = Suggestion(
        company_id=company.id,
        tier="deterministic",
        rule_key="compound_pii_risk",
        fingerprint=f"compound_pii_risk:asset:{a_owner.id}",
        severity="high",
        entity_type="asset",
        entity_id=a_owner.id,
        title="Owner unconfirmed on PII asset",
        rationale="Owner unconfirmed",
        evidence_json={"signal_keys": ["owner_unconfirmed"]},
        status="pending",
        created_at=day1,
        updated_at=day1,
    )
    db.add(sugg)
    db.commit()
    suggestion_inbox.evaluate(db, company.id, rule_keys=["compound_pii_risk"], now=now)
    db.commit()
    db.refresh(sugg)
    assert sugg.status == "auto_resolved"
    assert "auto_close_blocked" not in (sugg.evidence_json or {})

    # Whole-wave High #1: Retired asset does NOT get trapped by auto_close_blocked when security row is unverified
    a_retired = make_asset(name="Retired-PII", contains_personal_data=True, lifecycle_stage="retired")
    _record(db, a_retired, "tenable", "ret-1", at=now)
    ds.store(db, "tenable", {}, {"ret-1"}, now)
    sugg_ret = Suggestion(
        company_id=company.id,
        tier="deterministic",
        rule_key="compound_pii_risk",
        fingerprint=f"compound_pii_risk:asset:{a_retired.id}",
        severity="critical",
        entity_type="asset",
        entity_id=a_retired.id,
        title="Retired PII host",
        rationale="Historical critical vuln",
        evidence_json={"signal_keys": ["critical_vulns"]},
        status="pending",
        created_at=day1,
        updated_at=day1,
    )
    db.add(sugg_ret)
    db.commit()
    suggestion_inbox.evaluate(db, company.id, rule_keys=["compound_pii_risk"], now=now)
    db.commit()
    db.refresh(sugg_ret)
    assert sugg_ret.status == "auto_resolved"

