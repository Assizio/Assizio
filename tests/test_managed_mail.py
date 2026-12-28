"""Managed provisioning, held mail and organisation choices with a simulated relay.

Core's tests. Those that need ee/ are in ee/tests/test_managed_mail.py.
"""

import smtplib

import pytest

from app import cli
from app.models import AppSetting, EmailLog, User, UserInvitation
from app.platform.services import mail, password_reset, site
from tests.test_first_admin import empty_app  # noqa: F401
from tests.test_mail_foundation import ACTOR, BRAND, fake_smtp, graph_form, smtp_form  # noqa: F401
from tests.test_notification_email_channel import _user  # noqa: F401
from tests.test_first_admin import empty_database  # noqa: F401  (fixtures)


HOST = "relay.example.test"


PASSWORD = "synthetic-relay-value"


FROM = "register@example.test"


@pytest.fixture
def relay(monkeypatch, tmp_path, fake_smtp):
    password = tmp_path / "managed"
    password.write_text(PASSWORD + "\n")
    monkeypatch.setenv("HOSTED_MODE", "on")
    for key, value in {"HOST": HOST, "FROM": FROM, "NAME": "Example Register", "USER": "synthetic-user",
                       "PASSWORD_FILE": str(password)}.items():
        monkeypatch.setenv("ASSIZIO_MAIL_" + key, value)
    return fake_smtp["smtp"]


def sent(relay):
    return [args[1] for args in relay.calls if args[0] == "send"]


def test_first_start_invites_owner_and_sets_link_address(empty_app, relay, capsys):
    assert cli.run_first_admin("owner@example.test", "https://register.example.test", empty_app) == 0
    assert "/invite/" not in capsys.readouterr().out
    assert relay.names() == ["ehlo", "starttls", "ehlo", "login", "send", "close"]
    assert ("login", "synthetic-user", PASSWORD) in relay.calls
    message, = sent(relay)
    assert str(message["From"]) == f"Example Register <{FROM}>"
    assert "https://register.example.test/invite/" in message.get_body(("plain",)).get_content()
    with empty_app.state.session_factory() as db:
        assert site.register_address(db) == "https://register.example.test"
        assert db.get(AppSetting, mail.SETTINGS_KEY) is None
        assert db.query(EmailLog).one().transport == "managed"


def test_failed_first_invitation_is_cancelled_and_replaceable(empty_app, relay, capsys):
    relay.fail["send"] = smtplib.SMTPDataError(451, PASSWORD.encode())
    args = ("owner@example.test", "https://register.example.test", empty_app)
    assert cli.run_first_admin(*args) == 1
    with empty_app.state.session_factory() as db:
        assert db.query(UserInvitation).one().cancelled_at is not None
        assert PASSWORD not in db.query(EmailLog).one().error
    relay.fail.clear()
    assert cli.run_first_admin(*args) == 0
    assert "/invite/" not in capsys.readouterr().out


def test_no_incomplete_or_insecure_fallback(empty_app, relay, monkeypatch):
    monkeypatch.setenv("ASSIZIO_MAIL_PASSWORD_FILE", "/missing/synthetic-mail-password")
    assert cli.run_first_admin("owner@example.test", "https://register.example.test", empty_app) == 1
    with empty_app.state.session_factory() as db:
        assert db.query(User).count() == 0
        assert not mail.load(db).ready
        assert mail.save(db, "", {"transport": "managed"}, ACTOR)
    assert not relay.calls


def test_organisation_choices_and_secret_separation(db, settings, admin_client, relay, fake_smtp):
    page = admin_client.get("/admin/email").text
    assert "Managed email" in page and "<dd>Ready</dd>" in page  # DDR-017: the summary's Sending panel
    assert all(value not in page for value in (HOST, PASSWORD, "synthetic-user"))
    key = settings.encryption_key
    for form in (graph_form(), smtp_form(), {"transport": "off", "clear_smtp_password": "on"}):
        assert mail.save(db, key, form, ACTOR) == []
        db.commit()
        assert mail.load(db).transport == form["transport"]
    assert not mail.send(db, key, "test", ACTOR, {}, BRAND, ACTOR).ok
    assert not relay.calls
    assert mail.save(db, key, {"transport": "managed", "smtp_host": "ignored.example.test"}, ACTOR) == []
    db.commit()
    assert mail.send(db, key, "test", ACTOR, {}, BRAND, ACTOR).ok
    assert fake_smtp["config"].smtp_host == HOST
    assert HOST not in repr(db.get(AppSetting, mail.SETTINGS_KEY).value)
    assert db.get(AppSetting, mail.SMTP_PASSWORD_KEY).value is None
    assert not mail.preferences(db).has_smtp_password


def test_reset_uses_managed_mail_only_when_enabled(app, db, relay):
    user = _user(db, "reader@example.test")
    user.password_hash = "synthetic"
    assert site.save_register_address(db, "https://register.example.test", True, ACTOR) == []
    db.commit()
    assert password_reset.request(db, app, user.email) is None
    assert password_reset.save_enabled(db, app, True, ACTOR) == []
    db.commit()
    pending = password_reset.request(db, app, user.email)
    assert pending
    password_reset.send_later(app, *pending)
    assert "/password/reset/" in sent(relay)[0].get_body(("plain",)).get_content()
