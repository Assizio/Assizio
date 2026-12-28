"""Stockrooms (3.13.0, #203): the Stockroom flag on a location and its module gate, In stock counts by category and
model, minimum levels and the Below minimum badge, who may change them, and the audit trail
(app/register/services/stockrooms.py, app/register/routes/stockrooms.py)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import Asset, AuditEvent, Location, StockLevel, User
from app.platform.services import modules
from app.register.services import stockrooms
from tests.html_query import one, text
from tests.test_confirmation_foundation import _user


def _on(db, **choice):
    chosen = {key: False for key in modules.MODULES}
    chosen.update(choice)
    modules.save(db, chosen, "tests")
    db.commit()


def _client(app, person) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{person.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.fixture()
def room(db):
    _on(db, stockrooms=True)
    location = Location(name="Comms store", is_stockroom=True)
    db.add(location)
    db.commit()
    return location


def _stock(make_asset, location, n, category="hardware", model=None, stage="in_stock"):
    return [make_asset(name=f"{category} {i}", category=category, model=model, location_id=location.id,
                       lifecycle_stage=stage) for i in range(n)]


# ------------------------------------------------------------------ counting
def test_in_stock_is_counted_by_category_and_by_model_for_a_level_that_names_one(db, room, make_asset):
    _stock(make_asset, room, 3, model="Latitude 5440")
    _stock(make_asset, room, 1, model="Latitude 7440")
    _stock(make_asset, room, 2, category="software", stage="in_stock")
    _stock(make_asset, room, 4, stage="in_use")  # in use, not in stock
    other = Location(name="Elsewhere", is_stockroom=True)
    db.add(other)
    db.commit()
    _stock(make_asset, other, 5)  # another stockroom
    stockrooms.save_level(db, "tests", room.id, "hardware", "latitude 5440 ", 4)
    stockrooms.save_level(db, "tests", room.id, "hardware", "", 5)
    db.commit()

    here = next(r for r in stockrooms.overview(db) if r.location.id == room.id)
    rows = {(r.category, r.model): r for r in here.rows}
    assert here.in_stock == 6
    assert rows[("hardware", "latitude 5440")].on_hand == 3 and rows[("hardware", "latitude 5440")].below
    assert rows[("hardware", "")].on_hand == 4 and rows[("hardware", "")].below  # 3 + 1, not the in-use ones
    assert rows[("software", "")].minimum is None and rows[("software", "")].on_hand == 2  # no level: no badge
    assert not rows[("software", "")].below


def test_a_level_met_is_not_below_and_a_location_that_is_not_a_stockroom_is_not_listed(db, room, make_asset):
    _stock(make_asset, room, 2)
    stockrooms.save_level(db, "tests", room.id, "hardware", "", 2)
    plain = Location(name="Office")
    db.add(plain)
    db.commit()
    _stock(make_asset, plain, 9)
    rooms = stockrooms.overview(db)
    assert [r.location.name for r in rooms] == ["Comms store"]
    assert rooms[0].below == []


def test_overview_reads_a_fixed_number_of_statements(app, db, room, make_asset):
    from sqlalchemy import event

    def count() -> int:
        seen: list[str] = []
        listener = lambda *a: seen.append(a[2])  # noqa: E731
        event.listen(app.state.engine, "before_cursor_execute", listener)
        try:
            stockrooms.overview(db)
        finally:
            event.remove(app.state.engine, "before_cursor_execute", listener)
        return len(seen)

    _stock(make_asset, room, 1)
    few = count()
    for i in range(3):
        extra = Location(name=f"Room {i}", is_stockroom=True)
        db.add(extra)
        db.commit()
        _stock(make_asset, extra, 2, model=f"M{i}")
        stockrooms.save_level(db, "tests", extra.id, "hardware", f"M{i}", 5)
    db.commit()
    assert count() == few


# ------------------------------------------------------------------ levels
def test_levels_are_validated_upserted_and_audited(db, room):
    level = stockrooms.save_level(db, "tests", room.id, "hardware", "  Dock   X ", "3")
    assert level.model == "Dock X" and level.minimum == 3
    again = stockrooms.save_level(db, "tests", room.id, "hardware", "dock x", 7)
    assert again.id == level.id and again.minimum == 7
    assert db.query(StockLevel).count() == 1
    for bad in ("-1", "x", "", "1.5", "100001"):
        with pytest.raises(stockrooms.StockError):
            stockrooms.save_level(db, "tests", room.id, "hardware", "", bad)
    with pytest.raises(stockrooms.StockError):
        stockrooms.save_level(db, "tests", room.id, "nonsense", "", 1)
    with pytest.raises(stockrooms.StockError):
        stockrooms.save_level(db, "tests", room.id, "hardware", "m" * 201, 1)
    plain = Location(name="Office")
    db.add(plain)
    db.commit()
    with pytest.raises(stockrooms.StockError):
        stockrooms.save_level(db, "tests", plain.id, "hardware", "", 1)
    stockrooms.remove_level(db, "tests", level.id)
    db.commit()
    actions = [e.action for e in db.query(AuditEvent).filter_by(entity_type="stock_level").order_by(AuditEvent.id)]
    assert actions == ["create", "update", "delete"]


# ------------------------------------------------------------------ the location form
def _assert_stockroom_box(page: str, action: str, checked: bool) -> None:
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@method='post' and @action=$url]", url=action), action)
    box = one(form.xpath(".//input[@name='is_stockroom']"), "stockroom checkbox")
    assert box.get("type") == "checkbox" and box.get("value") == "1"
    assert ("checked" in box.attrib) == checked
    label = one(box.xpath("ancestor::label"), "stockroom label")
    assert text(label) == "Stockroom"
    assert "for" not in label.attrib or label.get("for") == box.get("id")


def test_the_stockroom_box_shows_only_while_the_module_is_on_and_saves(app, db):
    _on(db, stockrooms=False)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    c = _client(app, admin)
    page = c.get("/locations/new").text
    assert "Stockroom" not in page
    assert not document_fromstring(page).xpath("//*[@name='is_stockroom']")
    _on(db, stockrooms=True)
    _assert_stockroom_box(c.get("/locations/new").text, "/locations/new", checked=False)
    r = c.post("/locations/new", data={"csrf_token": c.csrf_token, "name": "Spares", "is_stockroom": "1"})
    assert r.status_code == 303
    spares = db.query(Location).filter_by(name="Spares").one()
    assert spares.is_stockroom is True
    page = c.get(f"/locations/{spares.id}/edit").text
    _assert_stockroom_box(page, f"/locations/{spares.id}/edit", checked=True)
    assert "in stock here" in page
    c.post(f"/locations/{spares.id}/edit", data={"csrf_token": c.csrf_token, "name": "Spares"})
    db.refresh(spares)
    assert spares.is_stockroom is False
    # module off: a post without the box leaves the flag alone
    spares.is_stockroom = True
    db.commit()
    _on(db, stockrooms=False)
    # the flag itself keeps the module on (it holds records), so turn it off with the admin's choice
    c.post(f"/locations/{spares.id}/edit", data={"csrf_token": c.csrf_token, "name": "Spares"})
    db.refresh(spares)
    assert spares.is_stockroom is True


# ------------------------------------------------------------------ the Stock page
def test_the_stock_page_is_gated_by_the_module_and_shows_counts_and_the_badge(app, db, room, make_asset):
    _stock(make_asset, room, 1)
    stockrooms.save_level(db, "tests", room.id, "hardware", "", 3)
    db.commit()
    viewer = _user(db, "viewer@example.test", "viewer")
    c = _client(app, viewer)
    page = c.get("/stock").text
    assert "Comms store" in page and "Below minimum" in page and "2 short" in page
    assert "Set a minimum" not in page  # a viewer reads only
    link = one(document_fromstring(page).xpath("//nav[@id='panel-nav']//a[@href='/stock']"), "Stock link")
    assert text(link) == "Stock"
    _on(db, stockrooms=False)
    # a stockroom exists, so the module stays on by its records: turn it off with the admin's choice
    modules.save(db, {key: False for key in modules.MODULES}, "tests")
    db.commit()
    assert c.get("/stock").status_code == 404


def test_viewers_and_staff_cannot_change_levels_and_editors_can(app, db, room):
    viewer, staff = _user(db, "v@example.test", "viewer"), _user(db, "s@example.test", "staff")
    editor = _user(db, "e@example.test", "editor")
    form = {"location_id": str(room.id), "category": "hardware", "model": "", "minimum": "2"}
    for person in (viewer, staff):
        c = _client(app, person)
        assert c.post("/stock/levels", data={"csrf_token": c.csrf_token, **form}).status_code in (302, 303, 403)
        assert db.query(StockLevel).count() == 0
    c = _client(app, editor)
    assert c.post("/stock/levels", data={"csrf_token": c.csrf_token, **form}).status_code == 303
    level = db.query(StockLevel).one()
    assert level.minimum == 2
    assert c.post(f"/stock/levels/{level.id}/edit", data={"csrf_token": c.csrf_token, "minimum": "9"}).status_code == 303
    db.refresh(level)
    assert level.minimum == 9
    assert c.post("/stock/levels", data={"csrf_token": c.csrf_token, **form, "minimum": "-4"}).status_code == 303
    db.refresh(level)
    assert level.minimum == 9  # a refused value changes nothing
    assert c.post(f"/stock/levels/{level.id}/delete", data={"csrf_token": c.csrf_token}).status_code == 303
    assert db.query(StockLevel).count() == 0


def test_changes_need_the_csrf_token(app, db, room):
    editor = _user(db, "e2@example.test", "editor")
    c = _client(app, editor)
    r = c.post("/stock/levels", data={"location_id": str(room.id), "category": "hardware", "minimum": "1"})
    assert r.status_code in (400, 403)
    assert db.query(StockLevel).count() == 0


def test_assets_are_untouched_by_reading_the_stock_page(app, db, room, make_asset):
    (asset,) = _stock(make_asset, room, 1)
    before = (asset.lifecycle_stage, asset.location_id)
    _client(app, db.query(User).filter_by(email="admin@example.test").one()).get("/stock")
    db.refresh(asset)
    assert (asset.lifecycle_stage, asset.location_id) == before and isinstance(asset, Asset)
