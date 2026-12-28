"""Owner accounts stay with Owners (#357) and the bootstrap admin is an Owner (#358)."""
from __future__ import annotations

from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import Tag, User, utcnow
from app.register.services import tags
from tests import paid_rows


def _user(db, email, role="viewer", **kw):
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=True, **kw)
    db.add(user)
    db.commit()
    return user


def _as(app, person: User) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    client.csrf = client.post(f"/test/sign-in/{person.id}").json()["csrf"]
    return client


def _owner(db) -> User:
    owner = _user(db, "boss.owner@example.test", "admin", is_owner=True)
    owner.mfa_secret, owner.mfa_enabled_at = "secret", utcnow()
    db.commit()
    return owner


def _limited_admin(db) -> User:
    admin = _user(db, "limited.admin@example.test", "admin")
    tag = Tag(name="Only", name_key="only")
    db.add(tag)
    db.flush()
    paid_rows.set_limits(db, [tag.id], "test", user=admin)
    db.commit()
    return admin


def _edit(client, person, **fields):
    data = {"csrf_token": client.csrf, "display_name": person.display_name, "email": person.email, **fields}
    return client.post(f"/people/{person.id}/edit", data=data)


def test_the_bootstrap_admin_is_an_owner(db):
    assert db.query(User).filter_by(email="admin@example.test").one().is_owner is True


def test_a_non_owner_admin_cannot_remove_an_owners_authenticator(app, db):
    owner = _owner(db)
    admin = _as(app, _user(db, "plain.admin@example.test", "admin"))
    response = admin.post(f"/admin/users/{owner.id}/mfa/remove", data={"csrf_token": admin.csrf})
    assert response.status_code == 403
    db.refresh(owner)
    assert owner.mfa_enabled_at is not None


def test_an_owner_can_still_remove_another_owners_authenticator(app, db):
    owner = _owner(db)
    first = _as(app, db.query(User).filter_by(email="admin@example.test").one())
    assert first.post(f"/admin/users/{owner.id}/mfa/remove", data={"csrf_token": first.csrf}).status_code == 303
    db.refresh(owner)
    assert owner.mfa_enabled_at is None


def test_a_non_owner_admin_cannot_change_an_owners_email(app, db):
    owner = _owner(db)
    admin = _as(app, _user(db, "plain.admin@example.test", "admin"))
    assert _edit(admin, owner, email="attacker@example.test").status_code == 403
    db.refresh(owner)
    assert owner.email == "boss.owner@example.test"


def test_a_tag_limited_admin_cannot_change_any_email(app, db):
    owner = _owner(db)
    other = _user(db, "someone@example.test", "editor")
    limited = _as(app, _limited_admin(db))
    assert _edit(limited, owner, email="attacker@example.test").status_code == 403
    assert _edit(limited, other, email="changed@example.test").status_code == 303
    db.refresh(owner)
    db.refresh(other)
    assert owner.email == "boss.owner@example.test"
    assert other.email == "someone@example.test"  # the email is left alone, the rest saved
    page = limited.get(f"/people/{other.id}/edit").text
    assert 'name="email"' not in page  # no disclosure anywhere in the response
    assert not document_fromstring(page).xpath("//*[@name='email']")


def test_an_unlimited_admin_still_changes_an_email_and_an_owner_changes_an_owners(app, db):
    plain = _user(db, "someone@example.test", "editor")
    owner = _owner(db)
    admin = _as(app, _user(db, "plain.admin@example.test", "admin"))
    assert _edit(admin, plain, email="changed@example.test").status_code == 303
    db.refresh(plain)
    assert plain.email == "changed@example.test"
    first = _as(app, db.query(User).filter_by(email="admin@example.test").one())
    assert _edit(first, owner, email="renamed.owner@example.test").status_code == 303
    db.refresh(owner)
    assert owner.email == "renamed.owner@example.test"


# ------------------------------------------------------------------ #344: deleting a person hands over their work
def test_deleting_a_person_hands_their_reports_and_dashboard_to_the_admin(admin_client, db):
    from app.models import AuditEvent, Dashboard, Report
    leaver = _user(db, "leaver@example.test", "viewer")
    admin = db.query(User).filter_by(email="admin@example.test").one()
    shared = Report(name="Shared stock", record_type="asset", definition={}, shared=True, owner_id=leaver.id)
    private = Report(name="Mine", record_type="asset", definition={}, shared=False, owner_id=leaver.id)
    db.add_all([shared, private, Dashboard(owner_id=leaver.id, tiles=[])])
    db.commit()
    shared_id, private_id, leaver_id = shared.id, private.id, leaver.id
    response = admin_client.post(f"/people/{leaver.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    db.expire_all()
    assert db.get(User, leaver_id) is None
    assert db.get(Report, shared_id).owner_id == admin.id and db.get(Report, shared_id).shared is True
    assert db.get(Report, private_id).owner_id == admin.id and db.get(Report, private_id).shared is False
    assert db.query(Dashboard).filter_by(owner_id=admin.id).count() == 1
    summaries = [e.summary for e in db.query(AuditEvent).filter(AuditEvent.entity_type.in_(("report", "dashboard", "person")))]
    assert any("Shared stock" in s and "leaver@example.test" in s and "admin@example.test" in s for s in summaries)
    assert any(s.startswith("Dashboard of") and "handed over" in s for s in summaries)
    assert any(s.startswith("Deleted person") and "2 reports handed to admin@example.test" in s for s in summaries)


def test_a_dashboard_clash_keeps_the_admins_own_and_says_so(admin_client, db):
    from app.models import AuditEvent, Dashboard
    leaver = _user(db, "leaver@example.test", "viewer")
    admin = db.query(User).filter_by(email="admin@example.test").one()
    db.add_all([Dashboard(owner_id=leaver.id, tiles=[]), Dashboard(owner_id=admin.id, tiles=[{"x": 1}])])
    db.commit()
    assert admin_client.post(f"/people/{leaver.id}/delete",
                             data={"csrf_token": admin_client.csrf_token}).status_code == 303
    db.expire_all()
    assert db.query(Dashboard).filter_by(owner_id=admin.id).one().tiles == [{"x": 1}]
    assert db.query(AuditEvent).filter(AuditEvent.summary.like("Dashboard of%already has a dashboard")).count() == 1
