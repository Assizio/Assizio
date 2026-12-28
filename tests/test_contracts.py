"""Tests for the contract and renewal routes (list, create, edit, delete, links, /renewals)."""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app.models import AuditEvent, Contract, ContractAsset, User
from app.register.routes.contracts import group_renewals
from tests.contract_edit import edit_contract, revision


@pytest.fixture()
def editor_client(app, db):
    """Signed-in editor client with a csrf_token attribute."""
    c = TestClient(app, follow_redirects=False)
    editor = User(email="editor@example.test", display_name="Editor Person", role="editor", is_active=True)
    db.add(editor)
    db.commit()
    response = c.post(f"/test/sign-in/{editor.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


@pytest.fixture()
def viewer_client(app, db):
    """Signed-in viewer client with a csrf_token attribute."""
    c = TestClient(app, follow_redirects=False)
    viewer = User(email="viewer@example.test", display_name="View Only", role="viewer", is_active=True)
    db.add(viewer)
    db.commit()
    response = c.post(f"/test/sign-in/{viewer.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


def valid_contract_form(**overrides) -> dict:
    form = {
        "name": "Office 365 E5",
        "kind": "subscription",
        "reference": "PO-1",
        "supplier_id": "",
        "owner_id": "",
        "start_date": "2026-01-01",
        "end_date": "2026-12-31",
        "notice_days": "30",
        "auto_renew": "",
        "annual_cost": "1234.50",
        "currency": "GBP",
        "quantity": "25",
        "status": "upcoming",
        "notes": "Annual billing",
    }
    form.update(overrides)
    return form


def audit_events(db, entity_type: str, action: str) -> list[AuditEvent]:
    db.expire_all()
    return db.query(AuditEvent).filter_by(entity_type=entity_type, action=action).all()


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


def test_contract_list_ok_for_viewer(viewer_client):
    response = viewer_client.get("/contracts")
    assert response.status_code == 200
    assert "Contracts" in response.text


def test_contract_list_filters_due_bands(db, viewer_client):
    today = date.today()
    db.expire_all()
    overdue = Contract(name="C-Overdue", kind="licence", end_date=today - timedelta(days=10))
    c30 = Contract(name="C-Thirty", kind="licence", end_date=today + timedelta(days=10))
    c60 = Contract(name="C-Sixty", kind="licence", end_date=today + timedelta(days=50))
    c90 = Contract(name="C-Ninety", kind="licence", end_date=today + timedelta(days=80))
    for contract in (overdue, c30, c60, c90):
        db.add(contract)
    db.commit()
    # "Due in N days" is cumulative (end_date between today and today+N, not past).
    expectations = {
        "overdue": ({"C-Overdue"}, {"C-Thirty", "C-Sixty", "C-Ninety"}),
        "30": ({"C-Thirty"}, {"C-Overdue", "C-Sixty", "C-Ninety"}),
        "60": ({"C-Thirty", "C-Sixty"}, {"C-Overdue", "C-Ninety"}),
        "90": ({"C-Thirty", "C-Sixty", "C-Ninety"}, {"C-Overdue"}),
    }
    for due, (present, absent) in expectations.items():
        response = viewer_client.get(f"/contracts?due={due}")
        assert response.status_code == 200
        for name in present:
            assert name in response.text
        for name in absent:
            assert name not in response.text


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def test_contract_create_redirects_and_audits(admin_client, db):
    response = admin_client.post("/contracts/new", data={**valid_contract_form(), "csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    db.expire_all()
    contract = db.query(Contract).one()
    assert contract.name == "Office 365 E5"
    assert contract.kind == "subscription"
    assert contract.status == "upcoming"
    assert contract.reference == "PO-1"
    assert contract.start_date == date(2026, 1, 1)
    assert contract.end_date == date(2026, 12, 31)
    assert contract.notice_days == 30
    assert contract.auto_renew is False
    assert contract.annual_cost == pytest.approx(1234.50)
    assert contract.currency == "GBP"
    assert contract.quantity == 25
    assert response.headers["location"] == f"/contracts/{contract.id}"
    events = audit_events(db, "contract", "create")
    assert len(events) == 1
    assert events[0].entity_id == contract.id
    assert events[0].actor == "admin@example.test"
    assert "Office 365 E5" in events[0].summary
    assert events[0].changes["name"] == [None, "Office 365 E5"]


@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({"name": ""}, "Name is required."),
        ({"name": "X", "kind": ""}, "Kind is required."),
        ({"name": "X", "kind": "bogus"}, "Kind must be one of the known kinds."),
        ({"start_date": "2026-02-01", "end_date": "2026-01-01"}, "End date must be on or after the start date."),
        ({"notice_days": "-1"}, "Notice days must be zero or more."),
        ({"annual_cost": "-2.5"}, "Annual cost must be zero or more."),
        ({"quantity": "-3"}, "Quantity must be zero or more."),
    ],
)
def test_contract_create_validation_re_renders_without_insert(admin_client, db, overrides, fragment):
    response = admin_client.post("/contracts/new", data={**valid_contract_form(), **overrides, "csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert fragment in response.text
    assert db.query(Contract).count() == 0


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


def test_contract_edit_writes_audit_diff(admin_client, db, make_contract):
    contract = make_contract(name="Before", annual_cost=100.0, quantity=5)
    form = valid_contract_form(
        name="After",
        reference="PO-2",
        start_date="2026-02-01",
        end_date="2026-11-30",
        notice_days="60",
        auto_renew="on",
        annual_cost="250.00",
        quantity="10",
        status="in_review",
    )
    response = edit_contract(admin_client, contract.id, {**form, "csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    db.expire_all()
    assert contract.name == "After"
    assert contract.annual_cost == pytest.approx(250.0)
    assert contract.auto_renew is True
    assert contract.status == "in_review"
    events = audit_events(db, "contract", "update")
    assert len(events) == 1
    assert events[0].entity_id == contract.id
    assert events[0].changes["name"] == ["Before", "After"]
    assert events[0].changes["annual_cost"] == ["100.00", "250.00"]  # 2.14.0: money audited as exact text
    assert events[0].changes["status"] == ["upcoming", "in_review"]


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


def test_viewer_cannot_create_contract(viewer_client):
    response = viewer_client.post("/contracts/new", data={**valid_contract_form(), "csrf_token": viewer_client.csrf_token})
    assert response.status_code == 403


def test_missing_csrf_token_is_forbidden(admin_client, db):
    response = admin_client.post("/contracts/new", data=valid_contract_form())
    assert response.status_code == 403
    assert db.query(Contract).count() == 0


def test_editor_cannot_delete_contract(editor_client, db, make_contract):
    contract = make_contract()
    response = editor_client.post(f"/contracts/{contract.id}/delete", data={"csrf_token": editor_client.csrf_token})
    assert response.status_code == 403
    db.expire_all()
    assert db.get(Contract, contract.id) is not None


def test_admin_delete_contract_works_and_audits(admin_client, db, make_contract):
    contract = make_contract(name="Doomed")
    contract_id = contract.id
    response = admin_client.post(f"/contracts/{contract.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    assert response.headers["location"] == "/contracts"
    db.expire_all()
    assert db.query(Contract.id).filter_by(id=contract_id).first() is None
    events = audit_events(db, "contract", "delete")
    assert len(events) == 1
    assert events[0].entity_id == contract_id
    assert "Doomed" in events[0].summary


# ---------------------------------------------------------------------------
# Linked assets
# ---------------------------------------------------------------------------


def test_link_and_unlink_asset(editor_client, db, make_contract, make_asset):
    contract = make_contract()
    asset = make_asset(name="Linked laptop")
    response = editor_client.post(
        f"/contracts/{contract.id}/assets",
        data={"asset_id": str(asset.id), "csrf_token": editor_client.csrf_token},
    )
    assert response.status_code == 303
    db.expire_all()
    links = db.query(ContractAsset).filter_by(contract_id=contract.id).all()
    assert len(links) == 1
    assert links[0].asset_id == asset.id

    # Duplicate links are refused without a second row.
    response = editor_client.post(
        f"/contracts/{contract.id}/assets",
        data={"asset_id": str(asset.id), "csrf_token": editor_client.csrf_token},
    )
    assert response.status_code == 200
    assert "already linked" in response.text
    db.expire_all()
    assert db.query(ContractAsset).filter_by(contract_id=contract.id).count() == 1

    # Unknown asset ids are refused.
    response = editor_client.post(
        f"/contracts/{contract.id}/assets",
        data={"asset_id": "999999", "csrf_token": editor_client.csrf_token},
    )
    assert response.status_code == 200
    assert "Choose an asset" in response.text
    db.expire_all()
    assert db.query(ContractAsset).filter_by(contract_id=contract.id).count() == 1

    # Unlink removes exactly this link.
    response = editor_client.post(
        f"/contracts/{contract.id}/assets/{links[0].id}/delete",
        data={"csrf_token": editor_client.csrf_token},
    )
    assert response.status_code == 303
    db.expire_all()
    assert db.query(ContractAsset).filter_by(contract_id=contract.id).count() == 0


def test_unlink_refuses_link_from_other_contract(editor_client, db, make_contract, make_asset):
    other = make_contract(name="Other contract")
    asset = make_asset(name="Other asset")
    other_link = ContractAsset(contract_id=other.id, asset_id=asset.id)
    db.add(other_link)
    db.commit()
    contract = make_contract(name="This contract")
    response = editor_client.post(
        f"/contracts/{contract.id}/assets/{other_link.id}/delete",
        data={"csrf_token": editor_client.csrf_token},
    )
    assert response.status_code == 404
    db.expire_all()
    assert db.get(ContractAsset, other_link.id) is not None


# ---------------------------------------------------------------------------
# group_renewals (pure function, fixed today)
# ---------------------------------------------------------------------------


def test_group_renewals_bands_and_subtotals():
    today = date(2026, 6, 1)
    overdue = Contract(name="A", kind="licence", status="upcoming", end_date=date(2026, 5, 25), annual_cost=100.0, notice_days=30)
    next_30 = Contract(name="B", kind="licence", status="in_review", end_date=date(2026, 6, 20), annual_cost=200.0)
    days_31_90 = Contract(name="C", kind="licence", status="upcoming", end_date=date(2026, 8, 15), annual_cost=150.5)
    days_91_365 = Contract(name="H", kind="licence", status="upcoming", end_date=date(2026, 9, 1), annual_cost=None)
    excluded = [
        Contract(name="D", kind="licence", status="renewed", end_date=date(2026, 5, 30), annual_cost=999.0),
        Contract(name="E", kind="licence", status="upcoming", end_date=date(2027, 6, 2), annual_cost=10.0),
        Contract(name="F", kind="licence", status="upcoming", end_date=None, annual_cost=10.0),
        Contract(name="G", kind="licence", status="cancelled", end_date=date(2026, 6, 30), annual_cost=10.0),
    ]
    groups = group_renewals([overdue, next_30, days_31_90, days_91_365, *excluded], today)
    by_key = {group["key"]: group for group in groups}
    assert [group["key"] for group in groups] == ["overdue", "next_30", "days_31_90", "days_91_365"]
    assert {group["label"] for group in groups} == {"Overdue", "Next 30 days", "31-90 days", "91-365 days"}
    assert by_key["overdue"]["contracts"] == [overdue]
    assert by_key["overdue"]["subtotal"] == pytest.approx(100.0)
    assert by_key["next_30"]["contracts"] == [next_30]
    assert by_key["next_30"]["subtotal"] == pytest.approx(200.0)
    assert by_key["days_31_90"]["contracts"] == [days_31_90]
    assert by_key["days_31_90"]["subtotal"] == pytest.approx(150.5)
    assert by_key["days_91_365"]["contracts"] == [days_91_365]
    assert by_key["days_91_365"]["subtotal"] == pytest.approx(0.0)
    for group in groups:
        for contract in excluded:
            assert contract not in group["contracts"]


def test_renewals_page_renders(admin_client, db, make_contract):
    make_contract(name="Soon", end_date=date.today() + timedelta(days=20), annual_cost=50.0, notice_days=30)
    response = admin_client.get("/renewals")
    assert response.status_code == 200
    assert "Renewals" in response.text
    assert "Soon" in response.text


def test_group_renewals_keeps_currencies_apart():
    today = date(2026, 6, 1)
    contracts = [
        Contract(name="G1", kind="licence", status="upcoming", end_date=date(2026, 6, 10), annual_cost=100.0, currency="GBP"),
        Contract(name="G2", kind="licence", status="upcoming", end_date=date(2026, 6, 11), annual_cost=50.0, currency="GBP"),
        Contract(name="U1", kind="licence", status="upcoming", end_date=date(2026, 6, 12), annual_cost=70.0, currency="USD"),
    ]
    band = {group["key"]: group for group in group_renewals(contracts, today)}["next_30"]
    assert band["subtotals"] == [("GBP", pytest.approx(150.0)), ("USD", pytest.approx(70.0))]
    assert band["subtotal"] == pytest.approx(150.0)


def test_due_filter_ignores_closed_contracts(viewer_client, db, make_contract):
    today = date.today()
    make_contract(name="C-Open-Overdue", status="upcoming", end_date=today - timedelta(days=3))
    make_contract(name="C-Renewed-Overdue", status="renewed", end_date=today - timedelta(days=3))
    make_contract(name="C-Cancelled-Soon", status="cancelled", end_date=today + timedelta(days=5))
    overdue = viewer_client.get("/contracts?due=overdue").text
    assert "C-Open-Overdue" in overdue
    assert "C-Renewed-Overdue" not in overdue
    assert "C-Cancelled-Soon" not in viewer_client.get("/contracts?due=30").text


# ---------------------------------------------------------------------------
# DDR-018: phone cards on the contracts and renewals lists
# ---------------------------------------------------------------------------


def _card_rows(html: str):
    from lxml.html import document_fromstring

    doc = document_fromstring(html)
    tables = doc.xpath("//table[contains(concat(' ', normalize-space(@class), ' '), ' is-cards ')]")
    return tables, [tr for t in tables for tr in t.xpath("./tbody/tr[td[@data-card='title']]")]


def test_contracts_list_is_cards_with_status_chip_and_facts(admin_client, make_contract):
    make_contract(
        name="Card contract", reference="REF-9", kind="licence", annual_cost=1200,
        end_date=date.today() + timedelta(days=10), status="in_review",
    )
    tables, rows = _card_rows(admin_client.get("/contracts").text)
    assert len(tables) == 1 and len(rows) == 1
    assert len(rows[0].xpath("./td[@data-card='title']")) == 1
    summary = " ".join(rows[0].xpath("./td[contains(@class,'card-summary')]")[0].text_content().split())
    assert "REF-9" in summary and "(10 days left)" in summary and "£1,200.00 a year" in summary
    assert "In review" in rows[0].xpath("./td[contains(@class,'card-chip')]")[0].text_content()


def test_renewals_list_is_cards_with_days_left_chip(admin_client, make_contract):
    make_contract(name="Soon", kind="licence", end_date=date.today() + timedelta(days=20), annual_cost=50.0, notice_days=30)
    tables, rows = _card_rows(admin_client.get("/renewals").text)
    assert tables and len(rows) == 1
    assert len(rows[0].xpath("./td[@data-card='title']")) == 1
    summary = " ".join(rows[0].xpath("./td[contains(@class,'card-summary')]")[0].text_content().split())
    assert "Ends " in summary and "Renewal notice " in summary and "£50.00 a year" in summary
    assert "20 days left" in rows[0].xpath("./td[contains(@class,'card-chip')]")[0].text_content()


# ---------------------------------------------------------------------------
# #702: Renewals band headers, aligned countdown columns, calm urgency scale
# ---------------------------------------------------------------------------


def test_countdown_badge_calm_urgency_scale():
    from app.templating import countdown_badge

    today = date(2026, 12, 14)
    assert countdown_badge(None, today=today) == {"tone": "quiet", "text": "Not set"}
    assert countdown_badge(today - timedelta(days=14), kind="expiry", today=today) == {
        "tone": "bad",
        "text": "Expired 14 days ago",
    }
    assert countdown_badge(today - timedelta(days=1), kind="notice", today=today) == {
        "tone": "bad",
        "text": "Missed 1 day ago",
    }
    assert countdown_badge(today - timedelta(days=10), kind="review", today=today) == {
        "tone": "bad",
        "text": "10 days overdue",
    }
    assert countdown_badge(today, kind="expiry", today=today) == {"tone": "warn", "text": "Expires today"}
    assert countdown_badge(today, kind="notice", today=today) == {"tone": "warn", "text": "Due today"}
    assert countdown_badge(today + timedelta(days=1), today=today) == {"tone": "warn", "text": "1 day left"}
    assert countdown_badge(today + timedelta(days=30), today=today) == {"tone": "warn", "text": "30 days left"}
    assert countdown_badge(today + timedelta(days=31), today=today) == {"tone": "info", "text": "31 days left"}
    assert countdown_badge(today + timedelta(days=90), today=today) == {"tone": "info", "text": "90 days left"}
    assert countdown_badge(today + timedelta(days=91), today=today) == {"tone": "quiet", "text": "91 days left"}
    assert countdown_badge(today + timedelta(days=1650), today=today) == {"tone": "quiet", "text": "1,650 days left"}


def test_renewals_band_headers_and_aligned_countdown_columns(admin_client, make_contract):
    from lxml.html import document_fromstring

    today = date.today()
    make_contract(name="Past due", status="upcoming", end_date=today - timedelta(days=5), notice_days=30, annual_cost=100)
    make_contract(name="Soon due", status="in_review", end_date=today + timedelta(days=15), notice_days=30, annual_cost=250)
    make_contract(name="Mid due", status="upcoming", end_date=today + timedelta(days=60), notice_days=15, annual_cost=400)
    make_contract(name="Far out", status="upcoming", end_date=today + timedelta(days=200), notice_days=60, annual_cost=900)

    html = admin_client.get("/renewals").text
    doc = document_fromstring(html)

    # Band headers use aligned title/count/subtotal layout with no variable-width .badge pills inside headings.
    heads = doc.xpath("//header[contains(@class, 'renewals-band__head')]")
    assert len(heads) == 4
    assert not doc.xpath("//header[contains(@class, 'renewals-band__head')]//*[contains(@class, 'badge')]")
    subtotals = [h.xpath("string(.//span[contains(@class, 'renewals-band__subval')])").strip() for h in heads]
    assert subtotals == ["£100.00", "£250.00", "£400.00", "£900.00"]

    # Separate Days left and Notice status columns exist and no green .badge.ok pills appear on >90d contracts.
    header_texts = [th.text_content().strip() for th in doc.xpath("(//table[contains(@class, 'renewals-table')])[1]/thead//th")]
    assert "Days left" in header_texts and "Notice status" in header_texts
    assert not doc.xpath("//table[contains(@class, 'renewals-table')]//span[contains(@class, 'badge') and contains(@class, 'ok')]")

    # Calm urgency tones in countdown cells across the four bands.
    overdue_tones = doc.xpath("//section[contains(@class, 'renewals-band--overdue')]//td[contains(@class, 'c-countdown')]/span/@class")
    assert all("bad" in c for c in overdue_tones)
    far_tones = doc.xpath("//section[contains(@class, 'renewals-band--days_91_365')]//td[contains(@class, 'c-countdown')]/span/@class")
    assert far_tones and all("quiet" in c for c in far_tones)


def test_contracts_list_aligned_countdown_and_ddr020_statuses(admin_client, make_contract):
    from lxml.html import document_fromstring

    today = date.today()
    make_contract(name="C-Lapsed", status="lapsed", end_date=today - timedelta(days=14))
    make_contract(name="C-Review", status="in_review", end_date=today + timedelta(days=12))
    make_contract(name="C-Mid", status="upcoming", end_date=today + timedelta(days=45))
    make_contract(name="C-Far", status="upcoming", end_date=today + timedelta(days=1650))
    make_contract(name="C-Renewed", status="renewed", end_date=today + timedelta(days=300))
    make_contract(name="C-Cancelled", status="cancelled", end_date=today + timedelta(days=200))

    doc = document_fromstring(admin_client.get("/contracts").text)
    headers = [th.text_content().strip() for th in doc.xpath("//table[contains(@class, 'list')]/thead//th")]
    assert "Ends" in headers and "Days left" in headers
    assert not doc.xpath("//table[contains(@class, 'list')]//span[contains(@class, 'badge') and contains(@class, 'ok')]")

    def row_classes(name: str) -> tuple[str, str]:
        tr = doc.xpath(f"//table[contains(@class, 'list')]/tbody/tr[.//a[normalize-space()='{name}']]")[0]
        cd = tr.xpath("./td[contains(@class, 'c-countdown')]/span/@class")[0]
        st = tr.xpath("./td[contains(@class, 'c-status')]/span/@class")[0]
        return cd, st

    assert row_classes("C-Lapsed") == ("badge bad", "badge bad")
    assert row_classes("C-Review") == ("badge warn", "badge warn")
    assert row_classes("C-Mid") == ("badge info", "badge quiet")
    assert row_classes("C-Far") == ("badge quiet", "badge quiet")
    assert row_classes("C-Renewed") == ("badge quiet", "badge quiet")
    assert row_classes("C-Cancelled") == ("badge quiet", "badge muted")


def test_suppliers_next_review_uses_calm_urgency_scale(admin_client, db):
    from lxml.html import document_fromstring
    from app.models import Supplier

    today = date.today()
    db.add_all([
        Supplier(name="Sup Overdue", next_review_date=today - timedelta(days=10)),
        Supplier(name="Sup Soon", next_review_date=today + timedelta(days=20)),
        Supplier(name="Sup Mid", next_review_date=today + timedelta(days=60)),
        Supplier(name="Sup Far", next_review_date=today + timedelta(days=165)),
    ])
    db.commit()

    doc = document_fromstring(admin_client.get("/suppliers").text)
    assert not doc.xpath("//span[contains(@class, 'date-countdown')]//span[contains(@class, 'ok')]")

    def review_badge_class(name: str) -> str:
        tr = doc.xpath(f"//table[contains(@class, 'supplier-portfolio')]/tbody/tr[.//a[normalize-space()='{name}']]")[0]
        return tr.xpath(".//span[contains(@class, 'date-countdown')]/span[contains(@class, 'badge')]/@class")[0]

    assert review_badge_class("Sup Overdue") == "badge bad"
    assert review_badge_class("Sup Soon") == "badge warn"
    assert review_badge_class("Sup Mid") == "badge info"
    assert review_badge_class("Sup Far") == "badge quiet"



# After 3.19.1: a save from a form opened before the contract changed is refused, as for an asset.
def test_a_stale_contract_edit_is_refused_and_writes_nothing(admin_client, db, make_contract):
    contract = make_contract(name="Before", quantity=5)
    opened = revision(admin_client, contract.id)
    first = edit_contract(admin_client, contract.id,
                          {**valid_contract_form(name="First"), "csrf_token": admin_client.csrf_token})
    assert first.status_code == 303
    for posted in (opened, ""):
        stale = admin_client.post(f"/contracts/{contract.id}/edit", data={
            **valid_contract_form(name="Second"), "csrf_token": admin_client.csrf_token, "revision": posted})
        assert stale.status_code == 409 and "Nothing was saved" in stale.text
        assert f"/contracts/{contract.id}/edit" in stale.text and "Second" in stale.text
    db.expire_all()
    assert contract.name == "First" and len(audit_events(db, "contract", "update")) == 1


def test_renewals_show_a_page_at_a_time_with_whole_band_totals(admin_client, db, make_contract, monkeypatch):
    from lxml.html import document_fromstring

    from app.reporting.services import register_views

    monkeypatch.setattr(register_views, "RENEWALS_PAGE", 3)
    today = date.today()
    ends = [-9, -8, 5, 6, 7, 50, 60]  # two overdue, three in 30 days, two in 31 to 90 days, none later
    for n, days in enumerate(ends):
        make_contract(name=f"Deal {n}", end_date=today + timedelta(days=days), annual_cost=10)

    def page(url):
        doc = document_fromstring(admin_client.get(url).text)
        bands = {}
        for band in doc.xpath("//section[contains(@class, 'renewals-band')]"):
            names = [a.text for a in band.xpath(".//td[contains(@class, 'c-title')]/a")]
            count = band.xpath("string(.//*[@class='renewals-band__count'])")
            total = band.xpath("string(.//*[@class='renewals-band__subval'])").strip()
            bands[band.get("aria-labelledby")[5:]] = (names, count, total, len(band.xpath(".//tfoot")))
        links = {a.text: a.get("href") for a in doc.xpath("//div[@class='pager']/a")}
        return bands, links

    empty = ([], "0 contracts", "", 0)
    bands, links = page("/renewals?q=Deal")
    # The band cut by the end of the page keeps its whole count and total, and no total under its part of the rows.
    assert bands == {"overdue": (["Deal 0", "Deal 1"], "2 contracts", "£20.00", 1),
                     "next_30": (["Deal 2"], "3 contracts", "£30.00", 0), "days_91_365": empty}
    assert set(links) == {"Next"} and "q=Deal" in links["Next"]
    bands, links = page(links["Next"])
    assert bands == {"next_30": (["Deal 3", "Deal 4"], "3 contracts", "£30.00", 0),
                     "days_31_90": (["Deal 5"], "2 contracts", "£20.00", 0), "days_91_365": empty}
    assert set(links) == {"Previous", "Next"}
    assert page("/renewals?page=99")[0]["days_31_90"][0] == ["Deal 6"]
    assert page("/renewals?page=x")[0] == page("/renewals")[0]
