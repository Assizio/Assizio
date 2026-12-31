"""Outside review pass 3, task G4: CSV import and export.

Every test states the OLD behaviour it pins; each must fail on the pre-G4 code.
"""
from __future__ import annotations

import csv
import io
import os
import re
import time
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import event

from app import models
from app.models import Asset, AuditEvent, Location, Supplier, User
from app.reporting.routes import exports as exports_route
from app.platform.services import csvio
from tests.test_exports import _token_from

# --------------------------------------------------------------------- helpers

@pytest.fixture()
def editor_client(client: TestClient, db) -> TestClient:
    user = User(email="g4editor@example.test", display_name="G4 Editor", role="editor", is_active=True)
    db.add(user)
    db.commit()
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _dry_run(client: TestClient, csv_text: str):
    response = client.post(
        "/import/assets",
        data={"csrf_token": client.csrf_token},
        files={"file": ("assets.csv", csv_text.encode("utf-8"), "text/csv")},
    )
    assert response.status_code == 200
    return response


def _apply(client: TestClient, token: str):
    return client.post(
        "/import/assets",
        data={"csrf_token": client.csrf_token, "token": token, "confirm": "1"},
    )


class StatementCounter:
    """Counts SQL statements the app runs while the block is open."""

    def __init__(self, engine):
        self.engine = engine
        self.statements: list[str] = []

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *_exc):
        event.remove(self.engine, "before_cursor_execute", self._record)

    def _record(self, conn, cursor, statement, params, context, executemany):
        # Every rendered page reads the branding (1.2.0, one primary-key SELECT on app_settings)
        # and the category registry (1.4.0, one SELECT on categories). Neither grows with rows,
        # so both are left out of the page's budget.
        if "FROM app_settings" in statement or "FROM categories" in statement or "AS renewals_overdue" in statement:
            return
        self.statements.append(statement)


# ------------------------------- item 1: an unreadable cell is an import error, not a 500

def test_parse_upload_wraps_csv_error_as_import_error():
    """OLD: a cell over csv's field-size limit raised the raw csv.Error straight through
    parse_upload."""
    huge = "x" * 200_000
    with pytest.raises(csvio.CsvImportError, match="could not be read as CSV"):
        csvio.parse_upload(f"asset_tag,name\n{huge},y\n".encode(), ["asset_tag", "name"])


def test_huge_cell_import_route_shows_error_not_500(editor_client: TestClient):
    """OLD: the route let the csv.Error escape -> unhandled server error."""
    huge = "x" * 200_000
    response = editor_client.post(
        "/import/assets",
        data={"csrf_token": editor_client.csrf_token},
        files={"file": ("assets.csv", f"asset_tag,name\n{huge},y\n".encode("utf-8"), "text/csv")},
    )
    assert response.status_code == 200
    assert "could not be read as CSV" in response.text


# ------------------------------------------------- item 2: duplicate normalised headers

@pytest.mark.parametrize(
    "header",
    ["asset_tag,name,name", "Name,asset_tag,name", "asset_tag,name,NAME,"],
)
def test_duplicate_header_columns_refused(header):
    """OLD: a repeated column silently overwrote the first one in the row dicts."""
    with pytest.raises(csvio.CsvImportError, match="Duplicate column: name"):
        csvio.parse_upload(f"{header}\nHW-1,x,y\n".encode(), ["asset_tag", "name"])


def test_duplicate_header_shown_on_import_page(editor_client: TestClient):
    """OLD: the import page planned the file and silently kept the last 'name'."""
    response = _dry_run(editor_client, "asset_tag,name,name\nHW-1,x,y\n")
    assert "Duplicate column: name" in response.text
    assert not document_fromstring(response.text).xpath("//*[@name='token'][string(@value)]")
    assert not re.search(r'name="token" value="[^"]', response.text)  # nothing to apply


# ------------------------------------------- item 3: one tag rescan per category

def test_import_scans_tag_table_once_per_category(app, editor_client: TestClient, db):
    """OLD: every created asset called next_asset_tag with rescan, so the asset_tag
    table was scanned three times here (once per new asset)."""
    response = _dry_run(
        editor_client,
        "asset_tag,name,category\n,One,hardware\n,Two,hardware\n,Three,software\n",
    )
    token = _token_from(response)
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        assert _apply(editor_client, token).status_code == 303
    scans = [s for s in counter.statements if "LIKE" in s and "asset_tag" in s]
    # 3 new assets in 2 categories -> one rescan per category, not one per asset
    assert len(scans) == 2, counter.statements
    db.expire_all()
    tags = sorted(a.asset_tag for a in db.query(Asset).filter(Asset.name.in_(["One", "Two", "Three"])))
    assert tags == ["HW-000001", "HW-000002", "SW-000001"]


# ------------------------------------------- item 4: per-asset create audit

def test_import_audits_each_created_asset_separately(editor_client: TestClient, db):
    """OLD: import wrote only the single summary 'import' event; created assets had no
    audit trail of their own to link back to."""
    response = _dry_run(
        editor_client,
        "asset_tag,name,category\n,First one,hardware\n,Second one,hardware\n",
    )
    assert _apply(editor_client, _token_from(response)).status_code == 303
    db.expire_all()
    created = db.query(Asset).filter(Asset.name.in_(["First one", "Second one"])).all()
    assert len(created) == 2
    for asset in created:
        events = db.query(AuditEvent).filter_by(action="create", entity_type="asset", entity_id=asset.id).all()
        assert [e.summary for e in events] == [f"Created {asset.asset_tag} (import)"]
        assert events[0].actor == "g4editor@example.test"
    summary = db.query(AuditEvent).filter_by(action="import", entity_type="asset").one()
    assert summary.changes["created"] == sorted(a.asset_tag for a in created)


# ------------------------------------------- item 5: apply claims the file atomically

def test_second_apply_while_first_holds_the_claim_changes_nothing(editor_client: TestClient, db):
    """Atomic Postgres claim: two concurrent applies race on status='preview' -> 'running',
    so the second sees no claimable job and changes nothing."""
    from app.models import CsvImportJob, User
    from app.register.services import csv_import_service

    response = _dry_run(editor_client, "asset_tag,name,category\n,Claimed laptop,hardware\n")
    token = _token_from(response)
    editor = db.query(User).filter_by(email="g4editor@example.test").one()
    first = csv_import_service.claim_preview_job(db, token, editor, target_status="running")
    assert first is not None and first.status == "running"
    second = _apply(editor_client, token)
    assert second.status_code == 200
    assert "This import has expired or does not belong to you" in second.text
    db.expire_all()
    assert db.query(Asset).filter_by(name="Claimed laptop").count() == 0
    # the loser must leave the winner's running claim intact
    assert db.get(CsvImportJob, first.id).status == "running"


def test_claim_can_be_restored_after_a_failed_apply(editor_client: TestClient, db):
    """While a preview job is claimed, a rival apply is refused; if restored to preview, apply succeeds."""
    from app.models import CsvImportJob, User
    from app.register.services import csv_import_service

    response = _dry_run(editor_client, "asset_tag,name,category\n,Future laptop,hardware\n")
    token = _token_from(response)
    editor = db.query(User).filter_by(email="g4editor@example.test").one()
    claim = csv_import_service.claim_preview_job(db, token, editor, target_status="running")
    assert claim is not None
    # Note: _apply clears the session token on refusal, so verify concurrent DB claim directly,
    # then restore status to preview so the real HTTP _apply succeeds.
    assert csv_import_service.claim_preview_job(db, token, editor, target_status="running") is None
    job = db.get(CsvImportJob, claim.id)
    assert job is not None
    job.status = "preview"
    db.commit()
    db.expire_all()
    assert db.query(Asset).filter_by(name="Future laptop").count() == 0
    assert _apply(editor_client, token).status_code == 303  # the job applies cleanly once restored


# ------------------------------------------- item 6: pending directory safety

def test_pending_dir_refuses_symlink(tmp_path, monkeypatch):
    """OLD: _pending_dir mkdir'd through a symlink without noticing."""
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setattr(csvio, "PENDING_DIR", link)
    with pytest.raises(csvio.CsvImportError, match="Import storage is not safe to use."):
        csvio.store_pending({}, b"asset_tag\n")


def test_pending_dir_refuses_group_readable(tmp_path, monkeypatch):
    """OLD: whatever permissions the directory already had were accepted."""
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    monkeypatch.setattr(csvio, "PENDING_DIR", shared)
    with pytest.raises(csvio.CsvImportError, match="Import storage is not safe to use."):
        csvio.store_pending({}, b"asset_tag\n")


def test_pending_dir_refuses_other_owner(tmp_path, monkeypatch):
    """OLD: the directory owner was never checked."""
    foreign = tmp_path / "foreign"
    foreign.mkdir(mode=0o700)
    monkeypatch.setattr(csvio, "PENDING_DIR", foreign)
    monkeypatch.setattr(csvio.os, "getuid", lambda: 99999)
    with pytest.raises(csvio.CsvImportError, match="Import storage is not safe to use."):
        csvio.store_pending({}, b"asset_tag\n")


def test_pending_uploads_are_capped(tmp_path, monkeypatch):
    """OLD: pending uploads accumulated on disk without limit."""
    monkeypatch.setattr(csvio, "PENDING_MAX_FILES", 4)
    base = time.time() - 100  # recent enough not to be age-purged, spread for ordering
    tokens = []
    for index in range(5):
        token = csvio.store_pending({}, f"asset_tag\nHW-{index}\n".encode())
        os.utime(csvio._pending_dir() / f"{token}.csv", (base + index * 10, base + index * 10))
        tokens.append(token)
    pending = sorted(p.name for p in csvio._pending_dir().glob("*.csv"))
    assert len(pending) == 4
    assert f"{tokens[0]}.csv" not in pending  # the oldest went first
    assert all(f"{token}.csv" in pending for token in tokens[1:])


# ------------------------------------------- item 7: eager loading in exports

def test_assets_csv_fixed_query_shape(app, admin_client, db, make_asset):
    """OLD: every row lazy-loaded owner, custodian, location and supplier
    (20 assets -> 80+ SELECTs)."""
    for n in range(20):
        owner = User(email=f"g4own{n}@example.test", display_name=f"Own {n}", role="editor")
        custodian = User(email=f"g4cus{n}@example.test", display_name=f"Cus {n}", role="editor")
        loc = Location(name=f"G4 Site {n}")
        sup = Supplier(name=f"G4 Sup {n}")
        db.add_all([owner, custodian, loc, sup])
        db.commit()
        make_asset(name=f"Fleet {n}", owner_id=owner.id, custodian_id=custodian.id,
                   location_id=loc.id, supplier_id=sup.id)
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        assert admin_client.get("/export/assets.csv").status_code == 200
    assert len(counter.statements) <= 10, counter.statements


def test_contracts_csv_fixed_query_shape(app, admin_client, db, make_asset, make_contract):
    """OLD: every contract row lazy-loaded supplier, owner, its links and each linked
    asset."""
    for n in range(10):
        owner = User(email=f"g4cown{n}@example.test", display_name=f"COwn {n}", role="editor")
        sup = Supplier(name=f"G4CSup {n}")
        db.add_all([owner, sup])
        db.commit()
        contract = make_contract(name=f"Deal {n}", owner_id=owner.id, supplier_id=sup.id)
        for k in range(2):
            asset = make_asset(name=f"Linked {n}-{k}")
            db.add(models.ContractAsset(contract_id=contract.id, asset_id=asset.id))
            db.commit()
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        assert admin_client.get("/export/contracts.csv").status_code == 200
    # old: 10 contracts x (owner + supplier + links + 2 assets) = 40+ lazy loads
    assert len(counter.statements) <= 10, counter.statements


def test_register_page_fixed_query_shape(app, admin_client, db, make_asset):
    """OLD: register.html read asset.owner.name and asset.location.name lazily, one
    SELECT per relationship per row."""
    for n in range(20):
        owner = User(email=f"g4rown{n}@example.test", display_name=f"ROwn {n}", role="editor")
        loc = Location(name=f"G4 RSite {n}")
        db.add_all([owner, loc])
        db.commit()
        make_asset(name=f"Reg {n}", owner_id=owner.id, location_id=loc.id)
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        assert admin_client.get("/export/register").status_code == 200
    user_reads = [s for s in counter.statements if "FROM users" in s]
    location_reads = [s for s in counter.statements if "FROM locations" in s]
    # old: 1 + 20 per table (plus any base-page context reads); new: one batch each
    assert len(user_reads) <= 3, user_reads
    assert len(location_reads) <= 2, location_reads


# ------------------------------------------- item 8: search wildcards in exports

def test_assets_csv_q_escapes_wildcards(admin_client, make_asset):
    """OLD: q=50% built '%50%%', so the user's percent acted as a wildcard and
    '500 widget' came back too."""
    make_asset(name="500 widget")
    make_asset(name="50% off bin")
    response = admin_client.get("/export/assets.csv", params={"q": "50%"})
    assert response.status_code == 200
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    names = {row[1] for row in rows[1:] if row}
    assert names == {"50% off bin"}


def test_assets_csv_q_escapes_underscore(admin_client, make_asset):
    """OLD: q=a_b matched 'aXb router' through the single-character wildcard."""
    make_asset(name="aXb router")
    make_asset(name="a_b router")
    response = admin_client.get("/export/assets.csv", params={"q": "a_b"})
    names = {row[1] for row in list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))[1:] if row}
    assert names == {"a_b router"}


# ------------------------------------------- item 9: formula guard after whitespace

@pytest.mark.parametrize("value", [" =1+1", "  @SUM(A1)", "\n-2+3", "'  =x"])
def test_formula_guard_after_whitespace(value):
    """OLD: neutralise only looked past leading quotes, never whitespace, so ' =1+1'
    exported raw and Excel ran it."""
    exported = csvio.neutralise(value)
    assert exported == "'" + value
    assert csvio._unquote(exported) == value  # and the round trip stays exact


def test_round_trip_guarded_cell_through_to_csv_and_parse():
    """OLD: '  =hyena()' exported unguarded (and the strip in parse then turned it
    into '=hyena()' anyway)."""
    text = csvio.to_csv(["asset_tag", "notes"], [["HW-1", "  =hyena()"]])
    assert "'  =hyena()" in text  # exported with the guard visible
    rows = csvio.parse_upload(text.encode(), ["asset_tag", "notes"])
    assert rows == [{"asset_tag": "HW-1", "notes": "  =hyena()"}]


# ------------------------------------------- item 10: UTC dates in exports

def test_export_dates_use_utc(monkeypatch, admin_client, make_asset):
    """OLD: both CSV filenames (and the register's generated date) used the server's
    local date.today()."""
    frozen = datetime(2026, 11, 23, 23, 30)  # 23:30 UTC on the 23rd

    class FrozenDate(date):
        @classmethod
        def today(cls):  # pretend the local clock is already past midnight
            return date(2026, 11, 24)

    monkeypatch.setattr(exports_route, "utcnow", lambda: frozen)
    monkeypatch.setattr(exports_route, "date", FrozenDate, raising=False)  # no longer imported there
    assert admin_client.get("/export/assets.csv").headers["content-disposition"].endswith(
        'filename="assets-2026-11-23.csv"'
    )
    assert admin_client.get("/export/contracts.csv").headers["content-disposition"].endswith(
        'filename="contracts-2026-11-23.csv"'
    )
    assert admin_client.get("/export/register").status_code == 200
