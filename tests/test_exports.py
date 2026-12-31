"""Task B4: CSV exports, the printable register and the two-step asset import."""
from __future__ import annotations

import csv
import io
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import Asset, AuditEvent, Contract, ContractAsset, Location, Supplier, User
from app.reporting.routes.exports import ASSET_COLUMNS
from app.platform.services import csvio
from tests.html_query import one, text

TODAY = date.today()


def _signed_in(client: TestClient, db, email: str, display_name: str, role: str) -> TestClient:
    """A client signed in as a freshly created user."""
    user = User(email=email, display_name=display_name, role=role, is_active=True)
    db.add(user)
    db.commit()
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.fixture()
def viewer_client(client: TestClient, db):
    return _signed_in(client, db, "viewer@example.test", "Vera Viewer", "viewer")


@pytest.fixture()
def editor_client(client: TestClient, db):
    return _signed_in(client, db, "editor@example.test", "Eddie Editor", "editor")


def _csv_rows(response) -> list[list[str]]:
    """The exported CSV body as parsed rows (BOM stripped)."""
    return list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))


def _dry_run(client: TestClient, csv_text: str):
    """POST a CSV for the dry run; returns the rendered import page."""
    response = client.post(
        "/import/assets",
        data={"csrf_token": client.csrf_token},
        files={"file": ("assets.csv", csv_text.encode("utf-8"), "text/csv")},
    )
    assert response.status_code == 200
    return response


def _token_from(response) -> str:
    doc = document_fromstring(response.text)
    field = one(doc.xpath("//input[@name='token']"), "import token")
    form = one(field.xpath("ancestor::form[@method='post'][@action='/import/assets']"), "apply import form")
    confirm = one(form.xpath(".//input[@name='confirm']"), "apply import checkbox")
    assert confirm.get("type") == "checkbox" and confirm.get("value") == "1" and "required" in confirm.attrib
    label = one(form.xpath(".//label[@for='confirm']"), "apply import label")
    assert confirm.get("id") == "confirm" and text(label) == "I have checked the summary; apply the import"
    token = field.get("value")
    assert field.get("type") == "hidden" and token and re.fullmatch(r"[A-Za-z0-9_-]{32,64}", token)
    return token


def _assert_no_token(response):
    assert 'name="token"' not in response.text
    assert not document_fromstring(response.text).xpath("//*[@name='token']")


def _apply(client: TestClient, token: str):
    """POST the stored token with the confirm checkbox to apply the import."""
    return client.post(
        "/import/assets",
        data={"csrf_token": client.csrf_token, "token": token, "confirm": "1"},
    )


# ---------------------------------------------------------------------------
# /export/assets.csv
# ---------------------------------------------------------------------------

def test_assets_csv_for_viewer(viewer_client: TestClient, make_asset):
    asset = make_asset(name="Export me")
    response = viewer_client.get("/export/assets.csv")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"].startswith('attachment; filename="assets-')
    assert response.headers["content-disposition"].endswith(".csv\"")
    rows = _csv_rows(response)
    assert rows[0] == [key for key, _ in ASSET_COLUMNS] + ["company"]  # #273: the company comes last
    assert asset.asset_tag in [row[0] for row in rows[1:]]


def test_assets_csv_neutralises_formula_cells(viewer_client: TestClient, make_asset):
    make_asset(name="=cmd|calc")
    rows = _csv_rows(viewer_client.get("/export/assets.csv"))
    assert "'=cmd|calc" in [row[1] for row in rows[1:]]


def test_assets_csv_honours_list_filters(viewer_client: TestClient, make_asset):
    laptop = make_asset(name="Filter laptop", category="hardware")
    server = make_asset(name="Filter server", category="software")
    rows = _csv_rows(viewer_client.get("/export/assets.csv", params={"category": "hardware"}))
    assert {row[0] for row in rows[1:]} == {laptop.asset_tag}
    rows = _csv_rows(viewer_client.get("/export/assets.csv", params={"q": "laptop"}))
    assert {row[0] for row in rows[1:]} == {laptop.asset_tag}
    rows = _csv_rows(viewer_client.get("/export/assets.csv", params={"stage": "in_use"}))
    assert {row[0] for row in rows[1:]} == {laptop.asset_tag, server.asset_tag}


def _custom_client(app, db, areas: dict, email="desk@example.test") -> TestClient:
    from app.models import CustomRole

    role = CustomRole(name=f"Role {email}", name_key=f"role {email}", permissions={"areas": areas, "actions": []})
    db.add(role)
    db.flush()
    user = User(email=email, display_name="Desk", role="custom", custom_role_id=role.id, is_active=True)
    db.add(user)
    db.commit()
    c = TestClient(app, follow_redirects=False)
    response = c.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


def test_assets_csv_for_a_role_without_people_has_no_people_columns_and_no_owner_filter(app, db, make_asset):
    """#342: refuse an inaccessible predicate and omit people and team columns on an unfiltered export."""
    owner = User(email="owner@example.test", display_name="Olive Owner", role="viewer", is_active=True)
    db.add(owner)
    db.commit()
    mine = make_asset(name="Owned asset", owner_id=owner.id, custodian_id=owner.id, owner_group="Restricted team")
    other = make_asset(name="Unowned asset")
    desk = _custom_client(app, db, {"assets": "view"})
    response = desk.get("/export/assets.csv", params={"owner": str(owner.id)})
    assert response.status_code == 400
    assert mine.asset_tag not in response.text and other.asset_tag not in response.text
    response = desk.get("/export/assets.csv")
    assert response.status_code == 200
    rows = _csv_rows(response)
    assert "owner_email" not in rows[0] and "custodian_email" not in rows[0]
    assert "owner_group" not in rows[0] and "Restricted team" not in response.text
    assert {row[0] for row in rows[1:]} == {mine.asset_tag, other.asset_tag}
    assert "owner@example.test" not in response.text


def test_assets_csv_for_a_role_with_people_keeps_the_people_columns(app, db, make_asset):
    owner = User(email="owner@example.test", display_name="Olive Owner", role="viewer", is_active=True)
    db.add(owner)
    db.commit()
    mine = make_asset(name="Owned asset", owner_id=owner.id)
    make_asset(name="Unowned asset")
    desk = _custom_client(app, db, {"assets": "view", "people": "view"})
    rows = _csv_rows(desk.get("/export/assets.csv", params={"owner": str(owner.id)}))
    assert "owner_email" in rows[0] and "owner_group" in rows[0]
    assert {row[0] for row in rows[1:]} == {mine.asset_tag}


# ---------------------------------------------------------------------------
# /export/contracts.csv
# ---------------------------------------------------------------------------

def test_contracts_csv(viewer_client: TestClient, db, make_contract, make_asset):
    a1 = make_asset(name="Linked one")
    a2 = make_asset(name="Linked two")
    supplier = Supplier(name="=Acme Ltd")
    db.add(supplier)
    db.commit()
    contract = make_contract(
        name="@EVIL", kind="licence", supplier=supplier, end_date=TODAY + timedelta(days=30), notice_days=14
    )
    db.add_all([ContractAsset(contract_id=contract.id, asset_id=a.id) for a in (a1, a2)])
    db.commit()
    response = viewer_client.get("/export/contracts.csv")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"].startswith('attachment; filename="contracts-')
    rows = _csv_rows(response)
    assert rows[0] == [
        "id", "name", "kind", "reference", "supplier", "owner_email", "start_date", "end_date",
        "notice_days", "notice_by", "auto_renew", "annual_cost", "currency", "quantity", "status", "asset_tags",
    ]
    row = next(r for r in rows[1:] if r[0] == str(contract.id))
    assert row[1] == "'@EVIL"
    assert row[4] == "'=Acme Ltd"
    assert row[9] == (TODAY + timedelta(days=30) - timedelta(days=14)).isoformat()
    assert row[15] == f"{a1.asset_tag}, {a2.asset_tag}"


# ---------------------------------------------------------------------------
# /export/register
# ---------------------------------------------------------------------------

def test_register_groups_by_category_and_excludes_disposed(viewer_client: TestClient, make_asset):
    live = make_asset(name="Live hardware", category="hardware")
    make_asset(name="Live software", category="software")
    disposed = make_asset(name="Dead hardware", category="hardware", lifecycle_stage="disposed")
    response = viewer_client.get("/export/register")
    assert response.status_code == 200
    body = response.text
    assert "Information asset register (ISO/IEC 27001:2022 Annex A 5.9)" in body
    assert "Hardware" in body
    assert "Software" in body
    assert live.asset_tag in body
    assert disposed.asset_tag not in body
    included = viewer_client.get("/export/register", params={"include_disposed": "1"})
    assert included.status_code == 200
    assert disposed.asset_tag in included.text


# ---------------------------------------------------------------------------
# /import/assets: access and dry run
# ---------------------------------------------------------------------------

def test_import_page_403_for_viewer(viewer_client: TestClient):
    assert viewer_client.get("/import/assets").status_code == 403


def test_import_post_requires_csrf(editor_client: TestClient):
    response = editor_client.post("/import/assets", data={"confirm": "1"})
    assert response.status_code == 403


def test_dry_run_creates_nothing_and_shows_confirm_form(editor_client: TestClient, db, make_asset):
    existing = make_asset(name="Existing laptop")
    before = db.query(Asset).count()
    csv_text = f"asset_tag,name,category\n{existing.asset_tag},Renamed laptop,hardware\n,New laptop,hardware\n"
    response = _dry_run(editor_client, csv_text)
    assert "2 rows read" in response.text
    assert "1 to create" in response.text
    assert "1 to update" in response.text
    assert "0 rows with errors" in response.text
    assert "I have checked the summary; apply the import" in response.text
    _token_from(response)
    assert db.query(Asset).count() == before
    assert db.query(Asset).filter_by(name="Renamed laptop").count() == 0
    assert db.query(Asset).filter_by(name="New laptop").count() == 0


def test_dry_run_unknown_asset_tag(editor_client: TestClient):
    response = _dry_run(editor_client, "asset_tag,name\nHW-999999,Ghost\n")
    assert "Unknown asset tag" in response.text
    _assert_no_token(response)
    apply = _apply(editor_client, "a" * 40)
    assert apply.status_code == 200
    assert "This import has expired or does not belong to you" in apply.text


def test_dry_run_unknown_owner_email(editor_client: TestClient):
    response = _dry_run(
        editor_client, "asset_tag,name,category,owner_email\n,New laptop,hardware,ghost@example.test\n"
    )
    assert "ghost@example.test" in response.text
    assert "not a known user" in response.text
    _assert_no_token(response)


def test_dry_run_bad_date(editor_client: TestClient):
    response = _dry_run(editor_client, "asset_tag,name,category,warranty_end\n,New laptop,hardware,2026-13-01\n")
    assert "Warranty end must be a date in YYYY-MM-DD format" in response.text
    _assert_no_token(response)


def test_dry_run_unknown_column(editor_client: TestClient):
    response = _dry_run(editor_client, "asset_tag,name,category,bogus\n,New laptop,hardware,x\n")
    assert "Unknown column" in response.text
    assert "bogus" in response.text


def test_dry_run_too_many_rows(editor_client: TestClient, monkeypatch):
    monkeypatch.setattr(csvio, "MAX_BACKGROUND_ROWS", 20)
    tags = "\n".join(f"HW-{i:06d}" for i in range(1, 22))
    response = _dry_run(editor_client, f"asset_tag\n{tags}\n")
    assert "more than 20 rows" in response.text
    apply = _apply(editor_client, "a" * 40)
    assert "This import has expired or does not belong to you" in apply.text


# ---------------------------------------------------------------------------
# /import/assets: apply
# ---------------------------------------------------------------------------

def test_apply_creates_updates_and_writes_audits(editor_client: TestClient, db, make_asset):
    existing = make_asset(name="Old name", serial_number="SN-1")
    response = _dry_run(
        editor_client, f"asset_tag,name,category\n{existing.asset_tag},New name,hardware\n,Fresh laptop,hardware\n"
    )
    token = _token_from(response)
    result = _apply(editor_client, token)
    assert result.status_code == 303
    assert result.headers["location"] == "/assets"
    db.expire_all()
    fresh = db.query(Asset).filter_by(name="Fresh laptop").one()
    assert fresh.asset_tag == "HW-000002"
    assert fresh.source == "import"
    assert db.query(Asset).filter_by(asset_tag=existing.asset_tag).one().name == "New name"
    event = db.query(AuditEvent).filter_by(action="import", entity_type="asset").one()
    assert event.actor == "editor@example.test"
    assert event.summary == "Imported 1 new and 1 updated assets"
    assert event.changes == {"created": ["HW-000002"], "updated": [existing.asset_tag]}
    update_event = db.query(AuditEvent).filter_by(
        action="update", entity_type="asset", entity_id=existing.id
    ).one()
    assert update_event.changes.get("name") == ["Old name", "New name"]
    assert "serial_number" not in update_event.changes
    landing = editor_client.get("/assets")
    assert "Import applied: 1 created, 1 updated." in landing.text


def test_apply_leaves_columns_not_in_file_unchanged(editor_client: TestClient, db, make_asset):
    existing = make_asset(name="Kept", serial_number="SN-1", hostname="host-1")
    response = _dry_run(editor_client, f"asset_tag,name\n{existing.asset_tag},Renamed\n")
    result = _apply(editor_client, _token_from(response))
    assert result.status_code == 303
    db.expire_all()
    asset = db.query(Asset).filter_by(id=existing.id).one()
    assert asset.name == "Renamed"
    assert asset.serial_number == "SN-1"
    assert asset.hostname == "host-1"


def test_round_trip_export_import_reports_no_errors(admin_client: TestClient, editor_client: TestClient, db, make_asset):
    owner = db.query(User).filter_by(email="admin@example.test").one()
    location = Location(name="HQ London")
    supplier = Supplier(name="Contoso")
    db.add_all([location, supplier])
    db.commit()
    make_asset(
        name="Round one",
        category="hardware",
        owner=owner,
        location=location,
        supplier=supplier,
        classification="Confidential",
        criticality=3,
    )
    make_asset(name="Round two", category="cloud_service")
    exported = admin_client.get("/export/assets.csv")
    assert exported.status_code == 200
    response = editor_client.post(
        "/import/assets",
        data={"csrf_token": editor_client.csrf_token},
        files={"file": ("assets.csv", exported.content, "text/csv")},
    )
    assert response.status_code == 200
    assert "2 rows read" in response.text
    assert "0 to create" in response.text
    assert "2 to update" in response.text
    assert "0 rows with errors" in response.text
    _token_from(response)


def test_apply_token_from_another_session_fails(admin_client: TestClient, editor_client: TestClient, make_asset):
    make_asset(name="Base")
    response = _dry_run(admin_client, "asset_tag,name,category\n,Another laptop,hardware\n")
    token = _token_from(response)
    apply = _apply(editor_client, token)
    assert apply.status_code == 200
    assert "This import has expired or does not belong to you" in apply.text


def test_apply_twice_with_same_token_fails(editor_client: TestClient, db, make_asset):
    make_asset(name="Base")
    response = _dry_run(editor_client, "asset_tag,name,category\n,Another laptop,hardware\n")
    token = _token_from(response)
    assert _apply(editor_client, token).status_code == 303
    second = _apply(editor_client, token)
    assert second.status_code == 200
    assert "This import has expired or does not belong to you" in second.text
    db.expire_all()
    assert db.query(Asset).filter_by(name="Another laptop").count() == 1


def test_dry_run_rejects_duplicate_asset_tags(editor_client: TestClient, db, make_asset):
    asset = make_asset(name="Dup")
    response = _dry_run(editor_client, f"asset_tag,name\r\n{asset.asset_tag},One\r\n{asset.asset_tag},Two\r\n")
    assert response.status_code == 200
    assert f"Row 3: asset tag &#39;{asset.asset_tag}&#39; already appears on row 2." in response.text
    _assert_no_token(response)


def test_contracts_csv_strips_owner_email_and_asset_tags_by_scope(app, db, make_contract, make_asset):
    """#448: /export/contracts.csv omits owner_email without people:view and asset_tags without assets:view."""
    owner = User(email="contract.owner@example.test", display_name="Contract Owner", role="viewer", is_active=True)
    db.add(owner)
    db.commit()
    linked = make_asset(name="Secret Server")
    contract = make_contract(name="Scoped deal", owner_id=owner.id)
    db.add(ContractAsset(contract_id=contract.id, asset_id=linked.id))
    db.commit()

    neither = _custom_client(app, db, {"contracts": "view"}, email="c.neither@example.test")
    rows = _csv_rows(neither.get("/export/contracts.csv"))
    assert "owner_email" not in rows[0] and "asset_tags" not in rows[0]
    assert "contract.owner@example.test" not in "\n".join(",".join(r) for r in rows)
    assert linked.asset_tag not in "\n".join(",".join(r) for r in rows)

    with_people = _custom_client(app, db, {"contracts": "view", "people": "view"}, email="c.people@example.test")
    rows_p = _csv_rows(with_people.get("/export/contracts.csv"))
    assert "owner_email" in rows_p[0] and "asset_tags" not in rows_p[0]

    with_assets = _custom_client(app, db, {"contracts": "view", "assets": "view"}, email="c.assets@example.test")
    rows_a = _csv_rows(with_assets.get("/export/contracts.csv"))
    assert "owner_email" not in rows_a[0] and "asset_tags" in rows_a[0]


def test_bulk_export_strips_person_and_asset_columns_by_scope(app, db, make_contract, make_asset):
    """#448: POST /bulk/export omits owner_email, custodian_email, person custom fields, and contract asset_tags."""
    from app.register.services import custom_fields

    owner = User(email="bulk.owner@example.test", display_name="Bulk Owner", role="viewer", is_active=True)
    custodian = User(email="bulk.cust@example.test", display_name="Bulk Cust", role="viewer", is_active=True)
    db.add_all([owner, custodian])
    db.commit()
    cf_person = custom_fields.add(db, "Sponsor", "person", None, False, "", None, "admin@example.test")
    cf_text = custom_fields.add(db, "Cost centre", "text", None, False, "", None, "admin@example.test")
    db.commit()
    cf_person_col = custom_fields.csv_column(cf_person.key)
    cf_text_col = custom_fields.csv_column(cf_text.key)

    asset = make_asset(name="Bulk Laptop", owner_id=owner.id, custodian_id=custodian.id,
                       attributes={"custom": {cf_person.key: owner.id, cf_text.key: "IT-42"}})
    contract = make_contract(name="Bulk Contract", owner_id=owner.id)
    db.add(ContractAsset(contract_id=contract.id, asset_id=asset.id))
    db.commit()

    # Assets bulk export with people:none (both explicit ids and all_matching=1)
    assets_only = _custom_client(app, db, {"assets": "view"}, email="bulk.assets@example.test")
    for payload in (
        {"csrf_token": assets_only.csrf_token, "kind": "asset", "ids": [str(asset.id)]},
        {"csrf_token": assets_only.csrf_token, "kind": "asset", "all_matching": "1", "query": ""},
    ):
        resp = assets_only.post("/bulk/export", data=payload)
        assert resp.status_code == 200
        rows = _csv_rows(resp)
        assert "owner_email" not in rows[0] and "custodian_email" not in rows[0]
        assert cf_person_col not in rows[0]
        assert cf_text_col in rows[0] and "Discussion" in rows[0]
        assert "bulk.owner@example.test" not in resp.text and "bulk.cust@example.test" not in resp.text

    # Assets bulk export with people:view keeps them
    assets_people = _custom_client(app, db, {"assets": "view", "people": "view"}, email="bulk.ap@example.test")
    rows_ap = _csv_rows(assets_people.post("/bulk/export", data={
        "csrf_token": assets_people.csrf_token, "kind": "asset", "ids": [str(asset.id)],
    }))
    assert "owner_email" in rows_ap[0] and "custodian_email" in rows_ap[0] and cf_person_col in rows_ap[0]

    # Contracts bulk export with people:none and assets:none
    contracts_only = _custom_client(app, db, {"contracts": "view"}, email="bulk.contracts@example.test")
    c_resp = contracts_only.post("/bulk/export", data={
        "csrf_token": contracts_only.csrf_token, "kind": "contract", "all_matching": "1", "query": "",
    })
    assert c_resp.status_code == 200
    c_rows = _csv_rows(c_resp)
    assert "owner_email" not in c_rows[0] and "asset_tags" not in c_rows[0] and "Discussion" in c_rows[0]
    assert "bulk.owner@example.test" not in c_resp.text and asset.asset_tag not in c_resp.text


# After 3.19.1: the import keeps the asset form's rule that only People access changes who an asset names, and owner,
# custodian and assigned user stay in the asset's company.
@pytest.mark.parametrize("column", ["owner_email", "custodian_email"])
def test_import_cannot_change_a_person_without_people_access(app, db, make_asset, column):
    boss, other = (User(email=f"{n}@example.test", display_name=n, role="viewer", is_active=True)
                   for n in ("boss", "other"))
    db.add_all([boss, other])
    db.commit()
    field = "owner_id" if column == "owner_email" else "custodian_id"
    blank, held = make_asset(name="Blank"), make_asset(name="Held", **{field: boss.id})
    client = _custom_client(app, db, {"assets": "edit"})
    for tag, value in ((blank.asset_tag, boss.email), (held.asset_tag, other.email), (held.asset_tag, ""),
                       (held.asset_tag, "nobody@example.test"), ("", boss.email)):
        page = _dry_run(client, f"asset_tag,name,category,{column}\n{tag},Named,hardware,{value}\n")
        assert "People access is required to change assignments." in page.text, (tag, value)
        assert "not a known user" not in page.text
        _assert_no_token(page)
    token = _token_from(_dry_run(client, f"asset_tag,name,{column}\n{held.asset_tag},Renamed,{boss.email}\n"))
    assert _apply(client, token).status_code == 303
    db.expire_all()
    assert (held.name, getattr(held, field), getattr(blank, field)) == ("Renamed", boss.id, None)


def test_import_apply_refuses_a_person_change_when_people_access_is_gone(app, db, make_asset):
    from app.models import CustomRole

    boss = User(email="boss@example.test", display_name="boss", role="viewer", is_active=True)
    db.add(boss)
    db.commit()
    asset = make_asset(name="A")
    client = _custom_client(app, db, {"assets": "edit", "people": "view"})
    token = _token_from(_dry_run(client, f"asset_tag,owner_email\n{asset.asset_tag},{boss.email}\n"))
    role = db.query(CustomRole).one()
    role.permissions = {"areas": {"assets": "edit"}, "actions": []}
    db.commit()
    assert "People access is required" in _apply(client, token).text
    db.expire_all()
    assert asset.owner_id is None


def test_import_refuses_an_owner_from_another_company(admin_client, db, make_asset):
    from app.models import Company

    second = Company(name="Second", name_key="second")
    db.add(second)
    db.commit()
    person = User(email="elsewhere@example.test", display_name="E", role="viewer", is_active=True, company_id=second.id)
    db.add(person)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    db.commit()
    asset = make_asset(name="Ours", company_id=admin.company_id)
    page = _dry_run(admin_client, f"asset_tag,owner_email\n{asset.asset_tag},{person.email}\n")
    assert "Owner must belong to the selected company." in page.text
    _assert_no_token(page)


def test_import_cannot_clear_a_person_by_changing_category_without_people_access(app, db, make_asset):
    from app.models import CustomField

    boss = User(email="boss@example.test", display_name="boss", role="viewer", is_active=True)
    db.add_all([boss, CustomField(key="manager", label="Approver", type="person", categories=["hardware"])])
    db.commit()
    asset = make_asset(name="A", attributes={"custom": {"manager": boss.id}})
    client = _custom_client(app, db, {"assets": "edit"})
    page = _dry_run(client, f"asset_tag,category\n{asset.asset_tag},software\n")
    assert "People access is required to change assignments." in page.text
    _assert_no_token(page)
