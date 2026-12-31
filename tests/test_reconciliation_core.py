"""Core tests for Wave 13 Slice 13.1: expanded match keys (bios_uuid, cloud_instance_id, edr_agent_id),
AssetDoNotMerge rules, immutable ReconciliationDecision history, and Core /reconciliation queue UI.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.connectors.base import Connector, DiscoveredDevice
from app.connectors.reconcile import run_sync
from app.models import (
    Asset,
    AssetDoNotMerge,
    Company,
    Integration,
    ReconciliationDecision,
    ReconciliationQueueItem,
    SourceRecord,
    User,
)
from app.register.services import asset_merge, person_erasure


def _signed_in(client: TestClient, db, email: str, role: str) -> TestClient:
    user = User(email=email, display_name=email.split("@")[0], role=role, is_active=True)
    db.add(user)
    db.commit()
    resp = client.post(f"/test/sign-in/{user.id}")
    assert resp.status_code == 200
    client.csrf_token = resp.json()["csrf"]
    return client


class _StubConnector(Connector):
    def __init__(self, kind: str, devices: list[DiscoveredDevice]):
        super().__init__({}, {})
        self.kind = kind
        self._devices = devices

    def test(self):
        return True, "ok"

    def fetch_devices(self):
        return list(self._devices)


def test_bios_uuid_matches_renamed_machine_and_distinguishes_duplicate_serials(db):
    """Expanded match keys: renamed machine matches via bios_uuid; duplicate serial with distinct bios_uuid conflicts."""
    company_id = db.query(Company.id).first()[0]
    int1 = Integration(kind="intune", name="Intune A", enabled=True, company_id=company_id)
    int2 = Integration(kind="intune", name="Intune B", enabled=True, company_id=company_id)
    db.add_all([int1, int2])
    db.commit()

    # 1. Initial sync creates asset with serial + bios_uuid
    d1 = DiscoveredDevice(
        source="intune",
        external_id="dev-1",
        hostname="vm-original",
        serial_number="SN-CLONE-100",
        bios_uuid="11111111-2222-3333-4444-555555555555",
    )
    r1 = run_sync(db, int1, _StubConnector("intune", [d1]), actor="sync")
    db.commit()
    assert r1.created == 1
    orig = db.query(Asset).one()
    sr1 = db.query(SourceRecord).filter_by(external_id="dev-1").one()
    assert sr1.bios_uuid == "11111111-2222-3333-4444-555555555555"

    # 2. Renamed machine from second connection with NO serial, different hostname, SAME bios_uuid -> matches!
    d2_renamed = DiscoveredDevice(
        source="intune",
        external_id="dev-2-renamed",
        hostname="vm-renamed-prod",
        bios_uuid="11111111-2222-3333-4444-555555555555",
    )
    r2 = run_sync(db, int2, _StubConnector("intune", [d2_renamed]), actor="sync")
    db.commit()
    assert r2.created == 0 and (r2.updated + r2.unchanged) == 1
    assert db.query(Asset).count() == 1
    sr2 = db.query(SourceRecord).filter_by(external_id="dev-2-renamed").one()
    assert sr2.asset_id == orig.id and sr2.matched_on == "bios_uuid"

    # 3. Cloned VM with SAME serial_number ("SN-CLONE-100") but DIFFERENT bios_uuid -> conflict (never merges!)
    d3_clone = DiscoveredDevice(
        source="intune",
        external_id="dev-3-clone",
        hostname="vm-clone-02",
        serial_number="SN-CLONE-100",
        bios_uuid="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )
    r3 = run_sync(db, int2, _StubConnector("intune", [d2_renamed, d3_clone]), actor="sync")
    db.commit()
    assert r3.created == 1 and r3.conflicts == 1
    assert db.query(Asset).count() == 2

    # Conflict automatically queued into reconciliation_queue_items with both candidate asset IDs
    qitems = db.query(ReconciliationQueueItem).filter_by(status="open", reason="conflict").all()
    assert len(qitems) == 1
    assert orig.id in qitems[0].candidate_asset_ids and len(qitems[0].candidate_asset_ids) == 2

    # Re-syncing does not create duplicate open queue items
    run_sync(db, int2, _StubConnector("intune", [d2_renamed, d3_clone]), actor="sync")
    db.commit()
    assert db.query(ReconciliationQueueItem).filter_by(status="open", reason="conflict").count() == 1


def test_cloud_instance_id_and_edr_agent_id_match_keys(db):
    """cloud_instance_id and edr_agent_id correlate records across distinct connections; same-connection clones conflict."""
    company_id = db.query(Company.id).first()[0]
    int1 = Integration(kind="intune", name="Conn 1", enabled=True, company_id=company_id)
    int2 = Integration(kind="intune", name="Conn 2", enabled=True, company_id=company_id)
    int3 = Integration(kind="intune", name="Conn 3", enabled=True, company_id=company_id)
    db.add_all([int1, int2, int3])
    db.commit()

    run_sync(
        db,
        int1,
        _StubConnector(
            "intune",
            [
                DiscoveredDevice(
                    source="intune",
                    external_id="cloud-1",
                    hostname="az-vm-01",
                    cloud_instance_id="azure-vm-guid-999",
                    edr_agent_id="edr-sensor-777",
                )
            ],
        ),
        actor="sync",
    )
    db.commit()
    asset = db.query(Asset).one()

    # Match purely by cloud_instance_id from second connection
    run_sync(
        db,
        int2,
        _StubConnector(
            "intune",
            [DiscoveredDevice(source="intune", external_id="cloud-2", hostname="other-name", cloud_instance_id="AZURE-VM-GUID-999")],
        ),
        actor="sync",
    )
    db.commit()
    assert db.query(Asset).count() == 1
    assert db.query(SourceRecord).filter_by(external_id="cloud-2").one().matched_on == "cloud_instance_id"

    # Match purely by edr_agent_id from third connection
    run_sync(
        db,
        int3,
        _StubConnector(
            "intune",
            [DiscoveredDevice(source="intune", external_id="edr-3", hostname="another-name", edr_agent_id="EDR-SENSOR-777")],
        ),
        actor="sync",
    )
    db.commit()
    assert db.query(Asset).count() == 1
    sr_edr = db.query(SourceRecord).filter_by(external_id="edr-3").one()
    assert sr_edr.asset_id == asset.id and sr_edr.matched_on == "edr_agent_id"

    # Same connection (int2) reporting a second external_id with the same cloud_instance_id -> conflict (never collapses!)
    r_conflict = run_sync(
        db,
        int2,
        _StubConnector(
            "intune",
            [DiscoveredDevice(source="intune", external_id="cloud-2-clone", hostname="clone-name", cloud_instance_id="AZURE-VM-GUID-999")],
        ),
        actor="sync",
    )
    db.commit()
    assert r_conflict.conflicts == 1 and db.query(Asset).count() == 2


def test_reconciliation_ui_keep_separate_blocks_merge_until_removed_and_records_immutable_decisions(client, db, make_asset):
    """Full Core reconciliation UI flow: keep separate creates AssetDoNotMerge blocking asset_merge, remove allows merge."""
    editor = _signed_in(client, db, "rec-editor@example.test", "editor")
    a1 = make_asset(name="VM One", serial_number="SN-DUP-1", hostname="vm-one")
    a2 = make_asset(name="VM Two", serial_number="SN-DUP-1", hostname="vm-two")
    a3 = make_asset(name="VM Three", serial_number="SN-DUP-3", hostname="vm-three")

    q = ReconciliationQueueItem(
        company_id=a1.company_id,
        source_kind="intune",
        status="open",
        reason="conflict",
        incoming_label="VM Two",
        incoming_payload={"serial_number": "SN-DUP-1"},
        candidate_asset_ids=[a1.id, a2.id],
        match_key="serial",
        match_value="sn-dup-1",
    )
    db.add(q)
    db.commit()

    # 1. Queue index and detail render cleanly
    idx_resp = editor.get("/reconciliation")
    assert idx_resp.status_code == 200 and "VM Two" in idx_resp.text
    det_resp = editor.get(f"/reconciliation/items/{q.id}")
    assert det_resp.status_code == 200 and a1.asset_tag in det_resp.text and a2.asset_tag in det_resp.text

    # 2. Defer first -> records deferred decision, item stays open
    def_resp = editor.post(
        f"/reconciliation/items/{q.id}/defer",
        data={"csrf_token": editor.csrf_token, "reason": "Checking hypervisor BIOS UUID"},
        follow_redirects=False,
    )
    assert def_resp.status_code == 303
    db.expire_all()
    assert db.get(ReconciliationQueueItem, q.id).status == "open"
    assert db.query(ReconciliationDecision).filter_by(queue_item_id=q.id, decision="deferred").count() == 1

    # 3. Keep separate -> creates AssetDoNotMerge (canonical low < high) & resolves queue item
    sep_resp = editor.post(
        f"/reconciliation/items/{q.id}/keep-separate",
        data={
            "csrf_token": editor.csrf_token,
            "asset_a_id": str(a2.id),
            "asset_b_id": str(a1.id),
            "reason": "Two distinct VMs with cloned template serial",
        },
        follow_redirects=False,
    )
    assert sep_resp.status_code == 303
    db.expire_all()
    rule = db.query(AssetDoNotMerge).one()
    assert rule.asset_low_id == min(a1.id, a2.id) and rule.asset_high_id == max(a1.id, a2.id)
    assert db.get(ReconciliationQueueItem, q.id).status == "resolved"

    # 4. Manual asset_merge is BLOCKED by AssetDoNotMerge!
    user = db.query(User).filter_by(email="rec-editor@example.test").one()
    with pytest.raises(asset_merge.MergeError, match="Do not merge"):
        asset_merge.merge(db, a2, a1, user)

    # 5. Also add a Do-Not-Merge rule between a2 and a3, then remove (a1, a2) and merge a2 -> a1:
    #    rule (a2, a3) repoints cleanly to (a1, a3)!
    editor.post(
        "/reconciliation/do-not-merge",
        data={
            "csrf_token": editor.csrf_token,
            "asset_a_id": str(a2.id),
            "asset_b_id": str(a3.id),
            "reason": "Different physical rack",
        },
        follow_redirects=False,
    )
    del_resp = editor.post(
        f"/reconciliation/do-not-merge/{rule.id}/delete",
        data={"csrf_token": editor.csrf_token},
        follow_redirects=False,
    )
    assert del_resp.status_code == 303

    # Open a second queue item and resolve by Merge
    q2 = ReconciliationQueueItem(
        company_id=a1.company_id,
        source_kind="csv_import",
        status="open",
        reason="ambiguous_serial",
        incoming_label="VM Two Merge",
        candidate_asset_ids=[a1.id, a2.id],
        match_key="serial_number",
        match_value="sn-dup-1",
    )
    db.add(q2)
    db.commit()

    merge_resp = editor.post(
        f"/reconciliation/items/{q2.id}/merge",
        data={
            "csrf_token": editor.csrf_token,
            "source_asset_id": str(a2.id),
            "target_asset_id": str(a1.id),
            "reason": "Confirmed same laptop after re-image",
        },
        follow_redirects=False,
    )
    assert merge_resp.status_code == 303
    db.expire_all()
    assert db.get(Asset, a2.id).merged_into_asset_id == a1.id
    assert db.get(ReconciliationQueueItem, q2.id).status == "resolved"

    # Rule (a2, a3) repointed cleanly to (min(a1, a3), max(a1, a3))
    repointed = db.query(AssetDoNotMerge).one()
    assert (repointed.asset_low_id, repointed.asset_high_id) == (min(a1.id, a3.id), max(a1.id, a3.id))

    # Decision history tab renders all recorded decisions even if asset notes are cleared
    a1_live = db.get(Asset, a1.id)
    a1_live.notes = ""
    db.commit()
    dec_page = editor.get("/reconciliation?tab=decisions")
    assert dec_page.status_code == 200
    assert "Confirmed same laptop after re-image" in dec_page.text
    assert "Two distinct VMs with cloned template serial" in dec_page.text


def test_reconciliation_rbac_and_gdpr_erasure(app, db, make_asset):
    """Viewers get 403 on /reconciliation; GDPR erasure scrubs reviewer emails & reasons on new tables."""
    viewer = User(email="rec-viewer@example.test", display_name="Viewer", role="viewer", is_active=True)
    admin = User(email="rec-admin@example.test", display_name="Admin", role="admin", is_active=True)
    reviewer = User(email="rec-erase@example.test", display_name="Eraser", role="editor", is_active=True)
    db.add_all([viewer, admin, reviewer])
    db.commit()

    c = TestClient(app, follow_redirects=False)
    c.post(f"/test/sign-in/{viewer.id}")
    assert c.get("/reconciliation").status_code == 403

    a1 = make_asset(name="E1")
    a2 = make_asset(name="E2")
    rule = AssetDoNotMerge(
        company_id=a1.company_id,
        asset_low_id=min(a1.id, a2.id),
        asset_high_id=max(a1.id, a2.id),
        reason="Confirmed by rec-erase@example.test",
        created_by_id=reviewer.id,
        created_by_email=reviewer.email,
    )
    dec = ReconciliationDecision(
        company_id=a1.company_id,
        decision="kept_separate",
        candidate_asset_ids=[a1.id, a2.id],
        matching_keys={"serial_number": "sn-1"},
        conflicting_keys={"bios_uuid": ["a", "b"]},
        rule_outcome="conflict",
        reason="Checked with rec-erase@example.test",
        reviewer_id=reviewer.id,
        reviewer_email=reviewer.email,
    )
    db.add_all([rule, dec])
    db.commit()

    person_erasure.erase(db, reviewer, admin)
    db.commit()
    db.expire_all()
    r_after = db.get(AssetDoNotMerge, rule.id)
    d_after = db.get(ReconciliationDecision, dec.id)
    assert "rec-erase@example.test" not in r_after.created_by_email
    assert "rec-erase@example.test" not in r_after.reason
    assert "rec-erase@example.test" not in d_after.reviewer_email
    assert "rec-erase@example.test" not in d_after.reason
