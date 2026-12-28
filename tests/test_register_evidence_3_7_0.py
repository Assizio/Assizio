"""#495 Register correctness: a stale asset edit form does not pin fields a sync refreshed (CORE-002), and a finished
stock-take renders from the snapshot written when it was finished, which a location it names cannot be deleted from
(CORE-015). The upgrade writes a snapshot for stock-takes finished earlier (migration 0053)."""
from __future__ import annotations

from datetime import date, datetime

import pytest
from alembic import command
from sqlalchemy import text

from app import constants, migrate
from app.models import Asset, AuditEvent, Location, StockTake, StockTakeItem, StockTakeResult
from app.register.routes import assets as asset_routes
from app.reporting.routes import exports
from tests.asset_edit import asset_form, edit_asset
from tests.html_query import one
from tests.test_stocktake_pages import _f, _no_inline, _seen, _start, app, clients, world  # noqa: F401

pytestmark = pytest.mark.usefixtures("modules_on")  # 3.10.0 (#520): stock-takes are an optional module

OLD_END, NEW_END = date(2026, 1, 1), date(2028, 6, 30)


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


# --------------------------------------------------------------------------- finished stock-takes

def _finish(client, st):
    assert client.post(f"/stock-takes/{st}/finish", data=_f(client, confirm="1")).status_code == 303


def test_finishing_writes_every_outcome_and_the_page_renders_from_it(app, db, world, clients):
    editor = clients["editor"]
    head, laptop, spare, gone = world["head"], world["laptop"], world["spare"], world["gone"]
    st = _start(editor, head.id)
    _seen(editor, st, laptop.asset_tag)
    _seen(editor, st, spare.asset_tag)
    _finish(editor, st)
    db.expire_all()
    take = db.get(StockTake, st)
    assert take.snapshot_at is not None and take.snapshot_from_upgrade is False
    rows = {r.asset_tag: r for r in db.query(StockTakeResult).filter_by(stock_take_id=st)}
    assert rows[laptop.asset_tag].outcome == "found" and rows[laptop.asset_tag].location_name == "Head office"
    assert rows[spare.asset_tag].outcome == "wrong_place" and rows[spare.asset_tag].location_name == "Store"
    assert rows[gone.asset_tag].outcome == "missing" and rows[gone.asset_tag].asset_name == "Printer"
    before = editor.get(f"/stock-takes/{st}/results").text
    assert "Found (1)" in before and "Wrong place (1)" in before and "Missing (3)" in before
    csv_before = editor.get(f"/stock-takes/{st}/results.csv").text
    # later, the register changes under the finished stock-take
    db.get(Asset, laptop.id).name = "Renamed laptop"
    db.get(Asset, laptop.id).location_id = world["store"].id
    db.get(Asset, gone.id).lifecycle_stage = "retired"
    db.get(Asset, world["server"].id).location_id = world["store"].id
    db.get(Location, head.id).name = "Renamed office"
    db.commit()
    after = editor.get(f"/stock-takes/{st}/results").text
    assert "Found (1)" in after and "Wrong place (1)" in after and "Missing (3)" in after
    assert "Laptop one" in after and "Renamed laptop" not in after and "Printer" in after
    assert editor.get(f"/stock-takes/{st}/results.csv").text == csv_before
    _no_inline(after)


def test_a_deleted_asset_still_appears_in_a_finished_stock_take(app, db, world, clients):
    editor = clients["editor"]
    st = _start(editor, world["head"].id)
    _seen(editor, st, world["laptop"].asset_tag)
    _finish(editor, st)
    tag, gone_tag = world["laptop"].asset_tag, world["gone"].asset_tag
    db.query(StockTakeItem).filter_by(stock_take_id=st).delete()  # (the item row is not what the page reads)
    db.delete(db.get(Asset, world["laptop"].id))
    db.delete(db.get(Asset, world["gone"].id))
    db.commit()
    page = editor.get(f"/stock-takes/{st}/results").text
    assert tag in page and "Laptop one" in page and gone_tag in page and "Found (1)" in page and "Missing (3)" in page
    assert f'href="/assets/{world["laptop"].id}"' not in page  # no link to a record that is gone
    assert tag in editor.get(f"/stock-takes/{st}/results.csv").text


def test_an_asset_seen_then_deleted_before_finishing_is_kept_as_removed(app, db, world, clients):
    editor = clients["editor"]
    st = _start(editor, world["head"].id)
    _seen(editor, st, world["laptop"].asset_tag)
    tag = world["laptop"].asset_tag
    db.delete(db.get(Asset, world["laptop"].id))
    db.commit()
    _finish(editor, st)
    page = editor.get(f"/stock-takes/{st}/results").text
    assert "Seen, asset since removed (1)" in page and tag in page


def test_actions_on_a_finished_stock_take_use_the_snapshot_and_check_the_asset_now(app, db, world, clients):
    editor = clients["editor"]
    head, spare, gone, server = world["head"], world["spare"], world["gone"], world["server"]
    st = _start(editor, head.id)
    _seen(editor, st, spare.asset_tag)
    _finish(editor, st)
    db.get(Asset, server.id).location_id = world["store"].id  # moved elsewhere after the stock-take
    db.get(Asset, gone.id).lifecycle_stage = "retired"
    db.commit()
    editor.post(f"/stock-takes/{st}/missing", data=_f(editor, ids=[str(server.id), str(gone.id), str(world["laptop"].id)]))
    db.get(Asset, spare.id).location_id = head.id  # someone already put it right
    db.commit()
    editor.post(f"/stock-takes/{st}/move", data=_f(editor, ids=[str(spare.id)]))
    db.expire_all()
    assert db.query(AuditEvent).filter_by(entity_type="asset", entity_id=spare.id).filter(
        AuditEvent.summary.like("Moved to%")).count() == 0
    assert db.get(Asset, server.id).missing_since is None and db.get(Asset, gone.id).missing_since is None
    assert db.get(Asset, world["laptop"].id).missing_since is not None
    assert db.get(Asset, spare.id).location_id == head.id


def test_a_tag_limited_reader_sees_only_their_part_of_a_finished_stock_take(app, db, world, clients):
    admin, limited = clients["admin"], clients["limited"]
    st = _start(admin, world["head"].id)
    _seen(admin, st, world["server"].asset_tag)
    _seen(admin, st, world["laptop"].asset_tag)
    _finish(admin, st)
    page = limited.get(f"/stock-takes/{st}/results").text
    assert world["server"].asset_tag in page and world["laptop"].asset_tag not in page and "Found (1)" in page
    csv_text = limited.get(f"/stock-takes/{st}/results.csv").text
    assert world["server"].asset_tag in csv_text and world["laptop"].asset_tag not in csv_text
    db.delete(db.get(Asset, world["server"].id))
    db.commit()
    assert "Found (0)" in limited.get(f"/stock-takes/{st}/results").text  # a deleted asset cannot be placed in the limit
    assert "Found (2)" in admin.get(f"/stock-takes/{st}/results").text


def test_a_location_a_stock_take_names_cannot_be_deleted(app, db, world, clients):
    admin = clients["admin"]
    empty = Location(name="Empty room")
    db.add(empty)
    db.commit()
    _start(admin, empty.id)
    refused = admin.post(f"/locations/{empty.id}/delete", data=_f(admin))
    assert refused.status_code == 200 and "used by a stock-take" in refused.text
    assert db.get(Location, empty.id) is not None
    free = Location(name="Unused room")
    db.add(free)
    db.commit()
    assert admin.post(f"/locations/{free.id}/delete", data=_f(admin)).status_code == 303




def test_the_results_page_says_when_a_snapshot_was_taken_at_the_upgrade(app, db, world, clients):
    editor = clients["editor"]
    st = _start(editor, world["head"].id)
    _finish(editor, st)
    db.expire_all()
    take = db.get(StockTake, st)
    take.snapshot_from_upgrade, take.snapshot_at = True, datetime(2026, 12, 8, 9, 30)
    db.commit()
    page = editor.get(f"/stock-takes/{st}/results").text
    assert "written down on 08 Dec 2026 09:30, when the register was upgraded" in page
    take.snapshot_from_upgrade = False
    db.commit()
    assert "when the register was upgraded" not in editor.get(f"/stock-takes/{st}/results").text
