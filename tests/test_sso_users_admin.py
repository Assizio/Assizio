"""Task S3: break-glass flag, Microsoft column and admin disconnect on the Users pages.

These tests drive the /admin/users pages with the test client and check what is
stored with the db session. The policy setup follows tests/test_sso_foundation.py:
configure() writes the settings with sso.save and refreshes the app's cached policy;
to switch password sign-in off one admin is marked break-glass first, because that
switch is refused without one.
"""
import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy.orm import Session

from app import security
from app.models import AuditEvent, User
from app.platform.services import sso
from tests.html_query import one, text

ADMIN_EMAIL = "admin@example.test"
TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-aaaaaaaaaaaa"
SECRET = "client~secret~value~0123456789"
BREAK_GLASS_HELP = "Break-glass admin (may use a password when password sign-in is off)"
POLICY = sso.SignInPolicy()  # the permissive default: Microsoft off, password sign-in on


def configure(app, db, **overrides):
    """Write the SSO settings through the service layer, then reload the app's policy.

    Mirrors the configure() helper in tests/test_sso_foundation.py; a value of None drops
    the key, which is how a checkbox reads as off (so password_sign_in=None switches it off).
    """
    form = {"tenant_id": TENANT, "client_id": CLIENT, "redirect_base": "https://assets.example.org",
            "client_secret": SECRET, "enabled": "on", "require_mfa": "on", "auto_create": "on",
            "password_sign_in": "on", "_checkboxes": "1"}
    form.update({k: v for k, v in overrides.items() if v is not None})
    for k in [k for k, v in overrides.items() if v is None]:
        form.pop(k, None)
    errors = sso.save(db, app.state.settings.encryption_key, form, ADMIN_EMAIL)
    assert errors == []
    db.commit()
    sso.refresh_policy(app, db)


def make_user(db, email, *, role="editor", active=True, password=None, department=None):
    user = User(
        email=email,
        display_name=email.split("@")[0].title(),
        role=role,
        department=department,
        is_active=active,
        password_hash=security.hash_password(password) if password else None,
    )
    db.add(user)
    db.commit()
    return user


def edit_form(admin_client, user, **changes):
    """POST the edit form as it is rendered, changing only the fields named in changes."""
    data = {
        "csrf_token": admin_client.csrf_token,
        "display_name": user.display_name,
        "department": user.department or "",
        "role": changes.get("role", user.role),
        "is_active": "on" if changes.get("is_active", user.is_active) else "",
        "is_break_glass": "on" if changes.get("is_break_glass", user.is_break_glass) else "",
    }
    return admin_client.post(f"/admin/users/{user.id}/edit", data=data)


def events_for(db, action=None, entity_id=None):
    q = db.query(AuditEvent).filter(AuditEvent.entity_type == "user")
    if action:
        q = q.filter(AuditEvent.action == action)
    if entity_id is not None:
        q = q.filter(AuditEvent.entity_id == entity_id)
    return q.all()


def entra_actor(app, db, email="entra-actor@example.test"):
    """A signed-in admin client using a Microsoft session: the only kind password-off keeps."""
    actor = make_user(db, email, role="admin")
    # 3.7.0 (#493): a Microsoft session stands only while the person's own tenant is listed.
    actor.entra_object_id = f"obj-{email}"
    actor.entra_tenant_id = TENANT
    db.commit()
    c = TestClient(app, follow_redirects=False)
    response = c.post(f"/test/sign-in/{actor.id}?via=entra")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


def user_row(html, email):
    """Keep the cell elements so badge classes and text can be checked in the same column."""
    table = one([t for t in document_fromstring(html).iter("table") if "users" in t.classes], "users table")
    names = [text(th) for th in table.xpath("./thead/tr/th[@scope='col']")]
    assert len(names) == len(set(names)) and "Email" in names
    rows = table.xpath("./tbody/tr")
    row = one([tr for tr in rows if email in text(tr)], f"account row for {email}")
    cells = dict(zip(names, row.findall("td"), strict=True))
    assert text(cells["Email"]) == email
    return cells


def _assert_badge(cell, value, colour):
    badge = one([node for node in cell.iterdescendants("*") if "badge" in node.classes], value)
    assert colour in badge.classes and text(badge) == text(cell) == value


# ---------------------------------------------------------------------------
# The users list: Microsoft and Break-glass columns
# ---------------------------------------------------------------------------


def test_users_list_shows_the_new_columns(admin_client, db):
    linked = make_user(db, "entra-admin@example.test", role="admin")
    linked.entra_object_id = "obj-linked"  # (linking the signed-in admin would end their session)
    linked.entra_tenant_id = TENANT  # 2.12.0: the pair is set together (migration 0015)
    linked.entra_upn = "entra-admin@contoso.test"
    plain = make_user(db, "plain-user@example.test")
    db.commit()

    # DDR-020: Email, Microsoft and Break-glass are hidden by default.
    response = admin_client.get("/admin/users?columns=name,email,microsoft,emergency")
    assert response.status_code == 200, response.status_code
    page = response.text
    connected = user_row(page, linked.email)
    assert "Microsoft" in connected and "Break-glass" in connected
    _assert_badge(connected["Microsoft"], "Connected", "ok")
    _assert_badge(user_row(page, plain.email)["Microsoft"], "No", "muted")


def test_users_list_shows_break_glass_only_when_set(admin_client, db):
    flagged = make_user(db, "flagged-admin@example.test", role="admin", password="break glass password 1")
    make_user(db, "quiet-admin@example.test", role="admin", password="break glass password 1")
    sso.set_break_glass(db, flagged, True, ADMIN_EMAIL, POLICY)
    db.commit()

    page = admin_client.get("/admin/users?columns=name,email,microsoft,emergency").text
    _assert_badge(user_row(page, flagged.email)["Break-glass"], "Yes", "warn")
    quiet = user_row(page, "quiet-admin@example.test")
    assert not text(quiet["Break-glass"])
    assert not any({"badge", "warn"} <= node.classes for cell in quiet.values() for node in cell.iter("*"))


# ---------------------------------------------------------------------------
# The edit form: the checkbox
# ---------------------------------------------------------------------------


def test_edit_form_shows_the_checkbox_for_every_role(admin_client, db):
    for role in ("admin", "editor", "viewer"):
        user = make_user(db, f"form-{role}@example.test", role=role)
        page = admin_client.get(f"/admin/users/{user.id}/edit").text
        doc = document_fromstring(page)
        form = one(doc.xpath("//form[@method='post' and @action=$url]", url=f"/admin/users/{user.id}/edit"), "edit form")
        box = one(form.xpath(".//input[@name='is_break_glass']"), "break-glass control")
        assert box.get("type") == "checkbox" and box.get("id")
        assert doc.xpath("//*[@id=$id]", id=box.get("id")) == [box]
        label = one(form.xpath(".//label[@for=$id]", id=box.get("id")), "break-glass label")
        assert text(label) == BREAK_GLASS_HELP


def test_new_user_form_has_no_break_glass_checkbox(admin_client):
    page = admin_client.get("/admin/users/new").text
    assert 'name="is_break_glass"' not in page
    assert not document_fromstring(page).xpath("//*[@name='is_break_glass']")


def test_break_glass_can_be_marked_and_saved(admin_client, db):
    user = make_user(db, "bg-admin@example.test", role="admin", password="Bg-Str0ng-a")
    db.expire_all()

    response = edit_form(admin_client, user, is_break_glass=True)
    assert response.status_code == 303
    db.expire_all()
    assert user.is_break_glass is True


def test_break_glass_is_refused_for_an_editor_and_saves_nothing(admin_client, db):
    user = make_user(db, "editor-bg@example.test", department="Support")
    before = user.department

    response = edit_form(admin_client, user, is_break_glass=True)
    assert response.status_code == 200
    assert "Only active admins can be break-glass accounts." in response.text
    db.expire_all()
    assert user.is_break_glass is False
    assert user.department == before  # nothing saved, not even the rest


def test_deactivating_through_the_form_clears_the_flag(admin_client, db):
    other_admin = make_user(db, "second-bg@example.test", role="admin", password="Sg-Str0ng-a")
    user = make_user(db, "deactivating-admin@example.test", role="admin", password="break glass password 1")
    edit_form_ok = edit_form(admin_client, user, is_break_glass=True)
    assert edit_form_ok.status_code == 303
    db.expire_all()
    assert user.is_break_glass is True

    response = edit_form(admin_client, user, is_active=False)
    assert response.status_code == 303
    db.expire_all()
    assert user.is_break_glass is False
    assert other_admin.is_break_glass is False


def test_demoting_a_break_glass_admin_clears_the_flag(admin_client, db):
    user = make_user(db, "demoting-admin@example.test", role="admin", password="break glass password 1")
    assert edit_form(admin_client, user, is_break_glass=True).status_code == 303
    db.expire_all()

    response = edit_form(admin_client, user, role="editor")  # the tick is still in the form
    assert response.status_code == 303
    db.expire_all()
    assert user.role == "editor"
    assert user.is_break_glass is False


# ---------------------------------------------------------------------------
# Refusals while password sign-in is off (the break_glass_problem messages)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("changes", [{"is_break_glass": False}, {"role": "editor"}, {"is_active": False}])
def test_the_last_break_glass_admin_cannot_lose_the_status(app, db, changes):
    user = make_user(db, "only-bg@example.test", role="admin", password="Bg-Str0ng-a")
    sso.set_break_glass(db, user, True, ADMIN_EMAIL, POLICY)
    db.commit()
    configure(app, db, password_sign_in=None)
    actor = entra_actor(app, db)  # the bootstrap admin's password session ends with the switch

    response = edit_form(actor, user, **changes)
    assert response.status_code == 200
    assert "this is the last break-glass admin" in response.text
    db.expire_all()
    assert user.is_break_glass is True
    assert user.role == "admin"
    assert user.is_active is True


def test_deactivating_the_last_break_glass_admin_is_refused(app, db):
    user = make_user(db, "only-bg2@example.test", role="admin", password="Bg-Str0ng-a")
    sso.set_break_glass(db, user, True, ADMIN_EMAIL, POLICY)
    db.commit()
    configure(app, db, password_sign_in=None)
    actor = entra_actor(app, db)

    response = actor.post(
        f"/admin/users/{user.id}/deactivate",
        data={"csrf_token": actor.csrf_token},
    )
    assert response.status_code == 200
    assert "this is the last break-glass admin" in response.text
    db.expire_all()
    assert user.is_active is True


def test_deactivating_a_break_glass_admin_with_a_successor_clears_the_flag(app, db):
    successor = make_user(db, "successor@example.test", role="admin", password="Sg-Str0ng-a")
    sso.set_break_glass(db, successor, True, ADMIN_EMAIL, POLICY)
    user = make_user(db, "stepping-down@example.test", role="admin")
    sso.set_break_glass(db, user, True, ADMIN_EMAIL, POLICY)
    db.commit()
    configure(app, db, password_sign_in=None)
    actor = entra_actor(app, db)

    response = actor.post(
        f"/admin/users/{user.id}/deactivate",
        data={"csrf_token": actor.csrf_token},
    )
    assert response.status_code == 303
    db.expire_all()
    assert user.is_active is False
    assert user.is_break_glass is False
    assert successor.is_break_glass is True


def test_the_last_active_admin_guard_messages_are_kept(admin_client, db):
    admin = db.query(User).filter(User.email == ADMIN_EMAIL).one()

    response = edit_form(admin_client, admin, role="editor")
    assert response.status_code == 200
    assert "This user is the last active admin and cannot be demoted or deactivated." in response.text

    response = admin_client.post(
        f"/admin/users/{admin.id}/deactivate",
        data={"csrf_token": admin_client.csrf_token},
    )
    assert response.status_code == 200
    assert "This user is the last active admin and cannot be deactivated." in response.text


# ---------------------------------------------------------------------------
# The disconnect route
# ---------------------------------------------------------------------------


def test_disconnect_clears_the_columns_and_redirects_to_the_edit_page(admin_client, db):
    user = make_user(db, "connected@example.test", password="Cg-Str0ng-a")
    user.entra_object_id = "obj-1"
    user.entra_tenant_id = TENANT
    user.entra_upn = "connected@contoso.test"
    user.sso_created = True
    db.commit()

    response = admin_client.post(
        f"/admin/users/{user.id}/entra/unlink",
        data={"csrf_token": admin_client.csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/admin/users/{user.id}/edit"
    db.expire_all()
    assert user.entra_object_id is None
    assert user.entra_tenant_id is None  # unlink clears the two link columns
    assert user.entra_upn == "connected@contoso.test"  # the service keeps the sign-in name
    assert user.sso_created is True  # disconnecting leaves no half-state


def test_disconnect_needs_the_csrf_token(admin_client, db):
    user = make_user(db, "csrf-connected@example.test")
    user.entra_object_id = "obj-2"
    user.entra_tenant_id = TENANT  # 2.12.0: the pair is set together (migration 0015)
    db.commit()

    response = admin_client.post(
        f"/admin/users/{user.id}/entra/unlink", data={"x": "1"}
    )
    assert response.status_code == 403
    db.expire_all()
    assert user.entra_object_id == "obj-2"


def test_disconnect_needs_the_admin_role(client, db):
    editor = make_user(db, "editor@example.test")
    target = make_user(db, "connected-admin@example.test", role="admin")
    target.entra_object_id = "obj-3"
    target.entra_tenant_id = TENANT  # 2.12.0: the pair is set together (migration 0015)
    db.commit()
    response = client.post(f"/test/sign-in/{editor.id}")
    assert response.status_code == 200

    response = client.post(f"/admin/users/{target.id}/entra/unlink", data={})
    assert response.status_code == 403  # signed in, but not an admin
    db.expire_all()
    assert target.entra_object_id == "obj-3"


def test_disconnect_an_unknown_user_is_404(admin_client):
    response = admin_client.post(
        "/admin/users/999999/entra/unlink", data={"csrf_token": admin_client.csrf_token}
    )
    assert response.status_code == 404


def test_disconnect_is_offered_only_when_connected(admin_client, db):
    connected = make_user(db, "shown@example.test")
    connected.entra_object_id = "obj-4"
    connected.entra_tenant_id = TENANT  # 2.12.0: the pair is set together (migration 0015)
    plain = make_user(db, "hidden@example.test")
    db.commit()

    assert "Disconnect Microsoft account" in admin_client.get(f"/admin/users/{connected.id}/edit").text
    assert "Microsoft account connected" not in admin_client.get(f"/admin/users/{plain.id}/edit").text
    assert "Disconnect Microsoft account" not in admin_client.get("/admin/users/new").text


def test_disconnecting_a_user_with_no_connection_changes_nothing(admin_client, db):
    user = make_user(db, "never-connected@example.test")

    response = admin_client.post(
        f"/admin/users/{user.id}/entra/unlink",
        data={"csrf_token": admin_client.csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = admin_client.get("/admin/users").text
    assert "No Microsoft account is connected." in page
    assert events_for(db, action="entra_unlink", entity_id=user.id) == []


# ---------------------------------------------------------------------------
# Auditing: exactly one entry per change, written in the same commit
# ---------------------------------------------------------------------------


def test_marking_break_glass_writes_exactly_one_entry(admin_client, db):
    user = make_user(db, "audit-bg@example.test", role="admin", password="break glass password 1")

    assert edit_form(admin_client, user, is_break_glass=True).status_code == 303
    entries = db.query(AuditEvent).filter(AuditEvent.entity_type == "user",
                                          AuditEvent.entity_id == user.id).all()
    assert [entry.action for entry in entries] == ["update"]  # one entry, from set_break_glass
    assert "Marked" in entries[0].summary
    assert "as a break-glass admin" in entries[0].summary
    assert entries[0].actor == ADMIN_EMAIL
    assert entries[0].changes == {"is_break_glass": [False, True]}


def test_demotion_and_flag_clear_are_one_commit_each_with_its_own_entry(admin_client, db):
    user = make_user(db, "audit-demote@example.test", role="admin", password="break glass password 1")
    assert edit_form(admin_client, user, is_break_glass=True).status_code == 303

    assert edit_form(admin_client, user, role="editor").status_code == 303
    db.expire_all()
    assert user.role == "editor"
    updates = [
        event
        for event in db.query(AuditEvent).filter(AuditEvent.entity_type == "user",
                                                 AuditEvent.entity_id == user.id).all()
        if event.action == "update"
    ]
    field_edit = [u for u in updates if "role" in (u.changes or {})]
    assert len(field_edit) == 1  # the field edit has its own single entry
    assert "is_break_glass" not in (field_edit[0].changes or {})
    assert field_edit[0].changes["role"] == ["admin", "editor"]
    flag_changes = [u.changes["is_break_glass"] for u in updates
                    if u.changes and "is_break_glass" in u.changes]
    assert flag_changes == [[False, True], [True, False]]


def test_disconnect_writes_the_unlink_entry_with_the_admin_actor(admin_client, db):
    user = make_user(db, "audit-unlink@example.test", password="Au-Str0ng-a")
    user.entra_object_id = "obj-5"
    user.entra_tenant_id = TENANT  # 2.12.0: the pair is set together (migration 0015)
    user.entra_upn = "audit-unlink@contoso.test"
    db.commit()

    admin_client.post(
        f"/admin/users/{user.id}/entra/unlink", data={"csrf_token": admin_client.csrf_token}
    )
    entries = events_for(db, action="entra_unlink", entity_id=user.id)
    assert len(entries) == 1
    assert entries[0].actor == ADMIN_EMAIL
    assert "Disconnected the Microsoft account of audit-unlink@example.test" in entries[0].summary
