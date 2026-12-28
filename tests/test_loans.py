"""Loans (3.13.0, #202 Loaner asset management): expected return dates, reminders and overdue notices sent once, the
overdue list and the condition recorded on return (app/collaboration/services/checkouts.py)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from lxml.html import document_fromstring

from app.models import AssetCheckout, Notification, User
from app.collaboration.services import checkouts as co
from tests.html_query import one, text

pytestmark = pytest.mark.usefixtures("modules_on")

NOW = datetime(2026, 12, 11, 9, 0, 0)
TODAY = NOW.date()


def _user(db, email, role="viewer"):
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def people(db):
    return {"editor": _user(db, "ed@example.test", "editor"), "alice": _user(db, "alice@example.test"),
            "viewer": _user(db, "viewer@example.test")}


def _sign_in(client, user):
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


def _loan(db, make_asset, people, expected=None, name="Laptop", out=None):
    asset = make_asset(name=name)
    form = {"checked_out_on": out or "", "expected_return_on": expected.isoformat() if expected else ""}
    row = co.check_out(db, asset, people["alice"], people["editor"], form, NOW)
    db.commit()
    return asset, row


def _notes(db, event):
    return db.query(Notification).filter_by(kind="checkout", event=event).all()


def _loan_input(body, action, name, kind, label):
    page = document_fromstring(body)
    form = one(page.xpath("//form[@action=$url]", url=action), action)
    assert form.get("method", "").lower() == "post"
    field = one(form.xpath(".//input[@name=$name]", name=name), name)
    assert field.get("type") == kind and "disabled" not in field.attrib
    assert field.get("id")
    assert text(one(form.xpath(".//label[@for=$id]", id=field.get("id")), label)) == label


# ------------------------------------------------------------------ the expected return date
def test_a_loan_may_carry_an_expected_return_date(db, make_asset, people):
    _, row = _loan(db, make_asset, people, expected=TODAY + timedelta(days=14))
    assert row.expected_return_date == TODAY + timedelta(days=14)
    _, plain = _loan(db, make_asset, people, name="Phone")
    assert plain.expected_return_date is None


def test_the_expected_date_cannot_be_before_the_check_out_date_or_badly_written(db, make_asset, people):
    asset = make_asset(name="Laptop")
    with pytest.raises(co.CheckoutError, match="before the check-out date"):
        co.check_out(db, asset, people["alice"], people["editor"],
                     {"checked_out_on": "2026-12-10", "expected_return_on": "2026-12-09"}, NOW)
    with pytest.raises(co.CheckoutError, match="YYYY-MM-DD"):
        co.check_out(db, asset, people["alice"], people["editor"], {"expected_return_on": "11/12/2026"}, NOW)
    with pytest.raises(co.CheckoutError, match="too far"):
        co.check_out(db, asset, people["alice"], people["editor"], {"expected_return_on": "2099-01-01"}, NOW)
    row = co.check_out(db, asset, people["alice"], people["editor"],
                       {"checked_out_on": "2026-12-10", "expected_return_on": "2026-12-10"}, NOW)
    assert row.expected_return_date == date(2026, 12, 10)  # the same day is allowed


def test_an_editor_can_change_or_clear_the_date_of_an_open_loan(db, make_asset, people):
    asset, row = _loan(db, make_asset, people, expected=TODAY + timedelta(days=3))
    with pytest.raises(co.CheckoutError, match="Only editors"):
        co.set_expected_return(db, asset, people["viewer"], "2026-12-30")
    co.set_expected_return(db, asset, people["editor"], "2026-12-30")
    assert row.expected_return_date == date(2026, 12, 30)
    with pytest.raises(co.CheckoutError, match="before the check-out"):
        co.set_expected_return(db, asset, people["editor"], "2026-01-01")
    co.set_expected_return(db, asset, people["editor"], "")
    assert row.expected_return_date is None
    co.record_return(db, asset, people["editor"], {}, NOW)
    with pytest.raises(co.CheckoutError, match="not checked out"):
        co.set_expected_return(db, asset, people["editor"], "2026-12-30")


def test_the_date_can_be_set_from_the_asset_page(client, db, make_asset, people):
    asset, row = _loan(db, make_asset, people)
    _sign_in(client, people["editor"])
    body = client.get(f"/assets/{asset.id}?tab=checkout").text
    _loan_input(body, f"/assets/{asset.id}/checkout/expected-return", "expected_return_on", "date", "Due back")
    far = (date.today() + timedelta(days=20)).isoformat()
    response = client.post(f"/assets/{asset.id}/checkout/expected-return",
                           data={"csrf_token": client.csrf_token, "expected_return_on": far})
    assert response.status_code == 303
    db.refresh(row)
    assert row.expected_return_date.isoformat() == far
    _sign_in(client, people["viewer"])
    client.post(f"/assets/{asset.id}/checkout/expected-return",
                data={"csrf_token": client.csrf_token, "expected_return_on": "2027-01-01"})
    db.refresh(row)
    assert row.expected_return_date.isoformat() == far  # a viewer cannot


# ------------------------------------------------------------------ reminders and overdue notices
def test_the_reminder_goes_to_the_recipient_and_the_person_who_checked_out_once(db, make_asset, people):
    _, row = _loan(db, make_asset, people, expected=TODAY + timedelta(days=2))
    result = co.run_reminders(db, NOW)
    db.commit()
    assert (result.reminders, result.overdue) == (1, 0)
    assert {n.user_id for n in _notes(db, "return_due")} == {people["alice"].id, people["editor"].id}
    assert row.reminder_sent_at == NOW
    assert co.run_reminders(db, NOW + timedelta(hours=3)).reminders == 0  # once only
    db.commit()
    assert len(_notes(db, "return_due")) == 2


def test_no_reminder_before_the_window(db, make_asset, people):
    _loan(db, make_asset, people, expected=TODAY + timedelta(days=3))
    assert co.run_reminders(db, NOW).reminders == 0
    assert co.run_reminders(db, NOW + timedelta(days=1)).reminders == 1


def test_the_window_is_an_admin_setting(db, make_asset, people):
    _loan(db, make_asset, people, expected=TODAY + timedelta(days=6))
    assert co.reminder_days(db) == 2
    assert co.save_settings(db, {"reminder_days": "7", "terms": ""}, "admin@example.test") == []
    db.commit()
    assert co.reminder_days(db) == 7
    assert co.run_reminders(db, NOW).reminders == 1
    assert co.save_settings(db, {"reminder_days": "31"}, "admin@example.test")
    assert co.save_settings(db, {"reminder_days": "x"}, "admin@example.test")
    assert co.save_settings(db, {"terms": ""}, "admin@example.test") == [] and co.reminder_days(db) == 7  # kept


def test_an_overdue_notice_is_sent_once_and_a_returned_loan_is_left_alone(db, make_asset, people):
    asset, row = _loan(db, make_asset, people, expected=TODAY + timedelta(days=1))
    later = NOW + timedelta(days=3)
    result = co.run_reminders(db, later)
    db.commit()
    assert (result.reminders, result.overdue) == (0, 1)
    assert len(_notes(db, "return_overdue")) == 2 and row.overdue_notified_at == later
    assert co.run_reminders(db, later + timedelta(days=1)).overdue == 0
    other, _ = _loan(db, make_asset, people, expected=TODAY + timedelta(days=1), name="Tablet")
    co.record_return(db, other, people["editor"], {}, NOW)
    db.commit()
    assert co.run_reminders(db, later).overdue == 0


def test_moving_the_date_later_asks_for_the_reminder_again(db, make_asset, people):
    asset, row = _loan(db, make_asset, people, expected=TODAY + timedelta(days=1))
    co.run_reminders(db, NOW)
    db.commit()
    assert row.reminder_sent_at is not None
    co.set_expected_return(db, asset, people["editor"], (TODAY + timedelta(days=10)).isoformat())
    assert row.reminder_sent_at is None and row.overdue_notified_at is None
    db.commit()
    assert co.run_reminders(db, NOW + timedelta(days=9)).reminders == 1
    db.commit()
    sent = row.reminder_sent_at
    co.set_expected_return(db, asset, people["editor"], (TODAY + timedelta(days=9)).isoformat())  # earlier: kept
    assert row.reminder_sent_at == sent


def test_a_loan_with_no_date_is_never_chased(db, make_asset, people):
    _loan(db, make_asset, people)
    assert co.run_reminders(db, NOW + timedelta(days=100)) == co.ReminderResult(0, 0)


def test_the_cli_job_runs_the_reminders(app, db, make_asset, people, capsys):
    from app import cli

    _loan(db, make_asset, people, expected=TODAY)  # due today: inside the window whatever the clock says
    assert cli.run_loan_reminders(app) == 0
    assert "loan-reminders: ok" in capsys.readouterr().out


# ------------------------------------------------------------------ the overdue list
def test_the_listing_separates_overdue_from_due_soon(db, make_asset, people):
    _loan(db, make_asset, people, expected=TODAY - timedelta(days=0), name="Today")
    asset = make_asset(name="Late")
    bob = _user(db, "bob@example.test")
    co.check_out(db, asset, bob, people["editor"], {"checked_out_on": "2026-12-01", "expected_return_on": "2026-12-05"}, NOW)
    _loan(db, make_asset, people, expected=TODAY + timedelta(days=30), name="Far")
    db.commit()
    result = co.listing(db, "overdue", today=TODAY)
    assert [r.asset.name for r in result.rows] == ["Late"] and result.overdue_count == 1
    assert co.days_overdue(result.rows[0], TODAY) == 6
    soon = co.listing(db, "due_soon", today=TODAY)
    assert [r.asset.name for r in soon.rows] == ["Today"] and soon.due_soon_count == 1


def test_the_report_has_overdue_and_due_soon_tabs_with_days_overdue(client, db, make_asset, people):
    asset = make_asset(name="Late laptop")
    past = (date.today() - timedelta(days=4)).isoformat()
    co.check_out(db, asset, people["alice"], people["editor"], {"checked_out_on": (date.today() - timedelta(days=9)).isoformat(),
                                                                 "expected_return_on": past})
    db.commit()
    _sign_in(client, people["viewer"])
    body = client.get("/reports/checkouts?state=overdue").text
    assert "Overdue (1)" in body and "Due soon (0)" in body and "4 days overdue" in body and "Late laptop" in body
    assert "expected_return_date,days_overdue,return_condition" in client.get("/reports/checkouts.csv").text.splitlines()[0]
    assert client.get("/reports/checkouts?state=due_soon").text.count("Late laptop") == 0


# ------------------------------------------------------------------ condition on return
def test_the_return_records_the_condition(db, make_asset, people):
    asset, row = _loan(db, make_asset, people)
    with pytest.raises(co.CheckoutError, match="condition"):
        co.record_return(db, asset, people["editor"], {"return_condition": "shiny"}, NOW)
    co.record_return(db, asset, people["editor"], {"return_condition": "damaged"}, NOW)
    assert row.return_condition == "damaged"
    other, row2 = _loan(db, make_asset, people, name="Phone")
    co.record_return(db, other, people["editor"], {}, NOW)
    assert row2.return_condition is None  # optional


def test_a_damaged_return_offers_a_repair_link_only_while_the_module_is_on(client, db, make_asset, people):
    from app.platform.services import modules

    asset, _ = _loan(db, make_asset, people)
    _sign_in(client, people["editor"])
    client.post(f"/assets/{asset.id}/return", data={"csrf_token": client.csrf_token, "return_condition": "damaged"})
    body = client.get(f"/assets/{asset.id}?tab=checkout").text
    assert "Damaged" in body and f"/assets/{asset.id}/repairs/new?condition=damaged" in body
    assert db.get(type(asset), asset.id).lifecycle_stage == "in_use"  # a link, never an automatic change
    modules.save(db, {"repairs": False}, "tests")
    db.commit()
    assert "repairs/new" not in client.get(f"/assets/{asset.id}?tab=checkout").text


def test_a_good_return_offers_no_link(client, db, make_asset, people):
    asset, _ = _loan(db, make_asset, people)
    _sign_in(client, people["editor"])
    client.post(f"/assets/{asset.id}/return", data={"csrf_token": client.csrf_token, "return_condition": "good"})
    body = client.get(f"/assets/{asset.id}?tab=checkout").text
    assert "Good" in body and "repairs/new" not in body


def test_the_admin_page_has_the_reminder_days(client, db, people):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    _sign_in(client, admin)
    _loan_input(client.get("/admin/checkout/edit").text, "/admin/checkout", "reminder_days", "number",
                "Days before the return date to send the reminder")
    client.post("/admin/checkout", data={"csrf_token": client.csrf_token, "terms": "", "reminder_days": "5"})
    assert co.reminder_days(db) == 5
    bad = client.post("/admin/checkout", data={"csrf_token": client.csrf_token, "terms": "", "reminder_days": "99"})
    assert bad.status_code == 200 and "whole number" in bad.text


def test_the_check_out_form_asks_for_the_date_and_a_loan_row_is_stored(client, db, make_asset, people):
    asset = make_asset(name="Laptop")
    _sign_in(client, people["editor"])
    body = client.get(f"/assets/{asset.id}?tab=checkout").text
    _loan_input(body, f"/assets/{asset.id}/checkout", "expected_return_on", "date", "Expected return date")
    far = (date.today() + timedelta(days=10)).isoformat()
    client.post(f"/assets/{asset.id}/checkout", data={"csrf_token": client.csrf_token, "user_id": people["alice"].id,
                                                      "expected_return_on": far})
    assert db.query(AssetCheckout).one().expected_return_date.isoformat() == far
