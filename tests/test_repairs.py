"""Repairs (3.13.0, #205 Repair and RMA management): open and close rules, the data check before a device leaves,
one open repair per asset, the transition rules and the repairs module."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from lxml.html import document_fromstring
from sqlalchemy.exc import IntegrityError

from tests.html_query import one, text
from app.models import Asset, AssetRepair, AssetStageChange, AuditEvent, Supplier, User
from app.platform.services import modules
from app.register.services import repairs as rp

NOW = datetime(2026, 12, 11, 9, 0, 0)


def _user(db, email, role="viewer"):
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def people(db):
    return {"editor": _user(db, "ed@example.test", "editor"), "viewer": _user(db, "viewer@example.test"),
            "alice": _user(db, "alice@example.test")}


def _sign_in(client, user):
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


def _open(db, asset, people, **form):
    row = rp.open_new(db, asset, people["editor"], {"fault": "Screen flickers", **form}, NOW)
    db.commit()
    return row


# ------------------------------------------------------------------ opening
def test_opening_moves_the_asset_to_in_repair_and_records_who_and_why(db, make_asset, people):
    asset = make_asset(name="Laptop")
    row = _open(db, asset, people, repaired_by="Dell", rma_reference="RMA-7", cost="120.50", currency="eur",
                warranty_claim="on", notes="Second time")
    assert asset.lifecycle_stage == "in_repair"
    assert (row.cost, row.currency, row.warranty_claim, row.rma_reference) == (Decimal("120.50"), "EUR", True, "RMA-7")
    change = db.query(AssetStageChange).filter_by(asset_id=asset.id, to_stage="in_repair").one()
    assert change.changed_by == "ed@example.test" and "Screen flickers" in change.reason
    assert db.query(AuditEvent).filter_by(action="repair_open", entity_id=asset.id).count() == 1


def test_opening_needs_an_editor_a_fault_and_valid_fields(db, make_asset, people):
    asset = make_asset(name="Laptop")
    with pytest.raises(rp.RepairError, match="Only editors"):
        rp.open_new(db, asset, people["viewer"], {"fault": "x"}, NOW)
    with pytest.raises(rp.RepairError, match="Describe the fault"):
        rp.open_new(db, asset, people["editor"], {"fault": " "}, NOW)
    for bad, text in (({"cost": "abc"}, "number"), ({"currency": "pounds"}, "three-letter"), ({"sent_on": "2027-01-01"}, "future"),
                      ({"sent_on": "x"}, "YYYY-MM-DD"), ({"supplier_id": "999999"}, "supplier"),
                      ({"data_check": "polished"}, "list"), ({"rma_reference": "r" * 121}, "at most")):
        with pytest.raises(rp.RepairError, match=text):
            rp.open_new(db, asset, people["editor"], {"fault": "x", **bad}, NOW)
    assert db.query(AssetRepair).count() == 0 and asset.lifecycle_stage == "in_use"


def test_a_supplier_from_the_register_can_be_named(db, make_asset, people):
    supplier = Supplier(name="Repair Co")
    db.add(supplier)
    db.commit()
    row = _open(db, make_asset(name="Laptop"), people, supplier_id=str(supplier.id))
    assert row.supplier_id == supplier.id


def test_the_stage_rules_apply_when_opening(db, make_asset, people):
    for stage in ("disposed", "planned"):
        asset = make_asset(name=stage, lifecycle_stage=stage)
        with pytest.raises(rp.RepairError, match="cannot go from"):
            rp.open_new(db, asset, people["editor"], {"fault": "x"}, NOW)
        assert asset.lifecycle_stage == stage


def test_only_one_repair_can_be_open(db, make_asset, people):
    asset = make_asset(name="Laptop")
    _open(db, asset, people)
    with pytest.raises(rp.RepairError, match="already has an open repair"):
        rp.open_new(db, asset, people["editor"], {"fault": "again"}, NOW)
    db.add(AssetRepair(asset_id=asset.id, fault="direct", opened_by="x"))  # the database says no too
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ------------------------------------------------------------------ the data check
def test_a_device_that_stores_data_needs_a_data_check_before_it_leaves(db, make_asset, people):
    laptop = make_asset(name="Laptop")
    assert rp.stores_data(db, laptop)
    with pytest.raises(rp.RepairError, match="stores data"):
        rp.open_new(db, laptop, people["editor"], {"fault": "x", "sent_on": "2026-12-10"}, NOW)
    assert laptop.lifecycle_stage == "in_use" and db.query(AssetRepair).count() == 0
    row = rp.open_new(db, laptop, people["editor"], {"fault": "x", "sent_on": "2026-12-10", "data_check": "wiped"}, NOW)
    assert (row.data_check, row.data_checked_by, row.data_checked_at) == ("wiped", "ed@example.test", NOW)


def test_the_data_check_is_not_asked_for_what_stores_no_data_or_stays_on_site(db, make_asset, people):
    software = make_asset(name="Licence", category="software")
    assert not rp.stores_data(db, software)
    assert rp.open_new(db, software, people["editor"], {"fault": "x", "sent_on": "2026-12-10"}, NOW).sent_on
    laptop = make_asset(name="Laptop")
    assert rp.open_new(db, laptop, people["editor"], {"fault": "x"}, NOW).sent_on is None  # not leaving yet


def test_sending_it_later_also_needs_the_data_check(db, make_asset, people):
    laptop = make_asset(name="Laptop")
    row = _open(db, laptop, people)
    with pytest.raises(rp.RepairError, match="stores data"):
        rp.update(db, row, people["editor"], {"sent_on": "2026-12-10"}, NOW)
    db.rollback()
    row = db.get(AssetRepair, row.id)
    assert row.sent_on is None
    rp.update(db, row, people["editor"], {"sent_on": "2026-12-10", "data_check": "removed", "rma_reference": "R9"}, NOW)
    assert (row.sent_on.isoformat(), row.data_check, row.rma_reference) == ("2026-12-10", "removed", "R9")
    rp.update(db, row, people["editor"], {"sent_on": "2026-12-10", "cost": "40"}, NOW)  # the check stays
    assert row.data_check == "removed" and row.cost == Decimal("40.00")


# ------------------------------------------------------------------ closing
def test_closing_needs_an_outcome(db, make_asset, people):
    asset = make_asset(name="Laptop")
    row = _open(db, asset, people)
    with pytest.raises(rp.RepairError, match="outcome"):
        rp.close(db, row, people["editor"], {}, NOW)
    with pytest.raises(rp.RepairError, match="outcome"):
        rp.close(db, row, people["editor"], {"outcome": "fixed"}, NOW)
    assert row.closed_at is None and asset.lifecycle_stage == "in_repair"


def test_a_repaired_asset_goes_back_in_use_with_a_person_else_in_stock(db, make_asset, people):
    held = make_asset(name="Held", assigned_user_id=people["alice"].id)
    row = _open(db, held, people)
    rp.close(db, row, people["editor"], {"outcome": "repaired"}, NOW)
    assert held.lifecycle_stage == "in_use" and row.outcome == "repaired" and row.closed_by == "ed@example.test"
    spare = make_asset(name="Spare")
    row2 = _open(db, spare, people)
    rp.close(db, row2, people["editor"], {"outcome": "repaired"}, NOW)
    assert spare.lifecycle_stage == "in_stock"
    third = make_asset(name="Chosen")
    row3 = _open(db, third, people)
    rp.close(db, row3, people["editor"], {"outcome": "repaired", "next_stage": "in_stock"}, NOW)
    assert third.lifecycle_stage == "in_stock"
    assert db.query(AssetStageChange).filter_by(asset_id=third.id, to_stage="in_stock").one().changed_by == "ed@example.test"


def test_replaced_or_unrepairable_offers_pending_disposal_or_retired_only(db, make_asset, people):
    asset = make_asset(name="Dead")
    row = _open(db, asset, people)
    with pytest.raises(rp.RepairError, match="can go to"):
        rp.close(db, row, people["editor"], {"outcome": "unrepairable", "next_stage": "in_use"}, NOW)
    assert asset.lifecycle_stage == "in_repair"
    rp.close(db, row, people["editor"], {"outcome": "unrepairable"}, NOW)
    assert asset.lifecycle_stage == "pending_disposal"
    other = make_asset(name="Swapped")
    row2 = _open(db, other, people)
    rp.close(db, row2, people["editor"], {"outcome": "replaced", "next_stage": "retired"}, NOW)
    assert other.lifecycle_stage == "retired"


def test_the_stage_is_left_alone_when_the_asset_is_no_longer_in_repair(db, make_asset, people):
    asset = make_asset(name="Laptop")
    row = _open(db, asset, people)
    asset.lifecycle_stage = "lost_stolen"
    db.commit()
    rp.close(db, row, people["editor"], {"outcome": "repaired"}, NOW)
    assert asset.lifecycle_stage == "lost_stolen" and row.closed_at is not None


def test_a_closed_repair_cannot_change_and_a_new_one_can_open(db, make_asset, people):
    asset = make_asset(name="Laptop")
    row = _open(db, asset, people)
    rp.close(db, row, people["editor"], {"outcome": "repaired"}, NOW)
    for call in (lambda: rp.close(db, row, people["editor"], {"outcome": "repaired"}, NOW),
                 lambda: rp.update(db, row, people["editor"], {"notes": "x"}, NOW)):
        with pytest.raises(rp.RepairError, match="closed"):
            call()
    assert _open(db, asset, people, fault="Again").id != row.id
    assert db.query(AuditEvent).filter_by(action="repair_close").count() == 1


def test_the_database_requires_an_outcome_exactly_when_closed(db, make_asset):
    asset = make_asset(name="Laptop")
    db.add(AssetRepair(asset_id=asset.id, fault="x", opened_by="x", closed_at=NOW))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_the_returned_date_cannot_precede_the_sent_date(db, make_asset, people):
    asset = make_asset(name="Laptop")
    row = _open(db, asset, people, sent_on="2026-12-10", data_check="wiped")
    with pytest.raises(rp.RepairError, match="before the sent-on"):
        rp.close(db, row, people["editor"], {"outcome": "repaired", "returned_on": "2026-12-01"}, NOW)
    assert rp.days_out(row, NOW.date()) == 1


# ------------------------------------------------------------------ the pages and the module
def test_the_module_guard_answers_404_for_pages_and_403_for_changes(client, db, make_asset, people):
    asset = make_asset(name="Laptop")
    modules.save(db, {"repairs": False}, "tests")
    db.commit()
    _sign_in(client, people["editor"])
    assert client.get("/repairs").status_code == 404
    assert client.get(f"/assets/{asset.id}/repairs/new").status_code == 404
    assert client.post(f"/assets/{asset.id}/repairs", data={"csrf_token": client.csrf_token, "fault": "x"}).status_code == 403
    assert client.post("/repairs/1/close", data={"csrf_token": client.csrf_token, "outcome": "repaired"}).status_code == 403
    assert db.query(AssetRepair).count() == 0
    body = client.get(f"/assets/{asset.id}").text
    assert 'id="repairs"' not in body and 'href="/repairs"' not in body
    assert not document_fromstring(body).xpath("//*[@id='repairs' or @href='/repairs']")


@pytest.mark.usefixtures("modules_on")
def test_open_update_and_close_through_the_pages(client, db, make_asset, people):
    asset = make_asset(name="Laptop")
    _sign_in(client, people["editor"])
    page = client.get(f"/assets/{asset.id}/repairs/new?condition=damaged")
    assert page.status_code == 200 and "Came back from a loan: damaged." in page.text
    refused = client.post(f"/assets/{asset.id}/repairs", data={"csrf_token": client.csrf_token, "fault": "Dead", "sent_on": "2026-12-10"})
    assert refused.status_code == 400 and "stores data" in refused.text and 'value="Dead"' not in refused.text
    assert not document_fromstring(refused.text).xpath("//*[@value='Dead']")
    assert db.query(AssetRepair).count() == 0
    ok = client.post(f"/assets/{asset.id}/repairs", data={"csrf_token": client.csrf_token, "fault": "Dead",
                                                          "sent_on": "2026-12-10", "data_check": "encrypted"})
    assert ok.status_code == 303
    db.expire_all()
    repair = db.query(AssetRepair).one()
    assert db.get(Asset, asset.id).lifecycle_stage == "in_repair"
    card = client.get(f"/assets/{asset.id}").text
    repairs = one(document_fromstring(card).xpath("//*[@id='repairs']"), "repairs card")
    assert any("Encrypted at rest" in text(value) for value in repairs.iter("dd"))
    form = one(repairs.xpath(".//form[@method='post' and @action=$url]", url=f"/repairs/{repair.id}/close"),
               "close repair")
    assert text(one(form.xpath(".//button[@type='submit']"), "close button")) == "Close the repair"
    again = client.get(f"/assets/{asset.id}/repairs/new")
    assert again.status_code == 303
    client.post(f"/repairs/{repair.id}/update", data={"csrf_token": client.csrf_token, "sent_on": "2026-12-10", "rma_reference": "RMA-1"})
    db.expire_all()
    assert db.get(AssetRepair, repair.id).rma_reference == "RMA-1"
    listing = client.get("/repairs").text
    assert "Laptop" in listing and "RMA-1" in listing and "Open (1)" in listing
    client.post(f"/repairs/{repair.id}/close", data={"csrf_token": client.csrf_token, "outcome": "repaired"})
    db.expire_all()
    assert db.get(AssetRepair, repair.id).outcome == "repaired" and db.get(Asset, asset.id).lifecycle_stage == "in_stock"
    assert "Closed (1)" in client.get("/repairs?state=closed").text
    assert "Laptop" not in client.get("/repairs?state=open").text


@pytest.mark.usefixtures("modules_on")
def test_a_viewer_sees_the_list_but_cannot_change(client, db, make_asset, people):
    asset = make_asset(name="Laptop")
    _open(db, asset, people)
    _sign_in(client, people["viewer"])
    assert client.get("/repairs").status_code == 200
    card = client.get(f"/assets/{asset.id}").text
    doc = document_fromstring(card)
    one(doc.xpath("//*[@id='repairs']"), "repairs card")
    assert "Close the repair" not in card
    assert client.get(f"/assets/{asset.id}/repairs/new").status_code == 403
    repair = db.query(AssetRepair).one()
    assert not doc.xpath("//*[@action=$url or @formaction=$url]", url=f"/repairs/{repair.id}/close")
    client.post(f"/repairs/{repair.id}/close", data={"csrf_token": client.csrf_token, "outcome": "repaired"})
    db.expire_all()
    assert db.get(AssetRepair, repair.id).closed_at is None


@pytest.mark.usefixtures("modules_on")
def test_the_navigation_lists_repairs_and_moves_while_the_module_is_on(client, db, people):
    _sign_in(client, people["viewer"])
    body = client.get("/assets").text
    doc = document_fromstring(body)
    assert doc.xpath("//nav//a[@href='/repairs']")
    assert doc.xpath("//nav//a[@href='/moves']")


@pytest.mark.usefixtures("modules_on")
def test_the_repairs_list_is_phone_cards_and_the_chip_shows_only_while_open(client, db, make_asset, people):
    """DDR-018: the asset is the title, the fault is the sub line, and only an open repair has a chip."""
    asset = make_asset(name="Laptop")
    row = _open(db, asset, people, sent_on="2026-12-10", rma_reference="RMA-7", data_check="encrypted")
    _sign_in(client, people["editor"])
    doc = document_fromstring(client.get("/repairs").text)
    table = one(doc.xpath("//table[contains(concat(' ', @class, ' '), ' is-cards ')]"), "repair cards table")
    rows = table.xpath("./tbody/tr")
    assert len(rows) == 1 and len(rows[0].xpath("./td[@data-card='title']")) == 1
    summary = text(one(rows[0].xpath("./td[@class='card-summary']"), "card summary"))
    assert "Screen flickers" in summary and "RMA RMA-7" in summary and "Sent 10 Dec 2026" in summary and "days out" in summary
    assert text(one(rows[0].xpath("./td[@class='card-chip']"), "card chip")) == "Open"
    client.post(f"/repairs/{row.id}/close", data={"csrf_token": client.csrf_token, "outcome": "repaired"})
    closed = document_fromstring(client.get("/repairs?state=closed").text)
    closed_row = one(closed.xpath("//table[contains(@class, 'is-cards')]/tbody/tr"), "closed repair")
    assert text(one(closed_row.xpath("./td[@class='card-chip']"), "card chip")) == ""
    assert "Repaired" in text(one(closed_row.xpath("./td[@class='card-summary']"), "card summary"))


def test_a_repair_cannot_retire_a_device_that_is_on_loan(db, make_asset, people):
    """#849 Block retirement of a device that is on loan: the refusal leaves the repair, asset and loan as they were."""
    from app.collaboration.services import checkouts

    asset = make_asset(name="Laptop")
    loan = checkouts.check_out(db, asset, people["alice"], people["editor"], {}, NOW)
    row = _open(db, asset, people)
    with pytest.raises(rp.RepairError, match="on loan. Record its return") as refused:
        rp.close(db, row, people["editor"], {"outcome": "unrepairable", "next_stage": "retired"}, NOW)
    assert refused.value.field == "next_stage" and "Alice" not in str(refused.value)
    assert (row.outcome, row.closed_at, row.returned_on) == (None, None, None)
    assert asset.lifecycle_stage == "in_repair" and loan.returned_at is None
    assert db.query(AuditEvent).filter_by(action="repair_close").count() == 0
    checkouts.record_return(db, asset, people["editor"], {}, NOW)
    rp.close(db, row, people["editor"], {"outcome": "unrepairable", "next_stage": "retired"}, NOW)
    assert asset.lifecycle_stage == "retired" and row.outcome == "unrepairable"


def test_a_repair_on_a_loaned_device_can_still_close_to_an_active_stage(db, make_asset, people):
    from app.collaboration.services import checkouts

    for outcome, stage in (("repaired", "in_use"), ("unrepairable", "pending_disposal")):
        asset = make_asset(name="Laptop")
        checkouts.check_out(db, asset, people["alice"], people["editor"], {}, NOW)
        rp.close(db, _open(db, asset, people), people["editor"], {"outcome": outcome, "next_stage": stage}, NOW)
        assert asset.lifecycle_stage == stage
