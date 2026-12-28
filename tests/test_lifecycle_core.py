"""3.13.0 (#201 End-to-end lifecycle workflows): the stage history on every write path, the allowed transitions on the
form, the bulk change and the API, a connector sync that is not held to them, time in stage, the asset page and the
report columns; and Receive (#194)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import Asset, AssetStageChange, AuditEvent, Integration, User, issue_token, utcnow
from app.register.services import disposal, lifecycle
from tests.asset_edit import asset_form, edit_asset
from tests.html_query import one

ASSET = {"name": "API laptop", "category": "hardware", "classification": "Internal", "serial_number": "SN-LC-1"}


def _signed_in(client, db, email: str, role: str):
    user = User(email=email, display_name=email.split("@")[0], role=role, is_active=True)
    db.add(user)
    db.commit()
    r = client.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    client.csrf_token = r.json()["csrf"]
    return client


@pytest.fixture()
def editor_client(client, db):
    return _signed_in(client, db, "editor@example.test", "editor")


@pytest.fixture()
def viewer_client(client, db):
    return _signed_in(client, db, "viewer@example.test", "viewer")


def _rows(db, asset_id):
    db.expire_all()
    return list(db.query(AssetStageChange).filter_by(asset_id=asset_id).order_by(AssetStageChange.id))


def _edit_form(db, asset, **over):
    from app.register.routes.assets import _asset_to_form

    form = _asset_to_form(asset, db)
    form.update(over)
    return form


def _post_edit(client, db, asset, **over):
    form = _edit_form(db, asset, **over)
    form["csrf_token"] = client.csrf_token
    return edit_asset(client, f"/assets/{asset.id}/edit", data=form)


# ---------------------------------------------------------------------------------------------- history
def test_a_new_asset_gets_a_first_history_row_with_who(admin_client, db):
    r = admin_client.post("/assets/new", data={"csrf_token": admin_client.csrf_token, "name": "Fresh", "category": "hardware",
                                               "lifecycle_stage": "planned", "currency": "GBP"})
    assert r.status_code == 303
    asset = db.query(Asset).filter_by(name="Fresh").one()
    rows = _rows(db, asset.id)
    assert [(x.from_stage, x.to_stage, x.changed_by) for x in rows] == [(None, "planned", "admin@example.test")]
    assert asset.stage_changed_at is not None


def test_the_edit_form_records_the_change_its_reason_and_who(admin_client, db, make_asset):
    asset = make_asset(name="Laptop", lifecycle_stage="in_use")
    r = _post_edit(admin_client, db, asset, lifecycle_stage="in_stock", stage_reason="Handed back by the leaver")
    assert r.status_code == 303
    last = _rows(db, asset.id)[-1]
    assert (last.from_stage, last.to_stage, last.reason, last.changed_by) == (
        "in_use", "in_stock", "Handed back by the leaver", "admin@example.test")


def test_saving_without_a_stage_change_writes_no_row(admin_client, db, make_asset):
    asset = make_asset(name="Laptop", lifecycle_stage="in_use")
    before = len(_rows(db, asset.id))
    assert _post_edit(admin_client, db, asset, stage_reason="ignored", notes="x").status_code == 303
    assert len(_rows(db, asset.id)) == before


def test_a_reason_over_300_characters_is_refused_on_the_field(admin_client, db, make_asset):
    asset = make_asset(name="Laptop", lifecycle_stage="in_use")
    r = _post_edit(admin_client, db, asset, lifecycle_stage="in_stock", stage_reason="x" * 301)
    assert r.status_code == 200 and "at most 300 characters" in r.text
    db.expire_all()
    assert db.get(Asset, asset.id).lifecycle_stage == "in_use"


# ---------------------------------------------------------------------------------------------- transitions
def test_the_form_refuses_a_move_the_map_does_not_allow(admin_client, db, make_asset):
    asset = make_asset(name="Laptop", lifecycle_stage="planned")
    r = _post_edit(admin_client, db, asset, lifecycle_stage="pending_disposal")
    assert r.status_code == 200 and "cannot go from Planned to Pending disposal" in r.text
    db.expire_all()
    assert db.get(Asset, asset.id).lifecycle_stage == "planned"


def test_the_stage_select_offers_only_the_allowed_stages_and_the_current_one(admin_client, make_asset):
    asset = make_asset(name="Laptop", lifecycle_stage="planned")
    html = admin_client.get(f"/assets/{asset.id}/edit").text
    form = asset_form(html)
    stages = one(form.xpath(".//select[@id='lifecycle_stage' and @name='lifecycle_stage']"), "edit stage")
    values = [option.attrib["value"] for option in stages.iter("option")]
    assert "planned" in values and "ordered" in values
    assert "pending_disposal" not in values and "disposed" not in values
    assert one(stages.xpath(".//option[@selected]"), "current stage").get("value") == "planned"
    one(form.xpath(".//input[@name='stage_reason' and @type='text']"), "stage reason")
    new_html = admin_client.get("/assets/new").text
    new_form = asset_form(new_html)
    new_stages = one(new_form.xpath(".//select[@id='lifecycle_stage' and @name='lifecycle_stage']"), "new stage")
    assert "disposed" in new_stages.xpath(".//option/@value")
    assert not new_form.getroottree().xpath("//*[@name='stage_reason']")


def test_the_api_refuses_a_move_the_map_does_not_allow_and_records_the_token(client, db):
    creator = db.query(User).filter_by(email="admin@example.test").one()
    _row, token = issue_token(db, "Writer", creator, ("read", "assets:create", "assets:update", "assets:retire"))
    db.commit()
    headers = {"Authorization": f"Bearer {token}"}
    result = client.post("/api/v1/assets", json={**ASSET, "lifecycle_stage": "planned"}, headers=headers)
    made = result.json()
    headers["If-Match"] = result.headers["ETag"]
    bad = client.patch(f"/api/v1/assets/{made['id']}", json={"lifecycle_stage": "pending_disposal"}, headers=headers)
    assert bad.status_code == 400 and "cannot go from Planned" in bad.text
    ok = client.patch(f"/api/v1/assets/{made['id']}", json={"lifecycle_stage": "ordered", "stage_reason": "PO raised"},
                      headers=headers)
    assert ok.status_code == 200
    last = _rows(db, made["id"])[-1]
    assert (last.to_stage, last.reason) == ("ordered", "PO raised") and last.changed_by.startswith("api token Writer")
    headers["If-Match"] = ok.headers["ETag"]
    gone = client.post(f"/api/v1/assets/{made['id']}/retire", headers=headers)
    assert gone.status_code == 200 and _rows(db, made["id"])[-1].to_stage == "retired"


def test_the_retire_route_follows_the_map_too(client, db, make_asset):
    asset = make_asset(name="Done", lifecycle_stage="disposed")
    creator = db.query(User).filter_by(email="admin@example.test").one()
    _row, token = issue_token(db, "R", creator, ("read", "assets:retire"))
    db.commit()
    r = client.post(f"/api/v1/assets/{asset.id}/retire", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 400


def _bulk(client, ids, stage, reason=""):
    return client.post("/bulk/stage", data={"csrf_token": client.csrf_token, "ids": [str(i) for i in ids], "kind": "asset",
                                            "query": "", "bulk_stage": stage, "stage_reason": reason})


def test_the_bulk_change_moves_what_the_map_allows_and_names_the_rest(admin_client, db, make_asset):
    ok = make_asset(name="A", lifecycle_stage="in_use")
    refused = make_asset(name="B", lifecycle_stage="planned")
    r = _bulk(admin_client, [ok.id, refused.id], "pending_disposal", "Clear-out")
    assert r.status_code == 303
    db.expire_all()
    assert db.get(Asset, ok.id).lifecycle_stage == "pending_disposal"
    assert db.get(Asset, refused.id).lifecycle_stage == "planned"
    last = _rows(db, ok.id)[-1]
    assert (last.reason, last.changed_by) == ("Clear-out", "admin@example.test")
    assert db.query(AuditEvent).filter(AuditEvent.entity_id == ok.id, AuditEvent.summary.like("Moved%")).count() == 1


def test_the_bulk_change_is_for_editors(viewer_client, db, make_asset):
    asset = make_asset(name="A", lifecycle_stage="in_use")
    assert _bulk(viewer_client, [asset.id], "in_stock").status_code == 403
    db.expire_all()
    assert db.get(Asset, asset.id).lifecycle_stage == "in_use"


def test_the_bulk_bar_shows_the_stage_change_to_editors(editor_client, make_asset):
    make_asset(name="A")
    html = editor_client.get("/assets").text
    form = one(document_fromstring(html).xpath("//form[@id='bulk-form']"), "bulk form")
    stage = one(form.xpath(".//select[@name='bulk_stage']"), "bulk stage")
    one(form.xpath(".//label[@for=$target]", target=stage.attrib["id"]), "bulk stage label")
    one(form.xpath(".//button[@type='submit' and @formmethod='post' and @formaction='/bulk/stage']"),
        "bulk stage submission")


# ---------------------------------------------------------------------------------------------- connectors
def test_a_connector_sync_is_not_held_to_the_map_and_names_the_connector(db, make_asset):
    asset = make_asset(name="Binned", lifecycle_stage="disposed")
    lifecycle.set_actor(db, "connector:intune")
    asset.lifecycle_stage = "in_use"  # what a sync that still sees the device does
    db.commit()
    last = _rows(db, asset.id)[-1]
    assert (last.from_stage, last.to_stage, last.changed_by) == ("disposed", "in_use", "connector:intune")


def test_reconcile_sets_the_connector_as_the_actor(db):
    import inspect

    from app.connectors import reconcile
    from app.connectors.services import source_presence

    assert 'set_actor(db, f"connector:{kind}")' in inspect.getsource(reconcile.run_sync)
    assert 'set_actor(db, f"connector:{kind}")' in inspect.getsource(source_presence.retire_missing_machines)


# ---------------------------------------------------------------------------------------------- time in stage
def test_days_in_stage(db, make_asset):
    asset = make_asset(name="Old", lifecycle_stage="in_use")
    asset.stage_changed_at = utcnow() - timedelta(days=12, hours=3)
    assert lifecycle.days_in_stage(asset) == 12
    asset.stage_changed_at = None
    assert lifecycle.days_in_stage(asset) is None


def test_the_asset_page_shows_time_in_stage_and_the_history(admin_client, db, make_asset):
    asset = make_asset(name="Laptop", lifecycle_stage="in_use")
    _post_edit(admin_client, db, asset, lifecycle_stage="in_stock", stage_reason="Returned")
    html = admin_client.get(f"/assets/{asset.id}").text
    assert "Stage and history" in html and "for 0 days" in html and "Returned" in html and "admin@example.test" in html


# ---------------------------------------------------------------------------------------------- receive
def _receive(client, asset, **data):
    return client.post(f"/assets/{asset.id}/receive", data={"csrf_token": client.csrf_token, **data})


def test_receive_moves_ordered_to_in_stock_with_serial_who_and_when(admin_client, db, make_asset):
    from app.models import Location

    place = Location(name="Goods in")
    db.add(place)
    db.commit()
    asset = make_asset(name="New laptop", lifecycle_stage="ordered", serial_number=None)
    r = _receive(admin_client, asset, serial_number="SN-9", location_id=str(place.id))
    assert r.status_code == 303
    db.expire_all()
    asset = db.get(Asset, asset.id)
    assert (asset.lifecycle_stage, asset.serial_number, asset.location_id) == ("in_stock", "SN-9", place.id)
    last = _rows(db, asset.id)[-1]
    assert (last.from_stage, last.to_stage, last.reason, last.changed_by) == ("ordered", "in_stock", "Received",
                                                                              "admin@example.test")
    event = db.query(AuditEvent).filter_by(entity_id=asset.id, action="receive").one()
    assert event.actor == "admin@example.test"


def test_receive_keeps_a_serial_number_that_is_already_recorded(admin_client, db, make_asset):
    asset = make_asset(name="X", lifecycle_stage="ordered", serial_number="OLD-1")
    _receive(admin_client, asset, serial_number="DIFFERENT")
    db.expire_all()
    assert db.get(Asset, asset.id).lifecycle_stage == "ordered"


def test_receive_only_applies_to_ordered_assets(editor_client, db, make_asset):
    asset = make_asset(name="X", lifecycle_stage="in_use")
    _receive(editor_client, asset)
    db.expire_all()
    assert db.get(Asset, asset.id).lifecycle_stage == "in_use"
    with pytest.raises(disposal.DisposalError):
        disposal.receive(db, "x", db.get(Asset, asset.id))


def test_receive_is_for_editors(viewer_client, make_asset):
    ordered = make_asset(name="Y", lifecycle_stage="ordered")
    assert _receive(viewer_client, ordered).status_code == 403


def test_receive_refuses_a_future_date(admin_client, db, make_asset):
    asset = make_asset(name="X", lifecycle_stage="ordered")
    _receive(admin_client, asset, received_on=(utcnow().date() + timedelta(days=3)).isoformat())
    db.expire_all()
    assert db.get(Asset, asset.id).lifecycle_stage == "ordered"


def test_the_receive_card_shows_for_ordered_assets_only(admin_client, make_asset):
    ordered = make_asset(name="Y", lifecycle_stage="ordered")
    other = make_asset(name="Z", lifecycle_stage="in_use")
    assert f"/assets/{ordered.id}/receive" in admin_client.get(f"/assets/{ordered.id}").text
    assert "/receive" not in admin_client.get(f"/assets/{other.id}").text
