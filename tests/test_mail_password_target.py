"""The stored SMTP password and a changed mail server, port or user name (3.6.0, #484 CONN-002).

A save that changes where the password goes (the mail server, the port or the user name) while a password is stored
is refused unless the password is typed again or removed in the same save. A refused save changes nothing and writes
no audit entry; an accepted one is audited as before ("Changed the mail server password", never the value).
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.models import AppSetting, AuditEvent, User
from app.platform.services import mail

PASSWORD = "smtp" + "-stored-" + "484"  # built in parts, so the value stays out of the file text
NEW_PASSWORD = "smtp" + "-typed-again-" + "484"
ACTOR = "admin@example.test"


def smtp_form(**overrides) -> dict[str, str]:
    data = {"transport": "smtp", "from_address": "assets@example.org", "from_name": "Asset Register",
            "smtp_host": "mail.example.org", "smtp_port": "587", "smtp_security": "starttls",
            "smtp_username": "assets@example.org", "smtp_password": ""}
    data.update(overrides)
    return data


@pytest.fixture()
def stored(db, settings):
    """Email over SMTP with a stored password."""
    assert mail.save(db, settings.encryption_key, smtp_form(smtp_password=PASSWORD), ACTOR) == []
    db.commit()
    return settings


def _state(db) -> tuple:
    db.expire_all()
    row = db.get(AppSetting, mail.SMTP_PASSWORD_KEY)
    return mail.load(db), row.value if row is not None else None, db.query(AuditEvent).count()


def _password(db, settings) -> str:
    return mail._secret(db, settings.encryption_key, mail.SMTP_PASSWORD_KEY, "password")


@pytest.mark.parametrize("change, what", [
    ({"smtp_host": "mail.attacker.example"}, "mail server"),
    ({"smtp_port": "2525"}, "port"),
    ({"smtp_username": "other@example.org"}, "user name"),
    ({"smtp_host": "mail.attacker.example", "smtp_port": "465", "smtp_security": "tls"}, "mail server and port"),
    ({"smtp_host": "mail.attacker.example", "transport": "off"}, "mail server"),  # also while email is off
])
def test_a_changed_target_without_the_password_is_refused_and_changes_nothing(db, stored, change, what):
    before = _state(db)
    errors = mail.save(db, stored.encryption_key, smtp_form(**change), ACTOR)
    assert errors == [f"The {what} changed, so enter the mail server password again, or remove the stored password."]
    db.rollback()  # what the route does on errors
    assert _state(db) == before
    assert _password(db, stored) == PASSWORD


def test_a_changed_target_with_the_password_typed_again_is_saved_and_audited(db, stored):
    assert mail.save(db, stored.encryption_key, smtp_form(smtp_host="mail2.example.org", smtp_password=NEW_PASSWORD),
                     ACTOR) == []
    db.commit()
    assert mail.load(db).smtp_host == "mail2.example.org"
    assert _password(db, stored) == NEW_PASSWORD
    summaries = [event.summary for event in db.query(AuditEvent).order_by(AuditEvent.id).all()]
    assert summaries[-2:] == ["Changed the email settings", "Changed the mail server password"]
    text = json.dumps([[e.summary, e.changes] for e in db.query(AuditEvent).all()], default=str)
    assert NEW_PASSWORD not in text and PASSWORD not in text


def test_a_changed_target_with_the_password_removed_is_saved_and_audited(db, stored):
    assert mail.save(db, stored.encryption_key, smtp_form(smtp_host="relay.example.org", smtp_username="",
                                                          clear_smtp_password="on"), ACTOR) == []
    db.commit()
    config = mail.load(db)
    assert config.smtp_host == "relay.example.org" and not config.has_smtp_password
    assert db.query(AuditEvent).order_by(AuditEvent.id.desc()).first().summary == "Removed the mail server password"


def test_other_changes_keep_the_stored_password(db, stored):
    """The sender, the host in other case or with a trailing dot, and a blank port that means the same port."""
    assert mail.save(db, stored.encryption_key, smtp_form(from_name="Assets", smtp_host="MAIL.example.org.",
                                                          smtp_port=""), ACTOR) == []
    db.commit()
    assert mail.load(db).from_name == "Assets"
    assert _password(db, stored) == PASSWORD


def test_without_a_stored_password_the_target_may_change(db, settings):
    assert mail.save(db, settings.encryption_key, smtp_form(smtp_username=""), ACTOR) == []
    db.commit()
    assert mail.save(db, settings.encryption_key, smtp_form(smtp_host="relay2.example.org", smtp_username=""),
                     ACTOR) == []


def test_the_settings_page_refuses_and_keeps_the_stored_settings(app, db, stored):
    client = TestClient(app, follow_redirects=False)
    admin = db.query(User).filter_by(email=ACTOR).one()
    client.csrf_token = client.post(f"/test/sign-in/{admin.id}").json()["csrf"]
    before = _state(db)
    response = client.post("/admin/email", data=smtp_form(smtp_host="mail.attacker.example") | {
        "csrf_token": client.csrf_token})
    assert response.status_code == 200
    assert "The mail server changed, so enter the mail server password again" in response.text
    assert _state(db) == before
