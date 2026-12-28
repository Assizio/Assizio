"""#403: routes and pages that treated custom roles and tag-limited people differently from the built-in roles."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.models import CustomRole, User
from app.platform.services import permissions
from app.register.services import search_scope, tags
from tests import paid_rows


def _person(db, areas: dict, email: str = "custom.person@example.test", actions=()) -> User:
    role = CustomRole(name=f"Role {email}", name_key=f"role {email}",
                      permissions=permissions.to_json(permissions.clean({"areas": areas, "actions": list(actions)})))
    db.add(role)
    db.flush()
    user = User(email=email, display_name="Custom Person", role="custom", custom_role_id=role.id, is_active=True)
    db.add(user)
    db.commit()
    return user


def _client(app, user) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    response = c.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


def _limited(db, role: str) -> User:
    office = tags.create_tag(db, "Office", "test")
    user = User(email=f"limited.{role}@example.test", display_name=f"Limited {role}", role=role, is_active=True)
    db.add(user)
    db.flush()
    paid_rows.set_limits(db, [office.id], "test", user=user)
    db.commit()
    return user


def test_a_custom_viewer_can_export_a_selection_and_only_of_what_it_may_view(app, db, make_asset, make_contract):
    asset, contract = make_asset(name="Laptop"), make_contract(name="Support deal", kind="subscription")
    db.commit()
    viewer = _client(app, _person(db, {"assets": "view"}))
    response = viewer.post("/bulk/export", data={"csrf_token": viewer.csrf_token, "kind": "asset",
                                                 "ids": [str(asset.id)]})
    assert response.status_code == 200 and "text/csv" in response.headers["content-type"]
    assert "Laptop" in response.text
    # no view on contracts: the selection reloads empty and the person is sent back, not shown the contract
    response = viewer.post("/bulk/export", data={"csrf_token": viewer.csrf_token, "kind": "contract",
                                                 "ids": [str(contract.id)]})
    assert response.status_code == 303 and "Support deal" not in response.text
    # a role with view on contracts only may export contracts
    only = _client(app, _person(db, {"contracts": "view"}, "contracts.only@example.test"))
    response = only.post("/bulk/export", data={"csrf_token": only.csrf_token, "kind": "contract",
                                               "ids": [str(contract.id)]})
    assert response.status_code == 200 and "Support deal" in response.text


def test_a_custom_viewer_can_save_and_delete_a_personal_filter(app, db):
    viewer = _client(app, _person(db, {"assets": "view"}))
    response = viewer.post("/assets/saved-filters", data={"csrf_token": viewer.csrf_token, "name": "Mine",
                                                          "query": "q=laptop"})
    assert response.status_code == 303 and response.headers["location"].startswith("/assets?")
    page = viewer.get("/assets")
    assert page.status_code == 200 and "Mine" in page.text
    # still no way to touch the shared (Admins') filters, or to write to assets
    assert viewer.post("/assets/saved-filters/shared/1/rename",
                       data={"csrf_token": viewer.csrf_token, "name": "x"}).status_code == 403
    assert viewer.post("/bulk/tags", data={"csrf_token": viewer.csrf_token}).status_code == 403
    nothing = _client(app, _person(db, {"contracts": "view"}, "no.assets@example.test"))
    assert nothing.post("/assets/saved-filters", data={"csrf_token": nothing.csrf_token, "name": "x",
                                                       "query": "q=a"}).status_code == 403


def test_a_custom_role_with_edit_on_people_sees_the_edit_controls(app, db):
    editor = _person(db, {"people": "edit"}, "people.edit@example.test")
    viewer = _person(db, {"people": "view"}, "people.view@example.test")
    target = db.query(User).filter_by(email="admin@example.test").one()
    edit = _client(app, editor)
    assert f"/people/{target.id}/edit" in edit.get(f"/people/{target.id}").text
    assert "Add team" in edit.get("/teams").text
    view = _client(app, viewer)
    assert f"/people/{target.id}/edit" not in view.get(f"/people/{target.id}").text
    assert "Add team" not in view.get("/teams").text


def test_a_tag_limited_editor_is_not_offered_to_add_a_team(app, db):
    client = _client(app, _limited(db, "editor"))
    page = client.get("/teams")
    assert page.status_code == 200 and "Add team" not in page.text


def test_a_tag_limited_admin_is_not_shown_the_admin_only_licence_settings(app, db):
    limited = _client(app, _limited(db, "admin"))
    assert "Set up the People import" not in limited.get("/licences").text
    admin = _client(app, db.query(User).filter_by(email="admin@example.test").one())
    assert "Set up the People import" in admin.get("/licences").text


@pytest.mark.parametrize("grants,sees_more", [({"suppliers": "edit"}, True), ({"suppliers": "view"}, False)])
def test_a_custom_role_with_edit_on_suppliers_searches_the_supplier_fields_an_editor_does(app, db, grants, sees_more):
    user = _person(db, grants, "supplier@example.test")
    scope = search_scope.scope_for(user)
    expected = search_scope.SUPPLIER_FIELDS if sees_more else search_scope.SUPPLIER_FIELDS_VIEWER
    assert scope.fields("supplier") == expected
