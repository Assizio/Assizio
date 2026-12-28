"""Laptop check-out and return (2.10.0): the foundation rules in app/collaboration/services/checkouts.py and
app/collaboration/routes/checkouts.py (FINAL)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import migrate
from app.models import AssetCheckout, AuditEvent, CheckoutTerms, User
from app.collaboration.services import checkouts as co
from tests import paid_rows

pytestmark = pytest.mark.usefixtures("modules_on")  # 3.10.0 (#520): these pages belong to optional modules

NOW = datetime(2026, 11, 28, 15, 0, 0)
ACTOR = "admin@example.test"


def _user(db, email, role="viewer", active=True):
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=active)
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def people(db):
    return {"editor": _user(db, "ed@example.test", "editor"), "alice": _user(db, "alice@example.test"),
            "bob": _user(db, "bob@example.test"), "gone": _user(db, "gone@example.test", active=False),
            "viewer": _user(db, "viewer@example.test")}


def _sign_in(client, user, via="password"):
    client.csrf_token = client.post(f"/test/sign-in/{user.id}?via={via}").json()["csrf"]
    return client


# ------------------------------------------------------------------ check out and return
def test_check_out_rules(db, make_asset, people):
    laptop = make_asset(name="Laptop", subtype="Laptop")
    with pytest.raises(co.CheckoutError, match="Only editors"):
        co.check_out(db, laptop, people["alice"], people["viewer"], {}, NOW)
    with pytest.raises(co.CheckoutError, match="active person"):
        co.check_out(db, laptop, people["gone"], people["editor"], {}, NOW)
    with pytest.raises(co.CheckoutError, match="active person"):
        co.check_out(db, laptop, None, people["editor"], {}, NOW)
    with pytest.raises(co.CheckoutError, match="future"):
        co.check_out(db, laptop, people["alice"], people["editor"], {"checked_out_on": "2026-11-29"}, NOW)
    with pytest.raises(co.CheckoutError, match="YYYY-MM-DD"):
        co.check_out(db, laptop, people["alice"], people["editor"], {"checked_out_on": "28/11/2026"}, NOW)
    with pytest.raises(co.CheckoutError, match="at most 1000"):
        co.check_out(db, laptop, people["alice"], people["editor"], {"notes": "x" * 1001}, NOW)
    row = co.check_out(db, laptop, people["alice"], people["editor"], {"notes": " Charger  and\nbag ", "ask_acceptance": "on"}, NOW)
    db.commit()
    assert (row.checked_out_at, row.recipient_email, row.notes, row.acceptance_required) == (
        NOW, "alice@example.test", "Charger and bag", True)
    assert laptop.assigned_user_id == people["alice"].id
    with pytest.raises(co.CheckoutError, match="already checked out"):
        co.check_out(db, laptop, people["bob"], people["editor"], {}, NOW)
    old = make_asset(name="Old", lifecycle_stage="disposed")
    with pytest.raises(co.CheckoutError, match="disposed"):
        co.check_out(db, old, people["bob"], people["editor"], {}, NOW)
    backdated = co.check_out(db, make_asset(name="Phone"), people["bob"], people["editor"], {"checked_out_on": "2026-11-01"}, NOW)
    assert backdated.checked_out_at == datetime(2026, 11, 1, 12, 0)
    assert db.query(AuditEvent).filter_by(action="checkout").count() == 2


def test_a_deactivated_editor_cannot_check_out_or_return(db, make_asset, people):
    laptop = make_asset(name="Laptop")
    co.check_out(db, laptop, people["alice"], people["editor"], {}, NOW)
    people["editor"].is_active = False
    with pytest.raises(co.CheckoutError, match="Only editors"):
        co.record_return(db, laptop, people["editor"], {}, NOW)
    with pytest.raises(co.CheckoutError, match="Only editors"):
        co.check_out(db, make_asset(name="Phone"), people["alice"], people["editor"], {}, NOW)


def test_one_open_checkout_per_asset_in_the_database(db, make_asset, people):
    laptop = make_asset(name="Laptop")
    for _ in range(2):
        db.add(AssetCheckout(asset_id=laptop.id, recipient_email="a@x.test", recipient_name="A", checked_out_at=NOW,
                             checked_out_by=ACTOR, notes="", return_notes=""))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_return_rules(db, make_asset, people):
    laptop = make_asset(name="Laptop")
    with pytest.raises(co.CheckoutError, match="not checked out"):
        co.record_return(db, laptop, people["editor"], {}, NOW)
    co.check_out(db, laptop, people["alice"], people["editor"], {"checked_out_on": "2026-11-20"}, NOW)
    with pytest.raises(co.CheckoutError, match="Only editors"):
        co.record_return(db, laptop, people["alice"], {}, NOW)
    with pytest.raises(co.CheckoutError, match="before the check-out"):
        co.record_return(db, laptop, people["editor"], {"returned_on": "2026-11-19"}, NOW)
    row = co.record_return(db, laptop, people["editor"], {"returned_on": "2026-11-27", "return_notes": "Screen cracked"}, NOW)
    db.commit()
    assert (row.returned_at, row.returned_by, row.return_notes) == (datetime(2026, 11, 27, 12), "ed@example.test", "Screen cracked")
    assert laptop.assigned_user_id is None
    again = co.check_out(db, laptop, people["bob"], people["editor"], {}, NOW)
    assert again.id != row.id and [r.id for r in co.history(db, laptop.id)] == [again.id, row.id]


def test_same_day_return_and_assignment_changed_meanwhile(db, make_asset, people):
    laptop = make_asset(name="Laptop")
    co.check_out(db, laptop, people["alice"], people["editor"], {}, NOW)
    laptop.assigned_user_id = people["bob"].id  # someone reassigned it by hand in the meantime
    db.commit()
    row = co.record_return(db, laptop, people["editor"], {"returned_on": "2026-11-28"}, NOW + timedelta(hours=1))
    assert row.returned_at == NOW + timedelta(hours=1)
    assert laptop.assigned_user_id == people["bob"].id  # only the recipient is cleared
    retired = make_asset(name="Retired later")
    co.check_out(db, retired, people["alice"], people["editor"], {}, NOW)
    retired.lifecycle_stage = "retired"
    db.commit()
    assert co.record_return(db, retired, people["editor"], {}, NOW).returned_at == NOW  # still returnable


# ------------------------------------------------------------------ terms and acceptance
def test_terms_are_versioned(db):
    assert co.current_terms(db) is None and co.require_acceptance_default(db) is False
    assert co.save_settings(db, {"terms": "x" * 20_001}, ACTOR)
    assert co.save_settings(db, {"terms": "Look after it.\r\nReturn it when asked.", "acceptance_default": "on"}, ACTOR) == []
    assert co.save_settings(db, {"terms": "Look after it.\nReturn it when asked.", "acceptance_default": "on"}, ACTOR) == []
    db.commit()
    assert db.query(CheckoutTerms).count() == 1 and co.require_acceptance_default(db) is True
    assert co.save_settings(db, {"terms": "Version two."}, ACTOR) == []
    assert co.current_terms(db).text == "Version two." and db.query(CheckoutTerms).count() == 2
    assert co.save_settings(db, {"terms": ""}, ACTOR) == []
    assert co.current_terms(db) is None and db.query(CheckoutTerms).count() == 3
    assert co.save_settings(db, {"terms": "bad\x00"}, ACTOR)


def test_acceptance_rules(db, make_asset, people):
    co.save_settings(db, {"terms": "Terms v1"}, ACTOR)
    laptop = make_asset(name="Laptop")
    row = co.check_out(db, laptop, people["alice"], people["editor"], {"ask_acceptance": "on"}, NOW)
    plain = co.check_out(db, make_asset(name="Mouse"), people["alice"], people["editor"], {}, NOW)
    db.commit()
    assert [r.id for r in co.awaiting_acceptance(db, people["alice"])] == [row.id]
    assert len(co.held_by(db, people["alice"])) == 2
    with pytest.raises(co.CheckoutError, match="not checked out to you"):
        co.accept(db, row.id, people["bob"], "password", NOW)
    with pytest.raises(co.CheckoutError, match="not checked out to you"):
        co.accept(db, 99999, people["alice"], "password", NOW)
    with pytest.raises(co.CheckoutError, match="does not ask"):
        co.accept(db, plain.id, people["alice"], "password", NOW)
    with pytest.raises(co.CheckoutError, match="Sign in again"):
        co.accept(db, row.id, people["alice"], None, NOW)
    accepted = co.accept(db, row.id, people["alice"], "password", NOW)
    db.commit()
    assert (accepted.accepted_at, accepted.accepted_via, accepted.terms.text) == (NOW, "password", "Terms v1")
    with pytest.raises(co.CheckoutError, match="already accepted"):
        co.accept(db, row.id, people["alice"], "entra", NOW)
    assert co.awaiting_acceptance(db, people["alice"]) == []
    co.save_settings(db, {"terms": "Terms v2"}, ACTOR)
    db.commit()
    db.refresh(accepted)
    assert accepted.terms.text == "Terms v1"  # the acceptance keeps the version accepted


def test_acceptance_after_return_or_deactivation_is_refused(db, make_asset, people):
    laptop = make_asset(name="Laptop")
    row = co.check_out(db, laptop, people["bob"], people["editor"], {"ask_acceptance": "on"}, NOW)
    co.record_return(db, laptop, people["editor"], {}, NOW)
    with pytest.raises(co.CheckoutError, match="returned"):
        co.accept(db, row.id, people["bob"], "entra", NOW)
    other = co.check_out(db, make_asset(name="Phone"), people["bob"], people["editor"], {"ask_acceptance": "on"}, NOW)
    people["bob"].is_active = False
    with pytest.raises(co.CheckoutError):
        co.accept(db, other.id, people["bob"], "entra", NOW)


def test_acceptance_without_terms(db, make_asset, people):
    row = co.check_out(db, make_asset(name="Laptop"), people["alice"], people["editor"], {"ask_acceptance": "on"}, NOW)
    assert co.accept(db, row.id, people["alice"], "entra", NOW).terms_id is None


def test_listing(db, make_asset, people, app):
    from sqlalchemy import event

    for i in range(6):
        asset = make_asset(name=f"L{i}")
        co.check_out(db, asset, people["alice"], people["editor"], {"ask_acceptance": "on" if i % 2 else ""}, NOW)
        if i < 2:
            co.record_return(db, asset, people["editor"], {}, NOW)
    db.commit()
    statements = []
    engine = db.get_bind()
    listener = lambda *a: statements.append(a[2])  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        result = co.listing(db)
        [row.asset.name for row in result.rows]
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert (len(result.rows), result.open_count, result.returned_count, result.awaiting_count) == (6, 4, 2, 2)
    assert len(statements) <= 3, statements
    assert len(co.listing(db, "open").rows) == 4 and len(co.listing(db, "returned").rows) == 2
    assert len(co.listing(db, "awaiting").rows) == 2


# ------------------------------------------------------------------ routes
def test_routes(client, db, make_asset, people):
    laptop = make_asset(name="Laptop")
    _sign_in(client, people["viewer"])
    assert client.post(f"/assets/{laptop.id}/checkout", data={"csrf_token": client.csrf_token,
                                                              "user_id": people["alice"].id}).status_code == 403
    _sign_in(client, people["editor"])
    assert client.post(f"/assets/{laptop.id}/checkout", data={"user_id": people["alice"].id}).status_code == 403  # no CSRF
    assert client.post("/assets/99999/checkout", data={"csrf_token": client.csrf_token}).status_code == 404
    response = client.post(f"/assets/{laptop.id}/checkout", data={"csrf_token": client.csrf_token, "user_id": "abc"})
    assert response.status_code == 303 and db.query(AssetCheckout).count() == 0
    response = client.post(f"/assets/{laptop.id}/checkout", data={"csrf_token": client.csrf_token,
                                                                  "user_id": people["alice"].id, "ask_acceptance": "on"})
    assert response.status_code == 303 and response.headers["location"] == f"/assets/{laptop.id}?tab=checkout"
    row = db.query(AssetCheckout).one()

    _sign_in(client, people["bob"])
    client.post(f"/checkouts/{row.id}/accept", data={"csrf_token": client.csrf_token, "agree": "yes"})
    db.refresh(row)
    assert row.accepted_at is None
    _sign_in(client, people["alice"])  # an "entra" session needs Microsoft sign-in set up; the service test covers it
    client.post(f"/checkouts/{row.id}/accept", data={"csrf_token": client.csrf_token})  # box not ticked
    db.refresh(row)
    assert row.accepted_at is None
    response = client.post(f"/checkouts/{row.id}/accept", data={"csrf_token": client.csrf_token, "agree": "yes"})
    assert response.status_code == 303 and response.headers["location"] == "/my-assets"
    db.refresh(row)
    assert row.accepted_via == "password"
    assert client.post(f"/assets/{laptop.id}/return", data={"csrf_token": client.csrf_token}).status_code == 403
    _sign_in(client, people["editor"])
    client.post(f"/assets/{laptop.id}/return", data={"csrf_token": client.csrf_token, "return_notes": "Fine"})
    db.refresh(row)
    assert row.returned_by == "ed@example.test" and row.return_notes == "Fine"


def test_asset_page_has_the_checkout_tab(admin_client, make_asset):
    laptop = make_asset(name="Laptop")
    assert admin_client.get(f"/assets/{laptop.id}?tab=checkout").status_code == 200



def test_date_today_counts_as_now():
    assert co._parse_when(date(2026, 11, 28).isoformat(), "x", NOW) == NOW
    assert co._parse_when("", "x", NOW) == NOW


def test_lending_needs_the_people_access_the_form_asks_for(client, db, make_asset, people):
    """#854 Apply the recipient permission check when saving a loan."""
    from app.models import CustomRole, Notification

    def desk(name, **areas):
        role = CustomRole(name=name, name_key=name.lower(), permissions={"areas": areas, "actions": []})
        db.add(role)
        db.flush()
        user = User(email=f"{name.lower()}@example.test", display_name=name, role="custom", custom_role_id=role.id,
                    is_active=True)
        db.add(user)
        db.commit()
        return user

    laptop = make_asset(name="Laptop")
    _sign_in(client, desk("Blind", assets="edit"))
    answers = set()
    for person in (people["alice"], people["gone"]):  # the answer is the same whoever was named
        response = client.post(f"/assets/{laptop.id}/checkout",
                               data={"csrf_token": client.csrf_token, "user_id": str(person.id)})
        assert response.status_code == 303
        page = client.get(response.headers["location"]).text
        assert person.email not in page and person.display_name not in page
        answers.add("People access is required to check a device out." in page)
    assert answers == {True}
    db.expire_all()
    assert db.query(AssetCheckout).count() == 0 and laptop.assigned_user_id is None
    assert db.query(Notification).count() == 0 and db.query(AuditEvent).filter_by(action="checkout").count() == 0
    _sign_in(client, desk("Sighted", assets="edit", people="view"))
    client.post(f"/assets/{laptop.id}/checkout",
                data={"csrf_token": client.csrf_token, "user_id": str(people["alice"].id)})
    db.expire_all()
    assert laptop.assigned_user_id == people["alice"].id and db.query(Notification).count() == 1


def test_a_recipient_is_of_the_assets_company(db, make_asset, people):
    """#851: someone in another company is neither offered nor accepted, and is answered as no one."""
    from app.platform.services import companies

    other = paid_rows.create_company(db, "Northwind Ltd", "test")
    people["bob"].company_id = other.id
    db.commit()
    laptop = make_asset(name="Laptop")
    offered = {person.id for person in co.recipients(db, laptop)}
    assert people["alice"].id in offered and not offered & {people["bob"].id, people["gone"].id}
    with pytest.raises(co.CheckoutError, match="^Choose an active person to receive the device.$"):
        co.check_out(db, laptop, people["bob"], people["editor"], {}, NOW)
    assert db.query(AssetCheckout).count() == 0
