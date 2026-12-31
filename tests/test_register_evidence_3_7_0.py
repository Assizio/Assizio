"""#495 Register correctness: a stale asset edit form does not pin fields a sync refreshed (CORE-002), and a finished
historical stock-take renders from the snapshot written when it was finished, which a location it names cannot be
deleted from (CORE-015)."""
from __future__ import annotations

from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from app import constants
from app.models import Asset, Location, StockTake, StockTakeResult, User, utcnow
from app.register.routes import assets as asset_routes
from app.register.services import tags
from app.reporting.routes import exports
from tests import paid_rows
from tests.asset_edit import asset_form, edit_asset
from tests.html_query import one

OLD_END, NEW_END = date(2026, 1, 1), date(2028, 6, 30)


def _f(client, **extra) -> dict:
    return {"csrf_token": client.csrf_token, **extra}


@pytest.fixture()
def world(db, make_asset):
    head = Location(name="Head office")
    store = Location(name="Store")
    db.add_all([head, store])
    db.commit()
    laptop = make_asset(name="Laptop one", location_id=head.id)
    server = make_asset(name="Server one", location_id=head.id)
    gone = make_asset(name="Printer", location_id=head.id)
    spare = make_asset(name="Spare", location_id=store.id)
    tag = tags.create_tag(db, "Servers", "tests")
    db.commit()
    tags.apply_form_tags(db, server, "Servers")
    db.commit()
    return {"head": head, "store": store, "laptop": laptop, "server": server, "gone": gone, "spare": spare, "tag": tag}


@pytest.fixture()
def clients(app, db, world):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    editor = User(email="editor@example.test", display_name="Editor", role="editor", is_active=True)
    limited = User(email="limited@example.test", display_name="Limited", role="viewer", is_active=True)
    db.add_all([editor, limited])
    db.commit()
    paid_rows.set_limits(db, [world["tag"].id], "tests", user=limited)
    db.commit()
    out = {}
    for key, person in (("admin", admin), ("editor", editor), ("limited", limited)):
        c = TestClient(app, follow_redirects=False)
        c.csrf_token = c.post(f"/test/sign-in/{person.id}").json()["csrf"]
        out[key] = c
    return out


def _refreshable(db, make_asset):
    return make_asset(name="Edited laptop", os_name="Windows 10", os_version="22H2", ip_addresses=["10.0.0.1"],
                      warranty_end=OLD_END, attributes={"field_sources": {"os_name": "intune"}})


def _stale_form(db, asset, **changes) -> dict:
    """The form as it was drawn (values plus the hidden render-time values), with the person's changes."""
    form = asset_routes._with_rendered(asset_routes._asset_to_form(asset, db))
    form.update(changes)
    return form


def _refresh(db, asset):
    """A sync and a maker lookup refresh the fields after the form was drawn."""
    asset.os_name, asset.os_version, asset.ip_addresses, asset.warranty_end = "Windows 11", "23H2", ["10.0.0.9"], NEW_END
    asset.attributes = {"field_sources": {"os_name": "intune", "warranty_end": "lenovo"}}
    db.commit()


def _post_edit(client, asset, form):
    response = edit_asset(client, f"/assets/{asset.id}/edit", data=_f(client, **form))
    assert response.status_code == 303, response.text


def test_the_edit_form_carries_the_render_time_values_in_hidden_fields(db, make_asset, clients):
    asset = _refreshable(db, make_asset)
    page = clients["editor"].get(f"/assets/{asset.id}/edit").text
    form = asset_form(page)
    for field, value in (("os_name", "Windows 10"), ("os_version", "22H2"), ("ip_addresses", "10.0.0.1"),
                         ("warranty_end", "2026-01-01"), ("warranty_start", "")):
        name = f"rendered_{field}"
        control = one(form.xpath(".//input[@name=$name]", name=name), name)
        assert control.get("type") == "hidden" and control.get("value") == value, field
    new_page = clients["editor"].get("/assets/new").text
    assert "rendered_os_name" not in new_page


def test_a_stale_form_does_not_overwrite_or_pin_a_refreshed_field(db, make_asset, clients):
    asset = _refreshable(db, make_asset)
    form = _stale_form(db, asset, name="Renamed by hand")
    _refresh(db, asset)
    _post_edit(clients["editor"], asset, form)
    db.expire_all()
    asset = db.get(Asset, asset.id)
    assert asset.name == "Renamed by hand"
    assert (asset.os_name, asset.os_version, asset.ip_addresses, asset.warranty_end) == (
        "Windows 11", "23H2", ["10.0.0.9"], NEW_END)
    assert asset.attributes["field_sources"] == {"os_name": "intune", "warranty_end": "lenovo"}


def test_a_field_the_person_really_changed_is_still_pinned(db, make_asset, clients):
    asset = _refreshable(db, make_asset)
    form = _stale_form(db, asset, os_name="Windows 10 LTSC", warranty_end="2030-02-02")
    _refresh(db, asset)
    _post_edit(clients["editor"], asset, form)
    db.expire_all()
    asset = db.get(Asset, asset.id)
    assert asset.os_name == "Windows 10 LTSC" and asset.warranty_end == date(2030, 2, 2)
    sources = asset.attributes["field_sources"]
    assert sources["os_name"] == constants.MANUAL_SOURCE and sources["warranty_end"] == constants.MANUAL_SOURCE
    assert asset.os_version == "23H2" and "os_version" not in sources  # the untouched ones are still the sync's


def test_no_render_time_value_behaves_as_before(db, make_asset, clients):
    asset = _refreshable(db, make_asset)
    form = _stale_form(db, asset, name="Renamed")
    for field in (*constants.CONNECTOR_REFRESH_FIELDS, *constants.MAKER_REFRESH_FIELDS):
        form.pop(constants.RENDERED_PREFIX + field)
    _refresh(db, asset)
    _post_edit(clients["editor"], asset, form)
    db.expire_all()
    asset = db.get(Asset, asset.id)
    assert asset.os_name == "Windows 10" and asset.attributes["field_sources"]["os_name"] == constants.MANUAL_SOURCE


def test_a_tampered_render_time_value_is_only_ever_a_reason_not_to_pin(db, make_asset, clients):
    asset = _refreshable(db, make_asset)
    form = _stale_form(db, asset, os_name="Typed by a person")
    form["rendered_os_name"] = "something else"  # differs from the posted value: the person's edit stands
    _post_edit(clients["editor"], asset, form)
    db.expire_all()
    asset = db.get(Asset, asset.id)
    assert asset.os_name == "Typed by a person" and asset.attributes["field_sources"]["os_name"] == "manual"
    # a hidden value is never written to the asset: matching the posted value keeps the stored one
    form = _stale_form(db, asset, os_version="forged")
    form["rendered_os_version"] = "forged"
    _post_edit(clients["editor"], asset, form)
    db.expire_all()
    assert db.get(Asset, asset.id).os_version == "22H2"


def test_the_hidden_values_survive_a_redraw_after_an_error(db, make_asset, clients):
    asset = _refreshable(db, make_asset)
    form = _stale_form(db, asset, name="", os_name="Typed")  # no name: the form is drawn again
    response = edit_asset(clients["editor"], f"/assets/{asset.id}/edit", data=_f(clients["editor"], **form))
    assert response.status_code == 200
    redraw = asset_form(response.text)
    original = one(redraw.xpath(".//input[@name='rendered_os_name']"), "original operating system")
    typed = one(redraw.xpath(".//input[@name='os_name']"), "edited operating system")
    assert original.get("type") == "hidden" and original.get("value") == "Windows 10"
    assert typed.get("type") == "text" and typed.get("value") == "Typed"


def test_the_csv_import_pins_a_changed_warranty_end_only(db, make_asset, settings):
    asset = make_asset(name="Warranty laptop", warranty_end=OLD_END,
                       attributes={"field_sources": {"warranty_end": "lenovo"}})
    same, _mode, errors = exports._plan_row(db, settings, 2, {"asset_tag": asset.asset_tag, "warranty_end": "2026-01-01"})
    assert errors == [] and asset_routes.asset_service.apply_asset_form(asset, same, db, settings) == []
    assert asset.attributes["field_sources"]["warranty_end"] == "lenovo"  # the file's cell is the stored value
    changed, _mode, errors = exports._plan_row(db, settings, 2, {"asset_tag": asset.asset_tag, "warranty_end": "2027-03-03"})
    assert asset_routes.asset_service.apply_asset_form(asset, changed, db, settings) == []
    assert asset.warranty_end == date(2027, 3, 3) and asset.attributes["field_sources"]["warranty_end"] == "manual"
    db.rollback()


# --------------------------------------------------------------------------- historical stock-take snapshots

def _seed_finished_snapshot(db, world) -> StockTake:
    head, laptop, server, gone, spare = world["head"], world["laptop"], world["server"], world["gone"], world["spare"]
    now = utcnow()
    st = StockTake(
        company_id=laptop.company_id, location_id=head.id, location_name=head.name, status="finished",
        started_by="editor@example.test", finished_by="editor@example.test", finished_at=now, snapshot_at=now,
    )
    db.add(st)
    db.flush()
    db.add_all([
        StockTakeResult(stock_take_id=st.id, asset_id=laptop.id, outcome="found",
                        asset_tag=laptop.asset_tag, asset_name=laptop.name, location_name=head.name,
                        seen_at=now, seen_by="editor@example.test", how="typed"),
        StockTakeResult(stock_take_id=st.id, asset_id=server.id, outcome="found",
                        asset_tag=server.asset_tag, asset_name=server.name, location_name=head.name,
                        seen_at=now, seen_by="editor@example.test", how="typed"),
        StockTakeResult(stock_take_id=st.id, asset_id=spare.id, outcome="wrong_place",
                        asset_tag=spare.asset_tag, asset_name=spare.name, location_name=world["store"].name,
                        seen_at=now, seen_by="editor@example.test", how="typed"),
        StockTakeResult(stock_take_id=st.id, asset_id=gone.id, outcome="missing",
                        asset_tag=gone.asset_tag, asset_name=gone.name, location_name=head.name),
    ])
    db.commit()
    return st


def test_historical_snapshot_renders_recorded_labels_even_after_asset_changes_or_deletion(app, db, world, clients):
    editor = clients["editor"]
    st = _seed_finished_snapshot(db, world)
    laptop, gone = world["laptop"], world["gone"]
    before = editor.get(f"/reports/historical-counts/{st.id}").text
    assert laptop.asset_tag in before and "Laptop one" in before and "Printer" in before
    db.get(Asset, laptop.id).name = "Renamed laptop"
    db.delete(db.get(Asset, gone.id))
    db.commit()
    after = editor.get(f"/reports/historical-counts/{st.id}").text
    assert "Laptop one" in after and "Renamed laptop" not in after and "Printer" in after
    assert f'href="/assets/{gone.id}"' not in after


def test_a_tag_limited_reader_sees_only_their_part_of_a_historical_snapshot(app, db, world, clients):
    admin, limited = clients["admin"], clients["limited"]
    st = _seed_finished_snapshot(db, world)
    page = limited.get(f"/reports/historical-counts/{st.id}").text
    assert world["server"].asset_tag in page and world["laptop"].asset_tag not in page
    db.delete(db.get(Asset, world["server"].id))
    db.commit()
    assert world["server"].asset_tag not in limited.get(f"/reports/historical-counts/{st.id}").text
    assert world["server"].asset_tag in admin.get(f"/reports/historical-counts/{st.id}").text


def test_a_location_a_stock_take_names_cannot_be_deleted(app, db, world, clients):
    admin = clients["admin"]
    empty = Location(name="Empty room")
    db.add(empty)
    db.commit()
    db.add(StockTake(location_id=empty.id, location_name=empty.name, status="finished", started_by="admin@example.test"))
    db.commit()
    refused = admin.post(f"/locations/{empty.id}/delete", data=_f(admin))
    assert refused.status_code == 200 and "used by a stock-take" in refused.text
    assert db.get(Location, empty.id) is not None
    free = Location(name="Unused room")
    db.add(free)
    db.commit()
    assert admin.post(f"/locations/{free.id}/delete", data=_f(admin)).status_code == 303


def test_historical_snapshot_says_when_written_at_upgrade(app, db, world, clients):
    editor = clients["editor"]
    st = _seed_finished_snapshot(db, world)
    st.snapshot_from_upgrade, st.snapshot_at = True, datetime(2026, 12, 8, 9, 30)
    db.commit()
    page = editor.get(f"/reports/historical-counts/{st.id}").text
    assert "written down on 8 Dec 2026 09:30" in page and "when the register was upgraded" in page
    st.snapshot_from_upgrade = False
    db.commit()
    assert "when the register was upgraded" not in editor.get(f"/reports/historical-counts/{st.id}").text
