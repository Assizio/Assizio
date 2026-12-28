"""Email sending foundation (2.3.0, FINAL): app/platform/services/mail.py.

Settings validation and secret handling, the built-in emails and their placeholders, the
HTML copy, sending over SMTP (STARTTLS never falls back, a password never goes over a plain
connection) and Microsoft Graph, error messages that never carry a secret, the send log and
its one-year retention. No test talks to a real mail server or to Microsoft.
"""
from __future__ import annotations

import base64
import email
import email.policy
import json
import smtplib
import ssl
from datetime import timedelta

import httpx
import pytest
from cryptography.fernet import Fernet

from app.models import AppSetting, AuditEvent, EmailLog, utcnow
from app.platform.services import mail
from app.platform.services.branding import Branding

PASSWORD = "smtp-pass-0123456789-secret"
GRAPH_SECRET = "graph~client~secret~0123456789"
TOKEN = "eyJ0b2tlbi1mb3ItdGVzdHM"
TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-aaaaaaaaaaaa"
ACTOR = "admin@example.test"
BRAND = Branding(organisation_name="Example Org", primary="#123456")


def smtp_form(**overrides) -> dict[str, str]:
    data = {"transport": "smtp", "from_address": "assets@example.org", "from_name": "Asset Register",
            "smtp_host": "mail.example.org", "smtp_port": "587", "smtp_security": "starttls",
            "smtp_username": "assets@example.org", "smtp_password": PASSWORD}
    data.update(overrides)
    return data


def graph_form(**overrides) -> dict[str, str]:
    data = {"transport": "graph", "from_address": "assets@example.org", "graph_tenant_id": TENANT,
            "graph_client_id": CLIENT, "graph_client_secret": GRAPH_SECRET}
    data.update(overrides)
    return data


def saved(db, settings, form) -> None:
    assert mail.save(db, settings.encryption_key, form, ACTOR) == []
    db.commit()


def all_audit_text(db) -> str:
    return json.dumps([[e.summary, e.changes] for e in db.query(AuditEvent).all()], default=str)


class FakeSMTP:
    """Records the conversation; `fail` maps a method name to the exception it raises."""

    def __init__(self, fail: dict | None = None):
        self.calls: list[tuple] = []
        self.fail = fail or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append(("close",))
        return False

    def _step(self, name, *args):
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def ehlo(self):
        self._step("ehlo")

    def starttls(self, context=None):
        self._step("starttls", context)

    def login(self, user, password):
        self._step("login", user, password)

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self._step("send", msg, from_addr, to_addrs)

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture
def fake_smtp(monkeypatch):
    holder = {"smtp": FakeSMTP(), "config": None, "context": None}

    def factory(config, context):
        holder["config"], holder["context"] = config, context
        return holder["smtp"]

    monkeypatch.setattr(mail, "smtp_factory", factory)
    return holder


class FakeHttp:
    """Stands in for HttpClient: answers the token request, then the sendMail request."""

    def __init__(self, send_response: httpx.Response, token_status: int = 200):
        self.send_response = send_response
        self.token_status = token_status
        self.requests: list[tuple[str, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        self.requests.append((url, kwargs))
        if "/oauth2/v2.0/token" in url:
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_client"})
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 3599})
        return self.send_response


def use_http(monkeypatch, response: httpx.Response, token_status: int = 200) -> FakeHttp:
    fake = FakeHttp(response, token_status)
    monkeypatch.setattr(mail, "http_factory", lambda: fake)
    return fake


# --------------------------------------------------------------------------- settings
def test_defaults_are_off_and_not_ready(db):
    config = mail.load(db)
    assert config.transport == "off" and not config.enabled and not config.ready
    assert mail.missing(config) == []


def test_smtp_settings_saved_and_password_encrypted_never_audited(db, settings):
    saved(db, settings, smtp_form())
    config = mail.load(db)
    assert config.ready and config.has_smtp_password and config.smtp_host == "mail.example.org"
    row = db.get(AppSetting, mail.SMTP_PASSWORD_KEY)
    assert PASSWORD not in json.dumps(row.value)
    assert Fernet(settings.encryption_key.encode()).decrypt(row.value.encode()).decode() == PASSWORD
    assert PASSWORD not in json.dumps(db.get(AppSetting, mail.SETTINGS_KEY).value)
    text = all_audit_text(db)
    assert PASSWORD not in text and "Changed the mail server password" in text


def test_blank_password_keeps_stored_one_and_clear_removes_it(db, settings):
    saved(db, settings, smtp_form())
    before = db.get(AppSetting, mail.SMTP_PASSWORD_KEY).value
    saved(db, settings, smtp_form(smtp_password=""))
    assert db.get(AppSetting, mail.SMTP_PASSWORD_KEY).value == before
    saved(db, settings, smtp_form(smtp_password="", smtp_username="", clear_smtp_password="on"))
    db.expire_all()
    assert not mail.load(db).has_smtp_password
    assert "Removed the mail server password" in all_audit_text(db)


def test_new_password_and_clear_together_refused(db, settings):
    errors = mail.save(db, settings.encryption_key, smtp_form(clear_smtp_password="on"), ACTOR)
    assert any("not both" in e for e in errors)


def test_user_name_requires_encryption(db, settings):
    errors = mail.save(db, settings.encryption_key, smtp_form(smtp_security="none"), ACTOR)
    assert any("without encryption" in e for e in errors)
    assert mail.save(db, settings.encryption_key,
                     smtp_form(smtp_security="none", smtp_username="", smtp_password="", smtp_port="25"), ACTOR) == []


def test_username_without_password_is_incomplete(db, settings):
    errors = mail.save(db, settings.encryption_key, smtp_form(smtp_password=""), ACTOR)
    assert any("password for the mail server user" in e for e in errors)


@pytest.mark.parametrize("field,value,fragment", [
    ("from_address", "Assets <assets@example.org>", "plain email address"),
    ("from_address", "assets@example.org\r\nBcc: x@evil.test", "plain email address"),
    ("from_name", "Name\r\nBcc: x@evil.test", "sender name"),
    ("smtp_host", "https://mail.example.org", "host name or an IP address"),
    ("smtp_host", "mail.example.org:587", "host name or an IP address"),
    ("smtp_host", "169.254.169.254", "not one the register will connect to"),
    ("smtp_host", "0.0.0.0", "not one the register will connect to"),
    ("smtp_port", "70000", "port"),
    ("smtp_port", "25a", "port"),
    ("smtp_security", "ssl3", "secure the connection"),
    ("transport", "sendmail", "Choose how to send"),
    ("smtp_password", "a\nb", "one line"),
])
def test_invalid_smtp_values_refused(db, settings, field, value, fragment):
    errors = mail.save(db, settings.encryption_key, smtp_form(**{field: value}), ACTOR)
    assert any(fragment in e for e in errors), errors
    db.rollback()
    assert mail.load(db).transport == "off"


def test_internal_relay_addresses_allowed(db, settings):
    for host in ("10.0.0.25", "relay.internal", "127.0.0.1"):
        assert mail.save(db, settings.encryption_key, smtp_form(smtp_host=host), ACTOR) == [], host


def test_blank_port_takes_the_default_for_the_security(db, settings):
    saved(db, settings, smtp_form(smtp_port="", smtp_security="tls"))
    assert mail.load(db).smtp_port == 465


def test_graph_settings_need_ids_and_secret(db, settings):
    errors = mail.save(db, settings.encryption_key, graph_form(graph_client_secret="", graph_client_id=""), ACTOR)
    joined = " ".join(errors)
    assert "application (client) ID" in joined and "client secret" in joined
    errors = mail.save(db, settings.encryption_key, graph_form(graph_tenant_id="contoso"), ACTOR)
    assert any("must be a GUID" in e for e in errors)
    db.rollback()
    saved(db, settings, graph_form())
    config = mail.load(db)
    assert config.ready and config.has_graph_secret and config.graph_tenant_id == TENANT
    assert GRAPH_SECRET not in all_audit_text(db)
    assert GRAPH_SECRET not in json.dumps(db.get(AppSetting, mail.GRAPH_SECRET_KEY).value)


def test_secrets_refused_without_encryption_key(db):
    errors = mail.save(db, "", smtp_form(), ACTOR)
    assert any("ENCRYPTION_KEY" in e for e in errors)
    errors = mail.save(db, "", graph_form(), ACTOR)
    assert any("ENCRYPTION_KEY" in e for e in errors)


def test_switching_off_keeps_settings(db, settings):
    saved(db, settings, smtp_form())
    saved(db, settings, smtp_form(transport="off", smtp_password=""))
    config = mail.load(db)
    assert not config.enabled and config.smtp_host == "mail.example.org" and config.has_smtp_password


def test_malformed_stored_values_fall_back(db, settings):
    db.add(AppSetting(key=mail.SETTINGS_KEY, value={"transport": "pigeon", "smtp_port": True, "smtp_security": 5}))
    db.commit()
    config = mail.load(db)
    assert config.transport == "off" and config.smtp_port == 587 and config.smtp_security == "starttls"


# --------------------------------------------------------------------------- wording
def test_built_in_wording_and_placeholders(db):
    words = mail.template_text(db, "test")
    assert not words.customised and "{{ product_name }}" in words.subject
    assert mail.allowed_placeholders(mail.TEMPLATES["test"]) == ("organisation", "product_name", "sender_name", "sent_at")
    assert set(mail.allowed_placeholders(mail.TEMPLATES["test"])) <= set(mail.PLACEHOLDER_HELP)


@pytest.mark.parametrize("subject,body,fragment", [
    ("", "text", "subject cannot be empty"),
    ("Hi\nthere", "text", "one line"),
    ("Hi", "", "text cannot be empty"),
    ("Hi {{ password }}", "text", "Unknown placeholders"),
    ("Hi", "{{ 7*7 }}", "Unknown placeholders"),
    ("Hi", "{{ config.__class__ }}", "Unknown placeholders"),
    ("x" * 201, "text", "longer than"),
    ("Hi", "x" * 10_001, "longer than"),
    ("Hi\x07", "text", "control characters"),
])
def test_bad_wording_refused(db, subject, body, fragment):
    problems = mail.save_template(db, "test", subject, body, ACTOR)
    assert any(fragment in p for p in problems), problems
    assert not mail.template_text(db, "test").customised


def test_wording_saved_reset_and_default_not_stored(db):
    assert mail.save_template(db, "test", "Check from {{ organisation }}", "Hello {{sender_name}}.\r\nBye", ACTOR) == []
    db.commit()
    words = mail.template_text(db, "test")
    assert words.customised and words.body == "Hello {{sender_name}}.\nBye"
    assert mail.reset_template(db, "test", ACTOR) is True
    db.commit()
    assert not mail.template_text(db, "test").customised
    assert mail.reset_template(db, "test", ACTOR) is False
    template = mail.TEMPLATES["test"]
    assert mail.save_template(db, "test", template.subject, template.body, ACTOR) == []
    assert "test" not in (db.get(AppSetting, mail.TEMPLATES_KEY).value or {})
    assert "Reset the email" in all_audit_text(db)


def test_stored_wording_that_breaks_the_rules_is_ignored(db):
    db.add(AppSetting(key=mail.TEMPLATES_KEY, value={"test": {"subject": "Hi {{ secret }}", "body": "x"}}))
    db.commit()
    assert not mail.template_text(db, "test").customised


def test_fill_is_plain_substitution_never_template_code():
    values = {"sender_name": "Ann\r\nBcc: x@evil.test"}
    assert mail.fill("From {{ sender_name }}", values, one_line=True) == "From Ann Bcc: x@evil.test"
    assert mail.fill("{{ unknown }}!", values) == "!"
    assert mail.fill("{% for x in y %}{{x}}{% endfor %}", {"x": "1"}) == "{% for x in y %}1{% endfor %}"


def test_html_copy_escapes_text_and_checks_colour():
    out = mail.html_body("<script>alert(1)</script>\n\nSecond & last", "Org <b>", "red;x:y")
    assert "<script>" not in out and "&lt;script&gt;" in out and "Org &lt;b&gt;" in out
    assert "Second &amp; last" in out
    assert "red;x:y" not in out and "#1e3a8a" in out
    assert "#123456" in mail.html_body("x", "Org", "#123456")


def test_build_message_uses_branding_and_only_allowed_values(db):
    message = mail.build_message(db, "test", "ann@example.org",
                                 {"sender_name": "Ann", "sent_at": "27 Nov 2026 10:00", "organisation": "Spoofed"}, BRAND)
    assert message.subject == "Test email from Assizio"
    assert "for Example Org." in message.text and "Ann sent it" in message.text and "Spoofed" not in message.text
    assert "#123456" in message.html and "Example Org" in message.html and 'alt="Assizio"' in message.html


# --------------------------------------------------------------------------- sending: SMTP
def send(db, settings, to="ann@example.org"):
    result = mail.send(db, settings.encryption_key, "test", to, {"sender_name": "Ann", "sent_at": "now"}, BRAND, ACTOR)
    db.commit()
    return result


def test_send_when_off_or_incomplete_is_not_logged(db, settings):
    result = send(db, settings)
    assert not result.ok and "switched off" in result.error and result.log_id is None
    db.add(AppSetting(key=mail.SETTINGS_KEY, value={"transport": "smtp"}))
    db.commit()
    result = send(db, settings)
    assert not result.ok and "incomplete" in result.error
    assert db.query(EmailLog).count() == 0


def test_invalid_recipient_not_sent(db, settings, fake_smtp):
    saved(db, settings, smtp_form())
    for bad in ("ann@example.org\r\nBcc: x@evil.test", "Ann <ann@example.org>", "a@b.c, d@e.f", ""):
        result = send(db, settings, bad)
        assert not result.ok and result.log_id is None
    assert fake_smtp["smtp"].calls == [] and db.query(EmailLog).count() == 0


def test_starttls_send_happens_in_order_and_is_logged(db, settings, fake_smtp):
    saved(db, settings, smtp_form())
    result = send(db, settings)
    assert result.ok and result.error is None
    smtp = fake_smtp["smtp"]
    assert smtp.names() == ["ehlo", "starttls", "ehlo", "login", "send", "close"]
    context = smtp.calls[1][1]
    assert isinstance(context, ssl.SSLContext) and context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert smtp.calls[3][1:] == ("assets@example.org", PASSWORD)
    msg, from_addr, to_addrs = smtp.calls[4][1:]
    assert from_addr == "assets@example.org" and to_addrs == ["ann@example.org"]
    assert msg["Auto-Submitted"] == "auto-generated" and msg["To"] == "ann@example.org"
    assert msg["From"] == "Asset Register <assets@example.org>" and msg["Subject"] == "Test email from Assizio"
    assert msg.is_multipart() and [p.get_content_type() for p in msg.iter_parts()] == ["text/plain", "multipart/related"]  # the HTML carries the Assizio lockup
    row = db.get(EmailLog, result.log_id)
    assert (row.status, row.transport, row.template_key, row.recipient, row.actor) == ("sent", "smtp", "test", "ann@example.org", ACTOR)
    assert row.subject == "Test email from Assizio" and row.error is None


def test_starttls_refused_never_falls_back_to_plain(db, settings, fake_smtp):
    saved(db, settings, smtp_form())
    fake_smtp["smtp"] = FakeSMTP(fail={"starttls": smtplib.SMTPNotSupportedError("STARTTLS extension not supported")})
    result = send(db, settings)
    assert not result.ok and "STARTTLS" in result.error
    assert "login" not in fake_smtp["smtp"].names() and "send" not in fake_smtp["smtp"].names()
    assert db.get(EmailLog, result.log_id).status == "failed"


def test_tls_and_plain_relay_conversations(db, settings, fake_smtp):
    saved(db, settings, smtp_form(smtp_security="tls", smtp_port="465"))
    assert send(db, settings).ok
    assert fake_smtp["smtp"].names() == ["login", "send", "close"]
    fake_smtp["smtp"] = FakeSMTP()
    saved(db, settings, smtp_form(smtp_security="none", smtp_port="25", smtp_username="", smtp_password="",
                                  clear_smtp_password="on"))
    assert send(db, settings).ok
    assert fake_smtp["smtp"].names() == ["send", "close"]


def test_default_factory_uses_smtp_ssl_only_for_tls(monkeypatch):
    # 2.50.0 (#111): the factory builds the guarded classes, which connect to the address they checked.
    made = []
    monkeypatch.setattr(mail, "GuardedSMTPSSL", lambda host, port, timeout, context: made.append(("ssl", host, port, timeout, context)))
    monkeypatch.setattr(mail, "GuardedSMTP", lambda host, port, timeout: made.append(("plain", host, port, timeout)))
    context = ssl.create_default_context()
    mail._default_smtp(mail.MailConfig(smtp_host="h", smtp_port=465, smtp_security="tls"), context)
    mail._default_smtp(mail.MailConfig(smtp_host="h", smtp_port=587, smtp_security="starttls"), context)
    assert made == [("ssl", "h", 465, mail.SMTP_TIMEOUT_SECONDS, context), ("plain", "h", 587, mail.SMTP_TIMEOUT_SECONDS)]


@pytest.mark.parametrize("step,exc,fragment", [
    ("login", smtplib.SMTPAuthenticationError(535, b"5.7.8 bad credentials"), "refused the user name or password"),
    ("send", smtplib.SMTPRecipientsRefused({"ann@example.org": (550, b"no")}), "refused the recipient"),
    ("send", smtplib.SMTPSenderRefused(553, b"not yours", "assets@example.org"), "address to send from"),
    ("ehlo", ssl.SSLCertVerificationError("certificate verify failed"), "certificate could not be checked"),
    ("ehlo", TimeoutError(), "Timed out talking to mail.example.org:587"),
    ("ehlo", ConnectionRefusedError(111, "Connection refused"), "Could not connect to mail.example.org:587"),
    ("ehlo", smtplib.SMTPServerDisconnected("gone"), "closed the connection"),
    ("ehlo", RuntimeError("odd"), "Sending failed (RuntimeError)"),
])
def test_smtp_failures_logged_with_safe_message(db, settings, fake_smtp, step, exc, fragment):
    saved(db, settings, smtp_form())
    fake_smtp["smtp"] = FakeSMTP(fail={step: exc})
    result = send(db, settings)
    assert not result.ok and fragment in result.error, result.error
    row = db.get(EmailLog, result.log_id)
    assert row.status == "failed" and row.error == result.error


def test_server_reply_echoing_the_password_is_scrubbed(db, settings, fake_smtp):
    saved(db, settings, smtp_form())
    fake_smtp["smtp"] = FakeSMTP(fail={"send": smtplib.SMTPDataError(554, f"rejected {PASSWORD}".encode())})
    result = send(db, settings)
    assert PASSWORD not in result.error and "***" in result.error and "554" in result.error
    assert PASSWORD not in db.get(EmailLog, result.log_id).error


def test_wrong_encryption_key_fails_safely(db, settings, fake_smtp):
    saved(db, settings, smtp_form())
    other = Fernet.generate_key().decode()
    result = mail.send(db, other, "test", "ann@example.org", {}, BRAND, ACTOR)
    assert not result.ok and "current ENCRYPTION_KEY" in result.error
    assert fake_smtp["smtp"].calls == []
    assert db.get(EmailLog, result.log_id).status == "failed"


def test_customised_wording_is_what_goes_out(db, settings, fake_smtp):
    saved(db, settings, smtp_form())
    assert mail.save_template(db, "test", "Ping {{ organisation }} {{ sender_name }}", "Body for {{ organisation }}", ACTOR) == []
    send(db, settings)
    msg = fake_smtp["smtp"].calls[4][1]
    assert msg["Subject"] == "Ping Example Org Ann"
    assert "Body for Example Org" in msg.get_body(("plain",)).get_content()


# --------------------------------------------------------------------------- sending: Graph
def test_graph_send_requests(db, settings, monkeypatch):
    saved(db, settings, graph_form(from_address="it+assets@example.org"))
    fake = use_http(monkeypatch, httpx.Response(202))
    result = send(db, settings)
    assert result.ok
    (token_url, token_kw), (send_url, send_kw) = fake.requests
    assert token_url == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    assert token_kw["data"]["scope"] == "https://graph.microsoft.com/.default"
    assert token_kw["data"]["grant_type"] == "client_credentials" and token_kw["data"]["client_secret"] == GRAPH_SECRET
    assert send_url == "https://graph.microsoft.com/v1.0/users/it%2Bassets@example.org/sendMail"
    assert send_kw["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert GRAPH_SECRET in send_kw["secrets_to_scrub"] and TOKEN in send_kw["secrets_to_scrub"]
    # 2.12.0: the message goes as base64 MIME (Content-Type text/plain), the same message SMTP sends.
    assert send_kw["headers"]["Content-Type"] == "text/plain" and "json" not in send_kw
    sent = email.message_from_bytes(base64.b64decode(send_kw["content"]), policy=email.policy.default)
    assert sent["To"] == "ann@example.org"
    assert sent["Subject"] == "Test email from Assizio"
    assert sent["Auto-Submitted"] == "auto-generated"
    assert "Example Org" in sent.get_body(("html",)).get_content()
    assert sent.get_body(("plain",)) is not None
    assert db.get(EmailLog, result.log_id).transport == "graph"


@pytest.mark.parametrize("response,fragments", [
    (httpx.Response(403, json={"error": {"code": "ErrorAccessDenied", "message": f"no {GRAPH_SECRET}"}}),
     ["HTTP 403 ErrorAccessDenied", "role assignment"]),
    (httpx.Response(404, json={"error": {"code": "has spaces <b>", "message": "x"}}), ["HTTP 404:", "not found"]),
    (httpx.Response(500, text="<html>oops</html>"), ["HTTP 500:"]),
])
def test_graph_refusals_logged_safely(db, settings, monkeypatch, response, fragments):
    saved(db, settings, graph_form())
    use_http(monkeypatch, response)
    result = send(db, settings)
    assert not result.ok
    for fragment in fragments:
        assert fragment in result.error, result.error
    assert GRAPH_SECRET not in result.error and TOKEN not in result.error and "<b>" not in result.error
    assert db.get(EmailLog, result.log_id).status == "failed"


def test_graph_token_refused(db, settings, monkeypatch):
    saved(db, settings, graph_form())
    fake = use_http(monkeypatch, httpx.Response(202), token_status=401)
    result = send(db, settings)
    assert not result.ok and "Token request: HTTP 401" in result.error and GRAPH_SECRET not in result.error
    assert len(fake.requests) == 1


# --------------------------------------------------------------------------- log
def test_log_keeps_one_year(db):
    now = utcnow()
    for days in (366, 364, 1):
        db.add(EmailLog(created_at=now - timedelta(days=days), template_key="test", recipient="a@example.org",
                        subject="s", transport="smtp", status="sent", actor=ACTOR))
    db.commit()
    rows = mail.recent_log(db)
    db.commit()
    assert [ (now - r.created_at).days for r in rows] == [1, 364]
    assert mail.log_count(db) == 2
    assert mail.purge_log(db, now + timedelta(days=2)) == 1


def test_send_leaves_old_rows_for_the_log_page_and_start_up_to_purge(db, settings, fake_smtp):
    saved(db, settings, smtp_form())
    db.add(EmailLog(created_at=utcnow() - timedelta(days=400), template_key="test", recipient="a@example.org",
                    subject="s", transport="smtp", status="sent", actor=ACTOR))
    db.commit()
    send(db, settings)
    assert mail.log_count(db) == 2  # #371: a send no longer runs a DELETE of its own
    mail.recent_log(db)
    assert mail.log_count(db) == 1


def test_recent_log_bounds_limit(db):
    for _ in range(3):
        db.add(EmailLog(template_key="test", recipient="a@example.org", subject="s", transport="smtp", status="sent", actor=ACTOR))
    db.commit()
    assert len(mail.recent_log(db, limit=0)) == 1
    assert len(mail.recent_log(db, limit=10_000)) == 3
    assert len(mail.recent_log(db, limit=10, offset=2)) == 1
