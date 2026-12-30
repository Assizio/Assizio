"""Moves (3.13.0, #206 Asset transfer between users and locations): with and without transit, receipt, the check-out
rule and one move in transit per asset."""
from __future__ import annotations

from datetime import datetime

import pytest
from lxml.html import document_fromstring
from sqlalchemy.exc import IntegrityError

from tests.html_query import one, text
from app.models import Asset, AssetMove, AuditEvent, Location, User
from app.collaboration.services import checkouts as co
from app.register.services import moves as mv

NOW = datetime(2026, 12, 11, 9, 0, 0)


def _user(db, email, role="viewer"):
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def world(db):
    people = {"editor": _user(db, "ed@example.test", "editor"), "alice": _user(db, "alice@example.test"),
              "bob": _user(db, "bob@example.test"), "viewer": _user(db, "viewer@example.test")}
    places = {"hq": Location(name="HQ"), "depot": Location(name="Depot")}
    db.add_all(places.values())
    db.commit()
    return people, places


def _sign_in(client, user):
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


def _move(db, asset, editor, **form):
    row = mv.move(db, asset, editor, form, NOW)
    db.commit()
    return row


# ------------------------------------------------------------------ without transit
def test_a_move_changes_location_and_person_at_once_and_copies_the_names(db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop", location_id=places["hq"].id, assigned_user_id=people["alice"].id)
    row = _move(db, asset, people["editor"], to_location_id=str(places["depot"].id), to_user_id=str(people["bob"].id),
                reason="Team change", moved_on="2026-12-10")
    assert (asset.location_id, asset.assigned_user_id) == (places["depot"].id, people["bob"].id)
    assert (row.status, row.moved_on.isoformat(), row.reason, row.stage_before) == ("done", "2026-12-10", "Team change", None)
    assert (row.from_location_name, row.to_location_name, row.from_user_name, row.to_user_name) == ("HQ", "Depot", "Alice", "Bob")
    assert asset.lifecycle_stage == "in_use"
    places["depot"].name = "Renamed"
    db.commit()
    assert row.to_location_name == "Depot"  # the row keeps the name it was made with
    assert db.query(AuditEvent).filter_by(action="move", entity_id=asset.id).count() == 1


def test_a_move_to_a_location_only_leaves_the_person(db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop", location_id=places["hq"].id, assigned_user_id=people["alice"].id)
    row = _move(db, asset, people["editor"], to_location_id=str(places["depot"].id))
    assert asset.assigned_user_id == people["alice"].id and row.from_user_id == row.to_user_id
    _move(db, asset, people["editor"], clear_user="on")
    assert asset.assigned_user_id is None


def test_a_move_needs_a_destination_a_real_change_a_valid_date_and_an_editor(db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop", location_id=places["hq"].id)
    for form, who, text in (({}, "editor", "Choose where"), ({"to_location_id": str(places["hq"].id)}, "editor", "Nothing would change"),
                            ({"to_location_id": "9999"}, "editor", "location"), ({"to_user_id": "9999"}, "editor", "person"),
                            ({"to_location_id": str(places["depot"].id), "moved_on": "2999-01-01"}, "editor", "future"),
                            ({"to_location_id": str(places["depot"].id), "moved_on": "x"}, "editor", "YYYY-MM-DD"),
                            ({"to_location_id": str(places["depot"].id), "reason": "r" * 301}, "editor", "at most"),
                            ({"to_location_id": str(places["depot"].id)}, "viewer", "Only editors")):
        with pytest.raises(mv.MoveError, match=text):
            mv.move(db, asset, people[who], form, NOW)
    assert asset.location_id == places["hq"].id and db.query(AssetMove).count() == 0
    gone = make_asset(name="Old", lifecycle_stage="disposed")
    with pytest.raises(mv.MoveError, match="disposed"):
        mv.move(db, gone, people["editor"], {"to_location_id": str(places["hq"].id)}, NOW)


def test_a_category_with_no_location_refuses_one(db, make_asset, world):
    people, places = world
    asset = make_asset(name="Licence", category="software")
    with pytest.raises(mv.MoveError, match="no location"):
        mv.move(db, asset, people["editor"], {"to_location_id": str(places["hq"].id)}, NOW)


# ------------------------------------------------------------------ the check-out rule
def test_a_checked_out_device_cannot_be_given_to_someone_else_until_returned(db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop", location_id=places["hq"].id)
    co.check_out(db, asset, people["alice"], people["editor"], {}, NOW)
    db.commit()
    with pytest.raises(mv.MoveError, match="checked out to Alice"):
        mv.move(db, asset, people["editor"], {"to_user_id": str(people["bob"].id)}, NOW)
    with pytest.raises(mv.MoveError, match="cannot be cleared"):
        mv.move(db, asset, people["editor"], {"clear_user": "on"}, NOW)
    with pytest.raises(mv.MoveError, match="checked out to Alice"):
        mv.move(db, asset, people["editor"], {"to_user_id": str(people["bob"].id), "send_in_transit": "on"}, NOW)
    assert asset.assigned_user_id == people["alice"].id
    _move(db, asset, people["editor"], to_location_id=str(places["depot"].id))  # a new place is fine
    co.record_return(db, asset, people["editor"], {}, NOW)
    db.commit()
    _move(db, asset, people["editor"], to_user_id=str(people["bob"].id))
    assert asset.assigned_user_id == people["bob"].id


def test_the_rule_is_checked_again_at_receipt(db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop", assigned_user_id=people["bob"].id)
    row = _move(db, asset, people["editor"], to_user_id=str(people["alice"].id), send_in_transit="on")
    co.check_out(db, asset, people["bob"], people["editor"], {}, NOW)  # a loan to someone else began meanwhile
    db.commit()
    with pytest.raises(mv.MoveError, match="checked out to Bob"):
        mv.confirm_receipt(db, row, people["editor"], NOW)
    assert row.status == "in_transit"


# ------------------------------------------------------------------ in transit and receipt
def test_in_transit_holds_the_change_until_receipt_and_then_restores_the_stage(db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop", location_id=places["hq"].id, assigned_user_id=people["alice"].id)
    row = _move(db, asset, people["editor"], to_location_id=str(places["depot"].id), to_user_id=str(people["bob"].id),
                send_in_transit="on", reason="Shipping")
    assert (row.status, row.stage_before, asset.lifecycle_stage) == ("in_transit", "in_use", "in_transit")
    assert (asset.location_id, asset.assigned_user_id) == (places["hq"].id, people["alice"].id)
    assert mv.in_transit(db, asset.id).id == row.id
    mv.confirm_receipt(db, row, people["editor"], NOW)
    db.commit()
    assert (row.status, row.received_by, row.received_at) == ("received", "ed@example.test", NOW)
    assert (asset.location_id, asset.assigned_user_id, asset.lifecycle_stage) == (places["depot"].id, people["bob"].id, "in_use")
    assert mv.in_transit(db, asset.id) is None
    assert db.query(AuditEvent).filter_by(action="receive", entity_id=asset.id).count() == 1


def test_only_one_move_can_be_in_transit(db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop")
    _move(db, asset, people["editor"], to_location_id=str(places["depot"].id), send_in_transit="on")
    with pytest.raises(mv.MoveError, match="already in transit"):
        mv.move(db, asset, people["editor"], {"to_location_id": str(places["hq"].id)}, NOW)
    db.add(AssetMove(asset_id=asset.id, moved_on=NOW.date(), status="in_transit"))  # and the database refuses a second
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_transit_follows_the_stage_rules(db, make_asset, world):
    people, places = world
    planned = make_asset(name="Planned", lifecycle_stage="planned")
    with pytest.raises(mv.MoveError, match="cannot go from"):
        mv.move(db, planned, people["editor"], {"to_location_id": str(places["hq"].id), "send_in_transit": "on"}, NOW)
    assert planned.lifecycle_stage == "planned" and not mv.can_transit(planned)
    # the same asset can still be moved without transit
    assert mv.move(db, planned, people["editor"], {"to_location_id": str(places["hq"].id)}, NOW).status == "done"
    ordered = make_asset(name="Ordered", lifecycle_stage="ordered")
    row = _move(db, ordered, people["editor"], to_location_id=str(places["hq"].id), send_in_transit="on")
    mv.confirm_receipt(db, row, people["editor"], NOW)
    assert ordered.lifecycle_stage == "in_stock"  # Ordered is not reachable from In transit: In stock instead


def test_receipt_is_for_an_in_transit_move_by_an_editor_or_the_receiving_person(db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop")
    done = _move(db, asset, people["editor"], to_location_id=str(places["hq"].id))
    with pytest.raises(mv.MoveError, match="not in transit"):
        mv.confirm_receipt(db, done, people["editor"], NOW)
    row = _move(db, asset, people["editor"], to_location_id=str(places["depot"].id), to_user_id=str(people["bob"].id), send_in_transit="on")
    with pytest.raises(mv.MoveError, match="Only an editor"):
        mv.confirm_receipt(db, row, people["viewer"], NOW)
    with pytest.raises(mv.MoveError, match="Only an editor"):
        mv.confirm_receipt(db, row, people["alice"], NOW)
    assert row.status == "in_transit"
    mv.confirm_receipt(db, row, people["bob"], NOW)  # the person it is going to
    assert row.status == "received" and row.received_by == "bob@example.test"
    with pytest.raises(mv.MoveError, match="not in transit"):
        mv.confirm_receipt(db, row, people["editor"], NOW)


# ------------------------------------------------------------------ the pages
def test_the_move_page_card_and_receipt_through_the_site(client, db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop", location_id=places["hq"].id)
    _sign_in(client, people["editor"])
    form = client.get(f"/assets/{asset.id}/move")
    assert form.status_code == 200 and "Send in transit" in form.text and "Depot" in form.text
    bad = client.post(f"/assets/{asset.id}/move", data={"csrf_token": client.csrf_token})
    assert bad.status_code == 400 and "Choose where" in bad.text
    ok = client.post(f"/assets/{asset.id}/move", data={"csrf_token": client.csrf_token, "to_location_id": places["depot"].id,
                                                       "send_in_transit": "on", "reason": "Courier"})
    assert ok.status_code == 303
    card = client.get(f"/assets/{asset.id}").text
    row = db.query(AssetMove).one()
    moves = one(document_fromstring(card).xpath("//*[@id='moves']"), "moves card")
    assert any(text(value) == "HQ to Depot" for value in moves.iter("dd"))
    form = one(moves.xpath(".//form[@method='post' and @action=$url]", url=f"/moves/{row.id}/receive"),
               "receive move")
    assert text(one(form.xpath(".//button[@type='submit']"), "receipt button")) == "Confirm receipt"
    assert client.get(f"/assets/{asset.id}/move").status_code == 303  # already in transit
    listing = client.get("/moves?state=transit").text
    assert "Laptop" in listing and "In transit (1)" in listing
    _sign_in(client, people["viewer"])
    viewer_card = client.get(f"/assets/{asset.id}").text
    assert "Confirm receipt" not in viewer_card
    assert not document_fromstring(viewer_card).xpath("//*[@action=$url or @formaction=$url]",
                                                       url=f"/moves/{row.id}/receive")
    client.post(f"/moves/{row.id}/receive", data={"csrf_token": client.csrf_token})
    db.expire_all()
    assert db.get(AssetMove, row.id).status == "in_transit"
    _sign_in(client, people["editor"])
    assert client.post(f"/moves/{row.id}/receive", data={"csrf_token": client.csrf_token}).status_code == 303
    db.expire_all()
    assert db.get(AssetMove, row.id).status == "received" and db.get(Asset, asset.id).location_id == places["depot"].id
    assert "Laptop" not in client.get("/moves?state=transit").text
    assert "Received" in client.get(f"/assets/{asset.id}").text


def test_a_viewer_cannot_move_and_sees_the_history(client, db, make_asset, world):
    people, places = world
    asset = make_asset(name="Laptop")
    _move(db, asset, people["editor"], to_location_id=str(places["depot"].id))
    _sign_in(client, people["viewer"])
    assert client.get(f"/assets/{asset.id}/move").status_code == 403
    assert client.post(f"/assets/{asset.id}/move", data={"csrf_token": client.csrf_token, "to_location_id": places["hq"].id}).status_code == 403
    card = client.get(f"/assets/{asset.id}").text
    assert "None to Depot" in card and "Move this asset" not in card
    assert client.get("/moves").status_code == 200


def test_my_items_receipt_is_private_and_cannot_be_replayed(db, make_asset, client, world):
    from app.models import Notification
    people, places = world
    target = _user(db, "destination@example.test", "staff")
    other = _user(db, "other@example.test", "staff")
    asset = make_asset(name="Parcel")
    move = _move(db, asset, people["editor"], to_user_id=str(target.id), send_in_transit="on")
    path = f"/moves/{move.id}/receive"
    assert db.query(Notification).filter_by(user_id=target.id, event="in_transit").count() == 1
    _sign_in(client, other)
    assert path not in client.get("/my-assets").text
    client.post(path, data={"csrf_token": client.csrf_token})
    _sign_in(client, target)
    assert path in client.get("/my-assets").text
    for _ in range(2):
        assert client.post(path, data={"csrf_token": client.csrf_token}).headers["location"] == "/my-assets"
    assert path not in client.get("/my-assets").text
    db.expire_all()
    assert asset.assigned_user_id == target.id and move.status == "received"
    assert db.query(AuditEvent).filter_by(action="receive").count() == 1


def test_receipt_preserves_a_later_location(db, make_asset, world):
    people, places = world
    asset = make_asset()
    move = _move(db, asset, people["editor"], to_user_id=str(people["bob"].id), send_in_transit="on")
    asset.location_id = places["hq"].id
    db.commit()
    with pytest.raises(mv.MoveError, match="changed during transit"):
        mv.confirm_receipt(db, move, people["bob"])
    assert asset.location_id == places["hq"].id and move.status == "in_transit"


@pytest.mark.usefixtures("modules_on")
def test_the_moves_list_is_phone_cards_and_the_chip_shows_only_in_transit(client, db, make_asset, world):
    """DDR-018: the asset is the title, the facts read in words, and only a move in transit has a chip."""
    people, places = world
    moving = make_asset(name="Laptop", location_id=places["hq"].id)
    done = make_asset(name="Monitor", location_id=places["hq"].id)
    _move(db, moving, people["editor"], to_location_id=str(places["depot"].id), send_in_transit="on", moved_on="2026-12-10")
    _move(db, done, people["editor"], to_location_id=str(places["depot"].id), moved_on="2026-12-09")
    _sign_in(client, people["editor"])
    doc = document_fromstring(client.get("/moves").text)
    table = one(doc.xpath("//table[contains(concat(' ', @class, ' '), ' is-cards ')]"), "move cards table")
    rows = table.xpath("./tbody/tr")
    assert len(rows) == 2 and all(len(row.xpath("./td[@data-card='title']")) == 1 for row in rows)
    by_name = {text(row.xpath("./td[@data-card='title']")[0]): row for row in rows}
    transit = next(row for name, row in by_name.items() if "Laptop" in name)
    finished = next(row for name, row in by_name.items() if "Monitor" in name)
    assert "HQ to Depot" in text(transit.xpath("./td[@class='card-summary']")[0])
    assert "Moved 10 Dec 2026" in text(transit.xpath("./td[@class='card-summary']")[0])
    assert text(transit.xpath("./td[@class='card-chip']")[0]) == "In transit"
    assert text(finished.xpath("./td[@class='card-chip']")[0]) == ""


def test_in_transit_move_recovery_when_recipient_deactivated_or_location_deleted(client, db, make_asset, world):
    """#1069 / RC-18: Editors/Admins can cancel or reassign receipt when recipient is deactivated or location deleted."""
    from app.models import AuditEvent, Location

    people, places = world
    # 1. Recipient deactivated -> Editor cancels in-transit move cleanly via HTTP POST
    asset1 = make_asset(name="Transit Laptop 1", location_id=places["hq"].id, lifecycle_stage="in_use")
    m1 = _move(db, asset1, people["editor"], to_user_id=str(people["bob"].id), send_in_transit="on")
    people["bob"].is_active = False
    db.commit()

    # Viewer cannot cancel
    _sign_in(client, people["viewer"])
    assert client.post(f"/moves/{m1.id}/cancel", data={"csrf_token": client.csrf_token}).status_code == 403

    # Editor sees recovery controls on asset page and cancels cleanly
    _sign_in(client, people["editor"])
    page = client.get(f"/assets/{asset1.id}").text
    assert "no longer available" in page and f"/moves/{m1.id}/cancel" in page
    # Unicode digit / >32-bit int override IDs fail gracefully with MoveError, never 500
    for bad_id in ("²", "999999999999"):
        with pytest.raises(mv.MoveError, match="Choose an active person"):
            mv.confirm_receipt(db, m1, people["editor"], override={"to_user_id": bad_id})
        db.rollback()
        with pytest.raises(mv.MoveError, match="Choose a valid destination location"):
            mv.confirm_receipt(db, m1, people["editor"], override={"to_location_id": bad_id})
        db.rollback()
    resp = client.post(f"/moves/{m1.id}/cancel",
                       data={"csrf_token": client.csrf_token, "reason": "Recipient left"})
    assert resp.status_code == 303
    db.expire_all()
    assert db.get(type(asset1), asset1.id).lifecycle_stage == "in_use"
    assert db.get(type(asset1), asset1.id).location_id == places["hq"].id
    assert db.get(type(m1), m1.id).status == "done"
    assert mv.in_transit(db, asset1.id) is None
    assert db.query(AuditEvent).filter_by(action="move_cancel", entity_id=asset1.id).count() == 1

    # 2. Destination location deleted -> Editor completes receipt with replacement location
    temp_loc = Location(name="Temp Annex")
    db.add(temp_loc)
    db.commit()
    asset2 = make_asset(name="Transit Laptop 2", location_id=places["hq"].id, lifecycle_stage="in_stock")
    m2 = _move(db, asset2, people["editor"], to_location_id=str(temp_loc.id), send_in_transit="on")
    db.delete(temp_loc)
    db.commit()

    page2 = client.get(f"/assets/{asset2.id}").text
    assert "destination location has been deleted" in page2.lower()
    resp2 = client.post(
        f"/moves/{m2.id}/receive",
        data={"csrf_token": client.csrf_token, "to_location_id": str(places["depot"].id)},
    )
    assert resp2.status_code == 303
    db.expire_all()
    a2 = db.get(type(asset2), asset2.id)
    assert a2.lifecycle_stage == "in_stock" and a2.location_id == places["depot"].id
    assert db.get(type(m2), m2.id).status == "received"
