"""Wave 12 Slice 12.1: Scalable per-integration sync engine, bounded striped match-key locks,
ascending Asset.id FOR UPDATE row locking, steady-state tag_counters non-blocking, and
functional/GIN indexed batched matching."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker

from app.connectors.base import Connector, DiscoveredDevice
from app.connectors.reconcile import INTEGRATION_SYNC_LOCK_CLASS, MATCH_KEY_LOCK_CLASS, _TagAllocator, run_sync
from app.connectors.services import asset_matching
from app.models import Asset, Integration, SourceRecord
from app.platform.services import companies


class _FakeConnector(Connector):
    kind = "intune"
    label = "Fake"

    def __init__(self, kind: str, devices: list[DiscoveredDevice], *, on_fetch=None):
        self.kind = kind
        self._devices = devices
        self._on_fetch = on_fetch
        self.provides_software = False

    def test(self) -> tuple[bool, str]:
        return True, "ok"

    def fetch_devices(self):
        if self._on_fetch is not None:
            self._on_fetch()
        return list(self._devices)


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


def _explain(db, stmt) -> str:
    compiled = stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    return "\n".join(db.execute(text(f"EXPLAIN {compiled}")).scalars().all())


def test_functional_and_gin_indexes_used_by_actual_batched_index_statements(db):
    """Verify PostgreSQL uses all 4 functional B-tree indexes and the GIN MAC index on the actual
    SQLAlchemy statements produced by BatchedAssetIndex."""
    from sqlalchemy import insert

    cid = companies.first_company(db).id
    rows = [
        {
            "company_id": cid,
            "asset_tag": f"HW-PLAN-{i:05d}",
            "name": f"Indexed Host {i}",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "source": "manual",
            "serial_number": f"SN-PLAN-{i:04d}",
            "entra_device_id": f"entra-plan-{i:04d}",
            "hostname": f"hostplan{i}.corp.example.test",
            "mac_addresses": [f"aa:bb:cc:dd:{i // 256:02x}:{i % 256:02x}"],
        }
        for i in range(1500)
    ]
    db.execute(insert(Asset), rows)
    db.commit()
    db.execute(text("ANALYZE assets"))

    idx = asset_matching.BatchedAssetIndex(company_id=cid)

    db.execute(text("SET LOCAL enable_seqscan = off"))
    tag_plan = _explain(db, idx.tag_stmt(["hw-plan-00001"]))
    serial_plan = _explain(db, idx.serial_stmt(["sn-plan-0001"]))
    entra_plan = _explain(db, idx.entra_stmt(["entra-plan-0002"]))
    host_plan = _explain(db, idx.host_stmt(["hostplan3"]))
    mac_plan = _explain(db, idx.mac_stmt(list(asset_matching.mac_lookup_variants("aa:bb:cc:dd:00:04"))))
    db.rollback()

    assert "ix_assets_lower_tag" in tag_plan
    assert "ix_assets_lower_serial" in serial_plan
    assert "ix_assets_lower_entra" in entra_plan
    assert "ix_assets_short_host" in host_plan
    assert "ix_assets_mac_addresses_gin" in mac_plan


def test_batched_index_loads_serial_entra_mac_variants_and_tab_whitespace(db, make_asset):
    """BatchedAssetIndex splits > batch_size identifiers into bounded queries, omits unrelated rows,
    and matches legacy uppercase/hyphenated MACs and tab/newline-padded serials."""
    cid = companies.first_company(db).id
    unrelated = make_asset(name="Unrelated Asset", serial_number="SN-UNRELATED", hostname="ignore.local")
    targets = [
        make_asset(name=f"Batch Asset {i}", serial_number=f"SN-BATCH-{i:04d}", hostname=f"batch{i}.local")
        for i in range(7)
    ]
    legacy_mac_asset = make_asset(name="Legacy MAC Host", mac_addresses=["AA-BB-CC-DD-EE-FF"])
    tab_serial_asset = make_asset(name="Tab Serial Host", serial_number="SN-TAB-1\t\n", entra_device_id=" ENTRA-TAB-1\t")
    db.commit()

    devices = [
        DiscoveredDevice(source="intune", external_id=f"ext-{i}", serial_number=f"sn-batch-{i:04d}")
        for i in range(7)
    ]
    idx = asset_matching.BatchedAssetIndex.for_devices(db, devices, company_id=cid, batch_size=3)
    assert idx.query_count == 3
    assert set().union(*idx.serial.values()) == {a.id for a in targets}
    assert unrelated.id not in set().union(*idx.serial.values())

    # Legacy hyphenated uppercase MAC + tab-padded serial/Entra ID all match via BatchedAssetIndex!
    idx2 = asset_matching.BatchedAssetIndex.for_devices(
        db,
        [
            DiscoveredDevice(source="tenable", external_id="t-mac", mac_addresses=["aa:bb:cc:dd:ee:ff"]),
            DiscoveredDevice(source="intune", external_id="i-tab", serial_number="sn-tab-1", entra_device_id="entra-tab-1"),
        ],
        company_id=cid,
    )
    assert idx2.mac["aa:bb:cc:dd:ee:ff"] == {legacy_mac_asset.id}
    assert idx2.serial["sn-tab-1"] == {tab_serial_asset.id}
    assert idx2.entra["entra-tab-1"] == {tab_serial_asset.id}


def test_match_key_hashes_are_deterministic_sorted_and_bounded_by_lock_stripes():
    cid = 1
    h1 = asset_matching.match_key_hashes(
        cid,
        serials=["SN-B", "sn-a", "SN-B", "00000000"],
        short_hosts=["Host2.corp", "host1"],
        macs=["AA-BB-CC-DD-EE-02", "aa:bb:cc:dd:ee:01"],
    )
    h2 = asset_matching.match_key_hashes(
        cid,
        serials=["sn-a", "SN-B"],
        short_hosts=["HOST1.example.org", "host2"],
        macs=["aa:bb:cc:dd:ee:01", "AA:BB:CC:DD:EE:02"],
    )
    assert h1 == h2
    assert h1 == sorted(set(h1))
    assert all(0 <= k < asset_matching.LOCK_STRIPES for k in h1)

    # Even 5,000 devices stay strictly bounded to <= LOCK_STRIPES advisory locks (never exhausting shared memory).
    many = asset_matching.match_key_hashes(cid, serials=[f"SN-SCALE-{i:05d}" for i in range(5000)])
    assert len(many) <= asset_matching.LOCK_STRIPES


def test_independent_steady_state_connectors_do_not_block_each_other_on_tag_counters(db, make_asset):
    """Per-integration locking + on-demand tag_counters locking lets two steady-state connectors
    update disjoint assets concurrently without either blocking on RECONCILE_LOCK_ID or tag_counters."""
    engine = db.get_bind()
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    asset_a = make_asset(name="Steady A", serial_number="SN-STEADY-A", hostname="steady-a")
    asset_b = make_asset(name="Steady B", serial_number="SN-STEADY-B", hostname="steady-b")
    int_a = _integration(db, "intune", "Intune Steady A")
    int_b = _integration(db, "defender", "Defender Steady B")
    db.add_all([
        SourceRecord(integration_id=int_a.id, source="intune", external_id="a-1", asset_id=asset_a.id, payload={}),
        SourceRecord(integration_id=int_b.id, source="defender", external_id="b-1", asset_id=asset_b.id, payload={}),
    ])
    db.commit()

    s1, s2 = SessionLocal(), SessionLocal()
    try:
        # Session 1 updates asset_a and stays uncommitted (holding int_a's lock + asset_a row lock, NO tag_counters lock!).
        run_sync(
            s1,
            s1.get(Integration, int_a.id),
            _FakeConnector("intune", [DiscoveredDevice(source="intune", external_id="a-1", serial_number="SN-STEADY-A", os_name="Windows 11")]),
            "test",
        )
        # Session 2 runs a full steady-state run_sync() for int_b on asset_b while s1 is still uncommitted!
        # Must NOT block on RECONCILE_LOCK_ID or tag_counters('HW').
        s2.execute(text("SET LOCAL lock_timeout = '2s'"))
        res_b = run_sync(
            s2,
            s2.get(Integration, int_b.id),
            _FakeConnector("defender", [DiscoveredDevice(source="defender", external_id="b-1", serial_number="SN-STEADY-B", os_name="Windows 11")]),
            "test",
        )
        assert res_b.updated == 1 and res_b.created == 0
        # Meanwhile int_a's per-integration lock IS held by s1 and refuses a concurrent run of int_a.
        got_a = s2.execute(
            text("SELECT pg_try_advisory_xact_lock(:c, :k)"),
            {"c": INTEGRATION_SYNC_LOCK_CLASS, "k": int_a.id},
        ).scalar()
        assert got_a is False
        s1.commit()
        s2.commit()
    finally:
        s1.close()
        s2.close()


def test_disjoint_key_concurrent_updates_preserve_field_priority_without_deadlock(db, make_asset):
    """C2: two concurrent syncs updating the SAME existing assets in opposite order via disjoint keys
    (Intune via entra_device_id vs Tenable via hostname) must NOT deadlock and must NOT lose
    higher-priority Intune field_sources or unioned MAC addresses."""
    engine = db.get_bind()
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    a1 = make_asset(name="Shared 1", entra_device_id="entra-disj-1", hostname="disj-1", serial_number="SN-DISJ-1")
    a2 = make_asset(name="Shared 2", entra_device_id="entra-disj-2", hostname="disj-2", serial_number="SN-DISJ-2")
    int_intune = _integration(db, "intune", "Intune Disjoint")
    int_tenable = _integration(db, "tenable", "Tenable Disjoint")
    db.commit()

    barrier = threading.Barrier(2, timeout=15)
    devs_intune = [
        DiscoveredDevice(source="intune", external_id="in-1", entra_device_id="entra-disj-1",
                         os_name="Windows 11 Pro", mac_addresses=["aa:aa:aa:aa:aa:01"]),
        DiscoveredDevice(source="intune", external_id="in-2", entra_device_id="entra-disj-2",
                         os_name="Windows 11 Pro", mac_addresses=["aa:aa:aa:aa:aa:02"]),
    ]
    # Opposite order + disjoint keys (hostname only, lower priority than Intune)
    devs_tenable = [
        DiscoveredDevice(source="tenable", external_id="tn-2", hostname="disj-2",
                         os_name="Windows Guess", mac_addresses=["bb:bb:bb:bb:bb:02"]),
        DiscoveredDevice(source="tenable", external_id="tn-1", hostname="disj-1",
                         os_name="Windows Guess", mac_addresses=["bb:bb:bb:bb:bb:01"]),
    ]

    def _run(integration_id: int, kind: str, devices: list[DiscoveredDevice]):
        sess = SessionLocal()
        try:
            integ = sess.get(Integration, integration_id)
            assert integ is not None
            res = run_sync(sess, integ, _FakeConnector(kind, devices, on_fetch=barrier.wait), "disjoint-test")
            sess.commit()
            return res
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run, int_intune.id, "intune", devs_intune)
        f2 = pool.submit(_run, int_tenable.id, "tenable", devs_tenable)
        f1.result(timeout=30)
        f2.result(timeout=30)

    db.expire_all()
    for aid, m1, m2 in ((a1.id, "aa:aa:aa:aa:aa:01", "bb:bb:bb:bb:bb:01"),
                        (a2.id, "aa:aa:aa:aa:aa:02", "bb:bb:bb:bb:bb:02")):
        row = db.get(Asset, aid)
        assert row is not None
        # Intune (priority 40) MUST win over Tenable (priority 10) regardless of commit order!
        assert row.os_name == "Windows 11 Pro"
        assert (row.attributes or {}).get("field_sources", {}).get("os_name") == "intune"
        # Both connectors' MAC addresses MUST be preserved (no lost update)!
        assert {m1, m2} <= set(row.mac_addresses or [])


def test_concurrent_syncs_for_same_brand_new_device_converge_to_one_asset_without_deadlock(db):
    """C6: two simultaneous syncs (Intune + Defender) discovering the exact same brand-new machine
    across overlapping devices in opposite orders converge to 1 Asset per device with zero duplicates
    and zero tag_counters deadlocks."""
    engine = db.get_bind()
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    int_intune = _integration(db, "intune", "Intune Race")
    int_defender = _integration(db, "defender", "Defender Race")
    db.commit()

    barrier = threading.Barrier(2, timeout=15)

    devs_intune = [
        DiscoveredDevice(source="intune", external_id="in-1", serial_number="SN-RACE-001", hostname="race-laptop-1", is_virtual=False),
        DiscoveredDevice(source="intune", external_id="in-2", serial_number="SN-RACE-002", hostname="race-vm-2", is_virtual=True),
    ]
    devs_defender = [
        DiscoveredDevice(source="defender", external_id="df-2", serial_number="SN-RACE-002", hostname="race-vm-2", is_virtual=True),
        DiscoveredDevice(source="defender", external_id="df-1", serial_number="SN-RACE-001", hostname="race-laptop-1", is_virtual=False),
    ]

    def _run(integration_id: int, kind: str, devices: list[DiscoveredDevice]):
        sess = SessionLocal()
        try:
            integ = sess.get(Integration, integration_id)
            assert integ is not None
            conn = _FakeConnector(kind, devices, on_fetch=barrier.wait)
            res = run_sync(sess, integ, conn, "race-test")
            sess.commit()
            return res
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run, int_intune.id, "intune", devs_intune)
        f2 = pool.submit(_run, int_defender.id, "defender", devs_defender)
        r1 = f1.result(timeout=30)
        r2 = f2.result(timeout=30)

    db.expire_all()
    assets = db.query(Asset).filter(Asset.serial_number.in_(["SN-RACE-001", "SN-RACE-002"])).all()
    assert len(assets) == 2, f"Expected 2 unique assets, got {len(assets)} (r1={r1}, r2={r2})"
    assert {a.serial_number for a in assets} == {"SN-RACE-001", "SN-RACE-002"}
    for asset in assets:
        sources = {sr.source for sr in db.query(SourceRecord).filter_by(asset_id=asset.id).all()}
        assert sources == {"intune", "defender"}
    assert r1.created + r2.created == 2
    assert MATCH_KEY_LOCK_CLASS > 0


def test_tag_allocator_prelock_categories_locks_prefixes_in_sorted_order(db):
    alloc = _TagAllocator(db)
    prefixes = alloc.prelock_categories(["virtual", "hardware", "software", "hardware"])
    assert prefixes == sorted(prefixes)
    assert len(prefixes) == 3
    db.rollback()
