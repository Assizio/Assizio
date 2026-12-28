"""Tests for the admin user and API token pages."""
from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import security
from app.models import AuditEvent, User, utcnow
from app.models import ApiToken, hash_token


@pytest.fixture()
def editor_client(app, db):
    client = TestClient(app, follow_redirects=False)
    editor = User(
        email="editor@example.test",
        display_name="Editor Person",
        role="editor",
        is_active=True,
    )
    db.add(editor)
    db.commit()
    response = client.post(f"/test/sign-in/{editor.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def make_user(db, email, role="viewer", display_name=None, **kwargs):
    user = User(
        email=email,
        display_name=display_name or email.split("@")[0],
        role=role,
        is_active=True,
        **kwargs,
    )
    db.add(user)
    db.commit()
    return user


def test_admin_pages_forbidden_for_editor(editor_client):
    assert editor_client.get("/admin/users").status_code == 403
    assert editor_client.get("/admin/users/new").status_code == 403
    assert editor_client.get("/admin/users/1/edit").status_code == 403
    assert editor_client.get("/admin/tokens").status_code == 403
    assert editor_client.post(
        "/admin/users/new",
        data={
            "csrf_token": editor_client.csrf_token,
            "email": "x@example.test",
            "display_name": "X",
            "role": "viewer",
            "password": "a very long password",
            "confirm_password": "a very long password",
        },
    ).status_code == 403


def test_users_list_shows_everything(admin_client, db):
    target = make_user(db, "sam@example.test", role="editor")
    target.locked_until = utcnow() + timedelta(minutes=30)
    db.commit()
    response = admin_client.get("/admin/users?columns=name,email,locked,actions")  # DDR-020: hidden by default
    assert response.status_code == 200
    assert "admin@example.test" in response.text
    assert "sam@example.test" in response.text
    assert "Locked until" in response.text
    assert f"/admin/users/{target.id}/edit" in response.text
    assert "New user" in response.text


def test_user_create_stores_hash_and_audits(admin_client, db):
    response = admin_client.post(
        "/admin/users/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": "New.User@Example.test",
            "display_name": "New User",
            "department": "IT",
            "role": "editor",
            "password": "super secret one",
            "confirm_password": "super secret one",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/users"
    db.expire_all()
    user = db.query(User).filter_by(email="new.user@example.test").one()
    assert user.role == "editor"
    assert user.department == "IT"
    assert user.is_active is True
    assert user.password_hash is not None
    assert security.verify_password("super secret one", user.password_hash)
    events = (
        db.query(AuditEvent)
        .filter_by(entity_type="user", action="create", entity_id=user.id)
        .all()
    )
    assert len(events) == 1
    assert "password" not in json.dumps(events[0].changes).lower()


def test_user_create_duplicate_email_refused(admin_client, db):
    make_user(db, "taken@example.test")
    response = admin_client.post(
        "/admin/users/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": "taken@example.test",
            "display_name": "Duplicate",
            "role": "viewer",
            "password": "super secret one",
            "confirm_password": "super secret one",
        },
    )
    assert response.status_code == 200
    assert "already exists" in response.text
    assert db.query(User).filter_by(email="taken@example.test").count() == 1


def test_user_create_short_password_refused(admin_client, db):
    response = admin_client.post(
        "/admin/users/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": "short@example.test",
            "display_name": "Short",
            "role": "viewer",
            "password": "short",
            "confirm_password": "short",
        },
    )
    assert response.status_code == 200
    assert "at least 12 characters" in response.text
    assert db.query(User).filter_by(email="short@example.test").first() is None


def test_user_create_mismatched_confirm_refused(admin_client, db):
    response = admin_client.post(
        "/admin/users/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": "mismatch@example.test",
            "display_name": "Mismatch",
            "role": "viewer",
            "password": "super secret one",
            "confirm_password": "different secret two",
        },
    )
    assert response.status_code == 200
    assert "must match" in response.text
    assert db.query(User).filter_by(email="mismatch@example.test").first() is None


def test_edit_role(admin_client, db):
    target = make_user(db, "bumped@example.test", role="viewer")
    response = admin_client.post(
        f"/admin/users/{target.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "display_name": "Bumped Person",
            "department": "Ops",
            "role": "editor",
            "is_active": "on",
        },
    )
    assert response.status_code == 303
    db.expire_all()
    assert target.role == "editor"
    assert target.display_name == "Bumped Person"
    event = (
        db.query(AuditEvent)
        .filter_by(entity_type="user", action="update", entity_id=target.id)
        .one()
    )
    assert event.changes["role"] == ["viewer", "editor"]


def test_last_admin_cannot_be_demoted(admin_client, db):
    # The fixture admin is the only active admin.
    assert admin_client.get("/admin/users").status_code == 200
    admin = db.query(User).filter_by(email="admin@example.test").one()
    response = admin_client.post(
        f"/admin/users/{admin.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "display_name": admin.display_name,
            "role": "viewer",
            "is_active": "on",
        },
    )
    assert response.status_code == 200
    assert "last active admin" in response.text
    db.expire_all()
    assert admin.role == "admin"


def test_last_admin_cannot_be_deactivated(admin_client, db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    response = admin_client.post(
        f"/admin/users/{admin.id}/deactivate",
        data={"csrf_token": admin_client.csrf_token},
    )
    assert response.status_code == 200
    assert "last active admin" in response.text
    db.expire_all()
    assert admin.is_active is True


def test_deactivate_non_admin_works(admin_client, db):
    target = make_user(db, "bye@example.test", role="viewer")
    response = admin_client.post(
        f"/admin/users/{target.id}/deactivate",
        data={"csrf_token": admin_client.csrf_token},
    )
    assert response.status_code == 303
    db.expire_all()
    assert target.is_active is False
    event = (
        db.query(AuditEvent)
        .filter_by(entity_type="user", action="deactivate", entity_id=target.id)
        .one()
    )
    assert "password" not in json.dumps(event.changes).lower()


def test_self_deactivate_refused(admin_client, db):
    make_user(db, "second-admin@example.test", role="admin")  # so the admin is not last
    admin = db.query(User).filter_by(email="admin@example.test").one()
    response = admin_client.post(
        f"/admin/users/{admin.id}/deactivate",
        data={"csrf_token": admin_client.csrf_token},
    )
    assert response.status_code == 200
    assert "your own account" in response.text
    db.expire_all()
    assert admin.is_active is True


def test_cannot_remove_own_admin_role(admin_client, db):
    make_user(db, "second-admin@example.test", role="admin")
    admin = db.query(User).filter_by(email="admin@example.test").one()
    response = admin_client.post(
        f"/admin/users/{admin.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "display_name": admin.display_name,
            "role": "editor",
            "is_active": "on",
        },
    )
    assert response.status_code == 200
    assert "your own admin role" in response.text
    db.expire_all()
    assert admin.role == "admin"


def test_unknown_user_404(admin_client):
    assert admin_client.get("/admin/users/9999/edit").status_code == 404


def test_password_reset_unlocks_and_audits_cleanly(admin_client, db):
    target = make_user(
        db,
        "locked@example.test",
        role="editor",
        password_hash=security.hash_password("old password 123"),
        failed_logins=3,
        locked_until=utcnow() + timedelta(minutes=15),
    )
    response = admin_client.post(
        f"/admin/users/{target.id}/password",
        data={
            "csrf_token": admin_client.csrf_token,
            "new_password": "brand new 456",
            "confirm_password": "brand new 456",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/admin/users/{target.id}/edit"
    db.expire_all()
    assert security.verify_password("brand new 456", target.password_hash)
    assert not security.verify_password("old password 123", target.password_hash)
    assert target.failed_logins == 0
    assert target.locked_until is None
    event = (
        db.query(AuditEvent)
        .filter_by(entity_type="user", action="password_reset", entity_id=target.id)
        .one()
    )
    assert event.summary == "Reset password for locked@example.test"
    assert "password" not in json.dumps(event.changes).lower()


def test_token_create_shows_plaintext_once(admin_client, db):
    post = admin_client.post(
        "/admin/tokens/new",
        data={"csrf_token": admin_client.csrf_token, "name": "Reporting", "scope_read": "on"},
    )
    assert post.status_code == 303
    assert post.headers["location"] == "/admin/tokens"
    response = admin_client.get("/admin/tokens")
    assert response.status_code == 200
    match = re.search(r"asz_[A-Za-z0-9_\-]+", response.text)
    assert match, "no plaintext token in the response"
    plaintext = match.group(0)
    assert response.text.count(plaintext) == 1
    assert "Copy this token now. It will not be shown again." in response.text
    # Refreshing the page shows the token list cleanly without re-showing the secret or issuing a second token.
    refresh = admin_client.get("/admin/tokens")
    assert refresh.status_code == 200
    assert plaintext not in refresh.text
    assert db.query(ApiToken).filter_by(name="Reporting").count() == 1
    db.expire_all()
    row = db.query(ApiToken).filter_by(name="Reporting").one()
    assert row.token_sha256 == hash_token(plaintext)
    assert row.token_sha256 != plaintext
    admin = db.query(User).filter_by(email="admin@example.test").one()
    assert row.created_by == admin.id
    event = (
        db.query(AuditEvent)
        .filter_by(entity_type="api_token", action="create", entity_id=row.id)
        .one()
    )
    assert plaintext not in json.dumps(event.changes)
    assert "password" not in json.dumps(event.changes).lower()


def test_token_list_hides_plaintext_and_hash(admin_client, db):
    create = admin_client.post(
        "/admin/tokens/new",
        data={"csrf_token": admin_client.csrf_token, "name": "Reporting", "scope_read": "on"},
    )
    assert create.status_code == 303
    first_view = admin_client.get("/admin/tokens")
    plaintext = re.search(r"asz_[A-Za-z0-9_\-]+", first_view.text).group(0)
    response = admin_client.get("/admin/tokens")
    assert response.status_code == 200
    db.expire_all()
    row = db.query(ApiToken).filter_by(name="Reporting").one()
    assert "Reporting" in response.text
    assert row.token_sha256 not in response.text
    assert plaintext not in response.text


def test_token_revoke_disables_user_for_token(admin_client, db):
    create = admin_client.post(
        "/admin/tokens/new",
        data={"csrf_token": admin_client.csrf_token, "name": "Short lived", "scope_read": "on"},
    )
    assert create.status_code == 303
    first_view = admin_client.get("/admin/tokens")
    plaintext = re.search(r"asz_[A-Za-z0-9_\-]+", first_view.text).group(0)
    db.expire_all()
    row = db.query(ApiToken).filter_by(name="Short lived").one()
    from app.models import user_for_token

    assert user_for_token(db, plaintext) is not None
    response = admin_client.post(
        f"/admin/tokens/{row.id}/revoke",
        data={"csrf_token": admin_client.csrf_token},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/tokens"
    db.expire_all()
    assert row.is_active is False
    assert user_for_token(db, plaintext) is None


def test_token_create_requires_name(admin_client, db):
    response = admin_client.post(
        "/admin/tokens/new",
        data={"csrf_token": admin_client.csrf_token, "name": "   "},
    )
    assert response.status_code == 200
    assert "Name is required" in response.text
    assert db.query(ApiToken).count() == 0


def test_edit_form_cannot_deactivate_the_last_admin_or_self(admin_client, db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    # unticking "active" on the only admin's own edit form (is_active omitted = unticked)
    response = admin_client.post(
        f"/admin/users/{admin.id}/edit",
        data={"csrf_token": admin_client.csrf_token, "display_name": admin.display_name, "role": "admin"},
    )
    assert response.status_code == 200
    assert "last active admin" in response.text
    db.expire_all()
    assert db.get(User, admin.id).is_active is True

    # with a second admin present, the last-admin rule passes but self-deactivation is still refused
    make_user(db, "second.admin@example.test", role="admin")
    response = admin_client.post(
        f"/admin/users/{admin.id}/edit",
        data={"csrf_token": admin_client.csrf_token, "display_name": admin.display_name, "role": "admin"},
    )
    assert response.status_code == 200
    assert "cannot deactivate your own account" in response.text
    db.expire_all()
    assert db.get(User, admin.id).is_active is True
