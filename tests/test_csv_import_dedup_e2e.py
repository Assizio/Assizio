"""End-to-end tests for Wave 12 Slice 12.2: unified duplicate-free CSV import,
column mapping, opt-in lookup auto-creation, ambiguous duplicate queueing,
multi-container PostgreSQL background worker execution, and Wave 11 schema drops.
"""
from __future__ import annotations

import re
from datetime import timedelta

from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import inspect

from app.connectors.base import Connector, DiscoveredDevice
from app.connectors.reconcile import run_sync
from app.models import (
    Asset,
    AuditEvent,
    CsvImportJob,
    CsvImportMapping,
    CustomRole,
    Integration,
    Job,
    Location,
    ReconciliationQueueItem,
    SourceRecord,
    Supplier,
    User,
    utcnow,
)
from app.platform.services import job_handlers
from app.register.services import csv_import_service
from tests.html_query import one


def _signed_in(client: TestClient, db, email: str, display_name: str, role: str) -> TestClient:
    user = User(email=email, display_name=display_name, role=role, is_active=True)
    db.add(user)
    db.commit()
    resp = client.post(f"/test/sign-in/{user.id}")
    assert resp.status_code == 200
    client.csrf_token = resp.json()["csrf"]
    return client


def _custom_client(app, db, areas: dict, email: str) -> TestClient:
    role = CustomRole(name=f"Role {email}", name_key=f"role {email}", permissions={"areas": areas, "actions": []})
    db.add(role)
    db.flush()
    user = User(email=email, display_name="Custom User", role="custom", custom_role_id=role.id, is_active=True)
    db.add(user)
    db.commit()
    c = TestClient(app, follow_redirects=False)
    resp = c.post(f"/test/sign-in/{user.id}")
    assert resp.status_code == 200
    c.csrf_token = resp.json()["csrf"]
    return c


def _apply_token(response) -> str:
    doc = document_fromstring(response.text)
    field = one(doc.xpath("//form[@action='/import/assets']//input[@name='token']"), "apply token")
    token = field.get("value")
    assert token and re.fullmatch(r"[A-Za-z0-9_-]{32,64}", token)
    return token


def _job_token(response) -> str:
    doc = document_fromstring(response.text)
    fields = doc.xpath("//form[@action='/import/assets/map']//input[@name='job_token']")
    assert fields, "Expected at least one mapping job token"
    tokens = {f.get("value") for f in fields}
    assert len(tokens) == 1
    token = next(iter(tokens))
    assert token and re.fullmatch(r"[A-Za-z0-9_-]{32,64}", token)
    return token


def test_canonical_e2e_laptop_csv_twice_then_intune_sync_converges_to_one_asset(client, db):
    """Canonical Wave 12 test: import laptop CSV twice (serial only, no tag), then sync Intune -> 1 Asset."""
    editor = _signed_in(client, db, "e2e-editor@example.test", "E2E Editor", "editor")
    csv_body = (
        "name,category,serial_number,hostname\n"
        "Alice ThinkPad,hardware,SN-THINKPAD-9901,alice-tp01.corp.local\n"
    ).encode("utf-8")

    # 1. First CSV import (creates 1 asset with source='import')
    r1 = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("laptops.csv", csv_body, "text/csv")},
    )
    assert r1.status_code == 200
    assert "1 to create" in r1.text and "0 to update" in r1.text
    a1 = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token, "token": _apply_token(r1), "confirm": "1"},
        follow_redirects=False,
    )
    assert a1.status_code == 303 and a1.headers["location"] == "/assets"

    db.expire_all()
    assert db.query(Asset).count() == 1
    asset = db.query(Asset).one()
    assert asset.source == "import"
    assert asset.serial_number == "SN-THINKPAD-9901"

    # 2. Second upload of the EXACT SAME tagless CSV -> matches by serial, updates 0/unchanged 1, still 1 Asset
    r2 = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("laptops.csv", csv_body, "text/csv")},
    )
    assert r2.status_code == 200
    assert "0 to create" in r2.text and "1 to update" in r2.text
    a2 = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token, "token": _apply_token(r2), "confirm": "1"},
        follow_redirects=False,
    )
    assert a2.status_code == 303
    db.expire_all()
    assert db.query(Asset).count() == 1

    # 3. Sync Intune for the same laptop -> matches by serial_number, attaches SourceRecord, still 1 Asset
    integ = Integration(kind="intune", name="Intune E2E", enabled=True, company_id=asset.company_id)
    db.add(integ)
    db.commit()

    class _StubIntune(Connector):
        kind = "intune"

        def test(self):
            return True, "ok"

        def fetch_devices(self):
            return [
                DiscoveredDevice(
                    source="intune",
                    external_id="intune-dev-9901",
                    serial_number="sn-thinkpad-9901",
                    hostname="ALICE-TP01",
                    entra_device_id="entra-9901",
                )
            ]

    res = run_sync(db, integ, _StubIntune({}, {}), actor="sync-test")
    assert res.created == 0 and res.updated == 1

    db.expire_all()
    assets = db.query(Asset).all()
    assert len(assets) == 1
    assert assets[0].id == asset.id
    assert assets[0].source == "import"
    sr = db.query(SourceRecord).filter_by(asset_id=asset.id, source="intune").one()
    assert sr.external_id == "intune-dev-9901"


def test_interactive_column_mapping_and_remembered_signature(client, db):
    """Unknown spreadsheet headers pause in Step 2, remember the mapping, and auto-map future uploads."""
    editor = _signed_in(client, db, "map-editor@example.test", "Map Editor", "editor")
    csv_body = (
        "Device Label,Serial Code,Asset Class\n"
        "Field Laptop 1,SN-MAP-101,hardware\n"
    ).encode("utf-8")

    # First upload pauses at Step 2 (mapping)
    r1 = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("vendor_sheet.csv", csv_body, "text/csv")},
    )
    assert r1.status_code == 200
    assert "Step 2: Map spreadsheet columns" in r1.text
    assert "Device Label" in r1.text
    jt = _job_token(r1)

    # Submit column mapping with remember_mapping=1 -> preview ready
    r_map = editor.post(
        "/import/assets/map",
        data={
            "csrf_token": editor.csrf_token,
            "job_token": jt,
            "map_0": "name",
            "map_1": "serial_number",
            "map_2": "category",
            "remember_mapping": "1",
        },
    )
    assert r_map.status_code == 200
    assert "1 to create" in r_map.text and "0 rows with errors" in r_map.text
    assert db.query(CsvImportMapping).count() == 1

    # Apply first mapped upload
    apply1 = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token, "token": _apply_token(r_map), "confirm": "1"},
        follow_redirects=False,
    )
    assert apply1.status_code == 303
    db.expire_all()
    assert db.query(Asset).filter_by(serial_number="SN-MAP-101").count() == 1

    # Second upload with the exact same headers skips Step 2 and auto-maps straight to preview!
    csv_body_2 = (
        "Device Label,Serial Code,Asset Class\n"
        "Field Laptop 1 Updated,SN-MAP-101,hardware\n"
    ).encode("utf-8")
    r2 = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("vendor_sheet_2.csv", csv_body_2, "text/csv")},
    )
    assert r2.status_code == 200
    assert "Step 2: Map spreadsheet columns" not in r2.text
    assert "0 to create" in r2.text and "1 to update" in r2.text


def test_opt_in_auto_create_suppliers_and_locations_respects_permissions(app, db):
    """Missing suppliers/locations fail unless opt-in is checked AND caller has edit permission."""
    csv_body = (
        "name,category,serial_number,supplier,location\n"
        "Warehouse Scanner,hardware,SN-SCAN-1,Acme Auto Vendor,Leeds Depot\n"
    ).encode("utf-8")

    # 1. Role with assets:edit ONLY (no suppliers:edit) cannot auto-create suppliers.
    assets_only = _custom_client(app, db, {"assets": "edit"}, email="assets-only-imp@example.test")
    denied = assets_only.post(
        "/import/assets",
        data={"csrf_token": assets_only.csrf_token, "auto_create_lookups": "1"},
        files={"file": ("scan.csv", csv_body, "text/csv")},
    )
    assert denied.status_code == 200
    assert "Suppliers edit access is required to auto-create" in denied.text
    assert db.query(Supplier).filter_by(name="Acme Auto Vendor").count() == 0

    # 2. Role with assets:edit + suppliers:edit: without checkbox -> error + re-preview button.
    full = _custom_client(app, db, {"assets": "edit", "suppliers": "edit"}, email="full-imp@example.test")
    no_opt = full.post(
        "/import/assets",
        data={"csrf_token": full.csrf_token},
        files={"file": ("scan.csv", csv_body, "text/csv")},
    )
    assert no_opt.status_code == 200
    assert "not a known supplier" in no_opt.text
    assert "Re-preview with auto-create missing suppliers" in no_opt.text
    jt = _job_token(no_opt)

    # 3. Click re-preview with auto_create_lookups=1 -> clean preview listing lookups to create!
    reprev = full.post(
        "/import/assets/map",
        data={
            "csrf_token": full.csrf_token,
            "job_token": jt,
            "keep_mapping": "1",
            "auto_create_lookups": "1",
        },
    )
    assert reprev.status_code == 200
    assert "Will create on apply:" in reprev.text
    assert "Acme Auto Vendor" in reprev.text and "Leeds Depot" in reprev.text
    assert "0 rows with errors" in reprev.text

    # Apply creates supplier + location (audited) and links the new asset.
    applied = full.post(
        "/import/assets",
        data={"csrf_token": full.csrf_token, "token": _apply_token(reprev), "confirm": "1"},
        follow_redirects=False,
    )
    assert applied.status_code == 303
    db.expire_all()
    sup = db.query(Supplier).filter_by(name="Acme Auto Vendor").one()
    loc = db.query(Location).filter_by(name="Leeds Depot").one()
    asset = db.query(Asset).filter_by(serial_number="SN-SCAN-1").one()
    assert asset.supplier_id == sup.id and asset.location_id == loc.id
    assert db.query(AuditEvent).filter_by(action="create", entity_type="supplier", entity_id=sup.id).count() == 1
    assert db.query(AuditEvent).filter_by(action="create", entity_type="location", entity_id=loc.id).count() == 1


def test_ambiguous_serial_and_hostname_serial_conflict_queue_reconciliation_items(client, db, make_asset):
    """Ambiguous matches and hostname-vs-serial conflicts never duplicate assets; they queue for review."""
    editor = _signed_in(client, db, "ambig-editor@example.test", "Ambig Editor", "editor")
    a1 = make_asset(name="Dup Serial 1", category="hardware", serial_number="SN-DUP-77")
    a2 = make_asset(name="Dup Serial 2", category="hardware", serial_number="SN-DUP-77")
    a3 = make_asset(name="Conflict Host", category="hardware", serial_number="SN-ORIG-1", hostname="lon-wk-05")
    before = db.query(Asset).count()

    csv_body = (
        "name,category,serial_number,hostname\n"
        "Incoming Dup Serial,hardware,SN-DUP-77,other-host\n"
        "Incoming Conflict,hardware,SN-DIFFERENT-9,lon-wk-05.corp.local\n"
    ).encode("utf-8")

    r = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("ambig.csv", csv_body, "text/csv")},
    )
    assert r.status_code == 200
    assert "2 possible duplicate(s) to queue for review" in r.text
    assert "0 rows with errors" in r.text

    applied = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token, "token": _apply_token(r), "confirm": "1"},
        follow_redirects=False,
    )
    assert applied.status_code == 303
    assert applied.headers["location"].startswith("/import/assets/jobs/")

    db.expire_all()
    assert db.query(Asset).count() == before  # zero duplicates created
    items = db.query(ReconciliationQueueItem).order_by(ReconciliationQueueItem.id.asc()).all()
    assert len(items) == 2
    assert items[0].reason == "ambiguous_serial"
    assert sorted(items[0].candidate_asset_ids) == sorted([a1.id, a2.id])
    assert items[1].reason == "conflict"
    assert items[1].candidate_asset_ids == [a3.id]

    status_page = editor.get(applied.headers["location"])
    assert status_page.status_code == 200
    assert "Possible duplicates queued for review (2)" in status_page.text


def test_background_worker_runs_from_postgres_payload_without_tmp_and_clears_gzip(app, client, db, tmp_path, monkeypatch):
    """Multi-container C5 test: worker executes csv_import from Postgres payload_gzip with isolated TMPDIR."""
    editor = _signed_in(client, db, "bg-editor@example.test", "BG Editor", "editor")
    other = _custom_client(app, db, {"assets": "edit"}, email="other-editor@example.test")

    csv_body = (
        "name,category,serial_number\n"
        "Worker Laptop 1,hardware,SN-BG-001\n"
        "Worker Laptop 2,hardware,SN-BG-002\n"
    ).encode("utf-8")

    r = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("big.csv", csv_body, "text/csv")},
    )
    assert r.status_code == 200
    token = _apply_token(r)

    # Queue into background worker via background=1 (same code path as >500 rows)
    queued_resp = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token, "token": token, "confirm": "1", "background": "1"},
        follow_redirects=False,
    )
    assert queued_resp.status_code == 303
    job_url = queued_resp.headers["location"]
    assert job_url == f"/import/assets/jobs/{token}"

    db.expire_all()
    import_job = db.query(CsvImportJob).filter_by(token=token).one()
    assert import_job.status == "queued"
    assert import_job.payload_gzip is not None and len(import_job.payload_gzip) > 0
    worker_job = db.query(Job).filter_by(kind="csv_import").order_by(Job.id.desc()).first()
    assert worker_job is not None
    assert worker_job.payload["import_job_id"] == import_job.id

    # Another user cannot view this import job or its JSON status (404)
    assert other.get(job_url).status_code == 404
    assert other.get(f"{job_url}/status").status_code == 404

    # Simulate a completely separate worker container with a fresh empty TMPDIR (zero /tmp sharing)
    isolated_tmp = tmp_path / "worker_container_tmp"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))

    handler = job_handlers.get_handler("csv_import")
    assert handler is not None
    outcome = handler(app, worker_job)
    assert outcome.ok is True

    db.expire_all()
    done_job = db.query(CsvImportJob).filter_by(token=token).one()
    assert done_job.status == "completed"
    assert done_job.created_count == 2
    assert done_job.processed_rows == 2
    assert done_job.payload_gzip is None  # compressed payload cleared immediately on completion

    status_json = editor.get(f"{job_url}/status")
    assert status_json.status_code == 200
    assert status_json.json()["status"] == "completed"
    assert status_json.json()["created_count"] == 2
    assert db.query(Asset).filter(Asset.serial_number.in_(["SN-BG-001", "SN-BG-002"])).count() == 2

    # Background worker records real importing user on AssetStageChange (never "system")
    from app.models import AssetStageChange

    stage_rows = db.query(AssetStageChange).all()
    assert stage_rows and all(row.changed_by == "bg-editor@example.test" for row in stage_rows)


def test_over_5000_rows_preview_succeeds_and_flags_background_worker(client, db):
    """Wave 12 lifts the old hard 5,000-row CSV cap; 5,001 rows preview cleanly for background execution."""
    editor = _signed_in(client, db, "large-editor@example.test", "Large Editor", "editor")
    lines = ["name,category,serial_number"] + [f"Asset {i},hardware,SN-5K-{i:05d}" for i in range(5001)]
    r = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("five_thousand_one.csv", "\n".join(lines).encode("utf-8"), "text/csv")},
    )
    assert r.status_code == 200
    assert "5001 rows read" in r.text
    assert "5001 to create" in r.text
    assert "run in the background worker" in r.text
    _apply_token(r)


def test_prune_expired_clears_stale_import_payloads(db):
    user = User(email="prune-imp@example.test", display_name="Pruner", role="editor", is_active=True)
    db.add(user)
    db.commit()
    old = CsvImportJob(
        token="expired-token-" + "x" * 24,
        company_id=user.company_id,
        user_id=user.id,
        actor_email=user.email,
        filename="stale.csv",
        status="preview",
        payload_gzip=csv_import_service.compress_payload(b"name,category\nOld,hardware\n"),
        raw_headers=["name", "category"],
        column_map={"name": "name", "category": "category"},
        total_rows=1,
        created_at=utcnow() - timedelta(hours=3),
        updated_at=utcnow() - timedelta(hours=3),
        expires_at=utcnow() - timedelta(hours=2),
    )
    db.add(old)
    db.commit()
    cleared = csv_import_service.prune_expired(db)
    db.commit()
    assert cleared >= 1
    db.expire_all()
    refreshed = db.get(CsvImportJob, old.id)
    assert refreshed is not None
    assert refreshed.status == "expired"
    assert refreshed.payload_gzip is None


def test_wave_11_retired_tables_and_column_are_dropped_in_0009(db):
    """Verify migration 0009 dropped Wave 11's retired tables and locations.is_stockroom."""
    insp = inspect(db.get_bind())
    tables = set(insp.get_table_names())
    assert "stock_levels" not in tables
    assert "label_preferences" not in tables
    assert "warranty_lookups" not in tables
    location_cols = {col["name"] for col in insp.get_columns("locations")}
    assert "is_stockroom" not in location_cols


def test_same_user_other_browser_session_cannot_apply_preview_token(app, db):
    """Same user signed into a second browser session cannot hijack a preview token from session 1."""
    user = User(email="same-sess@example.test", display_name="Same User", role="editor", is_active=True)
    db.add(user)
    db.commit()

    c1 = TestClient(app, follow_redirects=False)
    r1 = c1.post(f"/test/sign-in/{user.id}")
    assert r1.status_code == 200
    csrf1 = r1.json()["csrf"]

    c2 = TestClient(app, follow_redirects=False)
    r2 = c2.post(f"/test/sign-in/{user.id}")
    assert r2.status_code == 200
    csrf2 = r2.json()["csrf"]

    preview = c1.post(
        "/import/assets",
        data={"csrf_token": csrf1},
        files={"file": ("s.csv", b"name,category\nSession Asset,hardware\n", "text/csv")},
    )
    assert preview.status_code == 200
    token = _apply_token(preview)

    hijack = c2.post("/import/assets", data={"csrf_token": csrf2, "token": token, "confirm": "1"})
    assert hijack.status_code == 200
    assert "This import has expired or does not belong to you" in hijack.text
    db.expire_all()
    assert db.query(Asset).filter_by(name="Session Asset").count() == 0


def test_worker_rechecks_rbac_tag_limit_and_company_drift(app, db):
    """Background worker refuses queued csv_import jobs if permissions, tag limits, or company changed."""
    from app.models import AccessLimit, Company, Tag

    def _queue_job_for(user: User, serial: str) -> tuple[CsvImportJob, Job]:
        c = TestClient(app, follow_redirects=False)
        csrf = c.post(f"/test/sign-in/{user.id}").json()["csrf"]
        r = c.post(
            "/import/assets",
            data={"csrf_token": csrf},
            files={"file": ("w.csv", f"name,category,serial_number\nDev {serial},hardware,{serial}\n".encode(), "text/csv")},
        )
        token = _apply_token(r)
        q = c.post("/import/assets", data={"csrf_token": csrf, "token": token, "confirm": "1", "background": "1"})
        assert q.status_code == 303
        db.expire_all()
        imp = db.query(CsvImportJob).filter_by(token=token).one()
        wjob = db.query(Job).filter_by(kind="csv_import").order_by(Job.id.desc()).first()
        assert wjob is not None
        return imp, wjob

    handler = job_handlers.get_handler("csv_import")
    assert handler is not None

    # 1. Role demoted to viewer before worker runs
    u1 = User(email="demoted@example.test", display_name="Demoted", role="editor", is_active=True)
    db.add(u1)
    db.commit()
    imp1, wj1 = _queue_job_for(u1, "SN-RBAC-1")
    u1.role = "viewer"
    db.commit()
    out1 = handler(app, wj1)
    assert out1.ok is False and "Assets edit access" in out1.message
    db.expire_all()
    assert db.get(CsvImportJob, imp1.id).payload_gzip is None

    # 2. Tag access limit applied before worker runs
    u2 = User(email="limited@example.test", display_name="Limited", role="editor", is_active=True)
    tag = Tag(name="Site A", name_key="site a")
    db.add_all([u2, tag])
    db.commit()
    imp2, wj2 = _queue_job_for(u2, "SN-LIMIT-2")
    db.add(AccessLimit(user_id=u2.id, tag_id=tag.id))
    db.commit()
    out2 = handler(app, wj2)
    assert out2.ok is False and "Tag-limited" in out2.message
    db.expire_all()
    assert db.get(CsvImportJob, imp2.id).payload_gzip is None

    # 3. User moved to another company before worker runs
    co2 = Company(name="Other Co", name_key="other co")
    u3 = User(email="movedco@example.test", display_name="Moved Co", role="editor", is_active=True)
    db.add_all([co2, u3])
    db.commit()
    imp3, wj3 = _queue_job_for(u3, "SN-DRIFT-3")
    u3.company_id = co2.id
    db.commit()
    out3 = handler(app, wj3)
    assert out3.ok is False and "company changed" in out3.message
    db.expire_all()
    assert db.get(CsvImportJob, imp3.id).payload_gzip is None
    assert db.query(Asset).filter(Asset.serial_number.in_(["SN-RBAC-1", "SN-LIMIT-2", "SN-DRIFT-3"])).count() == 0


def test_preview_validates_lifecycle_guards_and_intra_batch_dedup_and_conflicts(client, db, make_asset):
    """Preview enforces real lifecycle transitions (id != None), case-insensitive dup tags, and intra-batch dedup/conflicts."""
    editor = _signed_in(client, db, "guards-editor@example.test", "Guards Editor", "editor")

    # 1. Forbidden lifecycle transition (disposed -> in_use) caught in preview
    disposed = make_asset(name="Old Disposed", category="hardware", lifecycle_stage="disposed")
    r_life = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("life.csv", f"asset_tag,lifecycle_stage\n{disposed.asset_tag},in_use\n".encode(), "text/csv")},
    )
    assert r_life.status_code == 200
    assert "1 rows with errors" in r_life.text

    # 2. Case-insensitive duplicate asset tags rejected in preview
    live = make_asset(name="Live Tag", category="hardware")
    r_dup_tag = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("duptag.csv", f"asset_tag,name\n{live.asset_tag.upper()},A\n{live.asset_tag.lower()},B\n".encode(), "text/csv")},
    )
    assert r_dup_tag.status_code == 200
    assert "already appears on row 2" in r_dup_tag.text

    # 4. Intra-file duplicate forbidden lifecycle transition (disposed -> in_use) caught in preview too
    dup_life_csv = (
        "name,category,serial_number,lifecycle_stage\n"
        "Temp Asset,hardware,SN-LIFE-DUP,disposed\n"
        "Temp Asset,hardware,SN-LIFE-DUP,in_use\n"
    ).encode("utf-8")
    r_dup_life = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("duplife.csv", dup_life_csv, "text/csv")},
    )
    assert r_dup_life.status_code == 200
    assert "1 rows with errors" in r_dup_life.text

    # 3. Intra-batch dedup + conflict:
    #    Row 2: (SN-INTRA-1, intra-host-1) -> Create
    #    Row 3: (blank, intra-host-1)      -> Update Row 2 (same batch!)
    #    Row 4: (SN-INTRA-2, intra-host-1) -> Conflict -> Possible duplicate queued!
    intra_csv = (
        "name,category,serial_number,hostname\n"
        "Intra Laptop,hardware,SN-INTRA-1,intra-host-1\n"
        "Intra Laptop Renamed,hardware,,intra-host-1\n"
        "Conflicting Laptop,hardware,SN-INTRA-2,intra-host-1\n"
    ).encode("utf-8")
    r_intra = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("intra.csv", intra_csv, "text/csv")},
    )
    assert r_intra.status_code == 200
    assert "1 to create" in r_intra.text and "1 to update" in r_intra.text
    assert "1 possible duplicate(s) to queue for review" in r_intra.text
    applied = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token, "token": _apply_token(r_intra), "confirm": "1"},
        follow_redirects=False,
    )
    assert applied.status_code == 303
    db.expire_all()
    assert db.query(Asset).filter_by(serial_number="SN-INTRA-1").one().name == "Intra Laptop Renamed"
    assert db.query(Asset).filter_by(serial_number="SN-INTRA-2").count() == 0
    assert db.query(ReconciliationQueueItem).filter_by(reason="conflict", match_value="intra-host-1").count() == 1


def test_remembered_mapping_case_insensitive_and_editable_and_column_cap(client, db):
    """Saved mappings restore case-insensitively, can be reopened via Edit column mapping, and >200 cols are refused."""
    editor = _signed_in(client, db, "case-editor@example.test", "Case Editor", "editor")

    # 1. > 200 columns refused cleanly
    wide = (",".join(f"c{i}" for i in range(205)) + "\n" + ",".join("x" for _ in range(205)) + "\n").encode("utf-8")
    r_wide = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("wide.csv", wide, "text/csv")},
    )
    assert r_wide.status_code == 200
    assert "more than 200 columns" in r_wide.text

    # 2. Save mapping for mixed-case headers, then re-upload ALL-CAPS headers -> auto-maps cleanly!
    r1 = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("m1.csv", b"Device Label,Serial Code,Asset Class\nCase Laptop,SN-CASE-1,hardware\n", "text/csv")},
    )
    jt = _job_token(r1)
    editor.post(
        "/import/assets/map",
        data={
            "csrf_token": editor.csrf_token,
            "job_token": jt,
            "map_0": "name",
            "map_1": "serial_number",
            "map_2": "category",
            "remember_mapping": "1",
        },
    )
    r2 = editor.post(
        "/import/assets",
        data={"csrf_token": editor.csrf_token},
        files={"file": ("m2.csv", b"DEVICE LABEL,SERIAL CODE,ASSET CLASS\nCase Laptop 2,SN-CASE-2,hardware\n", "text/csv")},
    )
    assert r2.status_code == 200
    assert "1 to create" in r2.text and "0 rows with errors" in r2.text

    # 3. Click Edit column mapping -> returns to Step 2
    edit_jt = _job_token(r2)
    r_edit = editor.post(
        "/import/assets/map",
        data={"csrf_token": editor.csrf_token, "job_token": edit_jt, "edit_mapping": "1"},
    )
    assert r_edit.status_code == 200
    assert "Step 2: Map spreadsheet columns" in r_edit.text


def test_gdpr_sar_excludes_import_secrets_and_erasure_scrubs_queue_and_job_pii(db):
    """SAR export never leaks token/payload_gzip; GDPR erasure scrubs emails in reconciliation_queue & csv_import_jobs."""
    from app.platform.services import pseudonymise
    from app.register.services import person_erasure

    admin = User(email="erase-admin@example.test", display_name="Erase Admin", role="admin", is_active=True)
    victim = User(email="erase-me@example.test", display_name="Erase Person", role="editor", is_active=True)
    db.add_all([admin, victim])
    db.commit()

    imp = CsvImportJob(
        token="secret-import-token-" + "z" * 20,
        company_id=victim.company_id,
        user_id=victim.id,
        actor_email=victim.email,
        filename="people.csv",
        status="failed",
        payload_gzip=csv_import_service.compress_payload(b"name,category\nA,hardware\n"),
        raw_headers=["name", "category"],
        column_map={"name": "name", "category": "category"},
        summary_json={"row_errors": ["Row 2: Owner email 'erase-me@example.test' is not a known user."]},
        error_message="Row 2: Owner email 'erase-me@example.test' is not a known user.",
        total_rows=1,
        created_at=utcnow(),
        updated_at=utcnow(),
        expires_at=utcnow() + timedelta(hours=1),
    )
    qitem = ReconciliationQueueItem(
        company_id=victim.company_id,
        source_kind="csv_import",
        status="open",
        reason="ambiguous_serial",
        incoming_label="Laptop for erase-me@example.test",
        incoming_payload={"name": "Laptop", "owner_email": "erase-me@example.test"},
        candidate_asset_ids=[1, 2],
        match_key="serial_number",
        match_value="sn-1",
    )
    db.add_all([imp, qitem])
    db.commit()

    # 1. SAR export omits token and payload_gzip
    ident = pseudonymise.ident_of(db, victim)
    job_kind = next(k for k in person_erasure.all_kinds() if k.key == "csv_import_jobs")
    job_sec = pseudonymise.section_of(db, ident, job_kind)
    assert len(job_sec.rows) == 1
    assert "token" not in job_sec.headers
    assert "payload_gzip" not in job_sec.headers
    assert "summary_json" not in job_sec.headers

    # 2. Erasure scrubs emails in both tables and clears payload_gzip
    person_erasure.erase(db, victim, admin)
    db.commit()
    db.expire_all()
    imp_after = db.get(CsvImportJob, imp.id)
    q_after = db.get(ReconciliationQueueItem, qitem.id)
    assert imp_after is not None and imp_after.payload_gzip is None
    assert "erase-me@example.test" not in (imp_after.actor_email or "")
    assert "erase-me@example.test" not in (imp_after.error_message or "")
    assert "erase-me@example.test" not in str(imp_after.summary_json)
    assert q_after is not None
    assert "erase-me@example.test" not in q_after.incoming_label
    assert "erase-me@example.test" not in str(q_after.incoming_payload)

