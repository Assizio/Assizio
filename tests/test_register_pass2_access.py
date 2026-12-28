"""Synthetic register permission checks for #773, #774 and #775.

Core's tests. Those that need ee/ are in ee/tests/test_register_pass2_access.py.
"""

from lxml.html import document_fromstring

from app import constants
from app.models import AssetLink, AuditEvent, CustomField, Location, User
from app.platform.services import audit
from app.register.services import asset_merge, tags
from tests import paid_rows
from tests.test_custom_role_routes import _form, _person  # noqa: F401
from tests.test_side_panels_pages import _client, _user  # noqa: F401


def test_history_checks_current_access_before_paging(app, db, make_asset, admin_client, monkeypatch):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    reader = _user(db, "viewer")
    subject, visible, hidden, duplicate = [make_asset() for _ in range(4)]
    tag = tags.create_tag(db, "Allowed", admin.email)
    for asset in (subject, visible):
        assert not tags.apply_form_tags(db, asset, tag.name)
    paid_rows.set_limits(db, [tag.id], admin.email, user=reader)
    audit.record(db, admin.email, "link_delete", "asset", subject.id, "Legacy reference")
    db.commit()
    url = f"/assets/{subject.id}"
    for target in (visible, hidden):
        result = admin_client.post(url + "/links", data={
            "csrf_token": admin_client.csrf_token, "to_asset_id": target.id,
            "relation": next(iter(constants.LINK_RELATIONS)),
        })
        assert result.status_code == 303
    link = db.query(AssetLink).filter_by(to_asset_id=hidden.id).one()
    assert admin_client.post(f"{url}/links/{link.id}/delete",
                             data={"csrf_token": admin_client.csrf_token}).status_code == 303
    original = hidden.asset_tag
    hidden.asset_tag = "Renamed"
    db.commit()
    asset_merge.merge(db, duplicate, subject, admin, reason="Duplicate evidence")
    history = url + "?tab=history"
    before = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=subject.id).all()
    stored = [(event.summary, event.changes) for event in before]
    full = admin_client.get(history).text
    for value in (original, duplicate.asset_tag, "Legacy reference", "Duplicate evidence"):
        assert value in full
    limited = _client(app, reader)
    page = limited.get(history)
    assert page.status_code == 200 and visible.asset_tag in page.text
    for value in (original, duplicate.asset_tag, "Legacy reference", "Duplicate evidence"):
        assert value not in page.text
    monkeypatch.setattr("app.register.routes.assets.MAX_HISTORY_EVENTS", 1)
    assert visible.asset_tag in limited.get(history).text
    db.expire_all()
    assert [(event.summary, event.changes) for event in before] == stored


def test_asset_people_grant(app, db, make_asset):
    editor = _person(db, {"areas": {"assets": "edit"}})
    full = _person(db, {"areas": {"assets": "edit", "people": "view"}}, "full@example.test")
    person = _user(db, "viewer")
    db.add(CustomField(key="manager", label="Approver", type="person"))
    asset = make_asset(owner_id=person.id, assigned_user_id=person.id, custodian_id=person.id,
                       attributes={"custom": {"manager": person.id}})
    restricted, allowed = _client(app, editor), _client(app, full)
    path = f"/assets/{asset.id}/edit"
    fields = ("owner_id", "custodian_id", "assigned_user_id", "custom_manager")
    for url in ("/assets/new", path):
        page = restricted.get(url)
        assert page.status_code == 200 and person.display_name not in page.text
        assert 'id="quick-person"' not in page.text
        assert all(f'name="{key}"' not in page.text for key in fields)
        control = allowed.get(url)
        assert control.status_code == 200 and person.display_name in control.text
        assert all(f'name="{key}"' in control.text for key in fields)
    revision, = document_fromstring(page.text).xpath("//input[@name='revision']/@value")
    data = dict(_form("/assets/new", 8), revision=revision, csrf_token=restricted.csrf_token)
    for key in fields:
        for value in ("", full.id):
            assert restricted.post(path, data={**data, key: value}).status_code == 403
    assert restricted.post("/assets/new", data={**data, "owner_id": full.id}).status_code == 403
    error = restricted.post(path, data={**data, "name": ""})
    assert person.display_name not in error.text and 'name="owner_id"' not in error.text
    assert restricted.post(path, data=data).status_code == 303
    db.refresh(asset)
    assert asset.name == data["name"]
    assert (asset.owner_id, asset.assigned_user_id, asset.custodian_id) == (person.id,) * 3
    assert asset.attributes["custom"]["manager"] == person.id
    revision, = document_fromstring(allowed.get(path).text).xpath("//input[@name='revision']/@value")
    assert allowed.post(path, data={**data, "revision": revision, "csrf_token": allowed.csrf_token,
                                    "owner_id": full.id}).status_code == 303
    db.refresh(asset)
    assert asset.owner_id == full.id


def test_move_people_grant(app, db, make_asset):
    editor = _person(db, {"areas": {"assets": "edit"}})
    person = _user(db, "viewer")
    place = Location(name="Workshop")
    db.add(place)
    asset = make_asset(assigned_user_id=person.id)
    path = f"/assets/{asset.id}/move"
    limited = _client(app, editor)
    page = limited.get(path)
    assert page.status_code == 200 and person.display_name not in page.text and person.email not in page.text
    assert 'name="to_user_id"' not in page.text and 'name="clear_user"' not in page.text
    data = {"to_location_id": place.id, "csrf_token": limited.csrf_token}
    for change in ({"to_user_id": editor.id}, {"clear_user": "on"}):
        refused = limited.post(path, data={**data, **change})
        assert refused.status_code == 400 and person.display_name not in refused.text
    assert limited.post(path, data=data).status_code == 303
    db.refresh(asset)
    assert asset.location_id == place.id and asset.assigned_user_id == person.id
    full = _client(app, _user(db, "editor"))
    assert person.email in full.get(path).text
    assert full.post(path, data={"csrf_token": full.csrf_token, "to_user_id": editor.id}).status_code == 303
    db.refresh(asset)
    assert asset.assigned_user_id == editor.id
