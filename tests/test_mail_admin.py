"""Task E1 (docs/EMAIL-SPEC.md): the /admin/email settings page and the test email.

Black-box tests over the admin page: role and CSRF enforcement, what the form shows
(status, the four fieldsets, the secrets' help text, the Microsoft 365 setup steps, the
wording and log links), that the SMTP password and the Graph client secret can be entered
but never read back, and that the test send drives the mail service correctly. The service
rules themselves are FINAL and tested in tests/test_mail_foundation.py; here we check only
that the page drives them. FakeSMTP and FakeHttp are the foundation's stand-ins: no test
reaches a real mail server or Microsoft.
"""
from __future__ import annotations

import smtplib

import httpx
import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.models import AppSetting, EmailLog, User
from app.platform.services import mail
from tests.html_query import legend_texts, one, text

PASSWORD = "smtp-pass-0123456789-secret"
GRAPH_SECRET = "graph~client~secret~0123456789"
TOKEN = "eyJ0b2...zdHM"
TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-aaaaaaaaaaaa"
ADMIN_EMAIL = "admin@example.test"
PAGE = "/admin/email"
EDIT_PAGE = "/admin/email/edit"  # DDR-017: the summary reads the settings; this page changes them
TEST_PAGE = "/admin/email/test"


def _mail_form(page: str, action: str = PAGE) -> HtmlElement:
    return one(document_fromstring(page).xpath("//form[@method='post'][@action=$url]", url=action), action)


def smtp_form(**overrides) -> dict[str, str]:
    """A complete valid SMTP submission; pass None for a field to leave it out."""
    data = {"transport": "smtp", "from_address": "assets@example.org", "from_name": "Asset Register",
            "smtp_host": "mail.example.org", "smtp_port": "587", "smtp_security": "starttls",
            "smtp_username": "assets@example.org", "smtp_password": PASSWORD}
    return _apply(data, overrides)


def graph_form(**overrides) -> dict[str, str]:
    """A complete valid Microsoft 365 submission."""
    data = {"transport": "graph", "from_address": "assets@example.org", "from_name": "",
            "graph_tenant_id": TENANT, "graph_client_id": CLIENT, "graph_client_secret": GRAPH_SECRET}
    return _apply(data, overrides)


def _apply(data: dict[str, str], overrides: dict) -> dict[str, str]:
    data.update({k: v for k, v in overrides.items() if v is not None})
    for key in [k for k, v in overrides.items() if v is None]:
        data.pop(key, None)
    return data


def post(admin_client: TestClient, page: str = PAGE, **overrides):
    """POST a settings form, with a CSRF token, as the signed-in admin."""
    builder = graph_form if overrides.get("transport") == "graph" else smtp_form
    return admin_client.post(page, data={**builder(**overrides), "csrf_token": admin_client.csrf_token})


def post_test(admin_client: TestClient, **data: str):
    """POST the test-email form, with a CSRF token, as the signed-in admin."""
    return admin_client.post(TEST_PAGE, data={**data, "csrf_token": admin_client.csrf_token})


def as_role(client: TestClient, db, role: str) -> TestClient:
    """Sign the anonymous client in as a fresh viewer/editor of that role."""
    user = User(email=f"{role}@example.test", display_name=role.capitalize(), role=role, is_active=True)
    db.add(user)
    db.commit()
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def stored(db) -> mail.MailConfig:
    """The stored settings, read fresh (the page's session committed them, not this one)."""
    db.expire_all()
    return mail.load(db)


def log_rows(db) -> list[EmailLog]:
    db.expire_all()
    return db.query(EmailLog).order_by(EmailLog.id).all()


# --------------------------------------------------------------------------- access control
def test_anonymous_caller_is_redirected_to_login(client):
    response = client.get(PAGE)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_anonymous_post_is_refused(client):
    assert client.post(PAGE, data=smtp_form()).status_code == 403
    assert client.post(TEST_PAGE, data={}).status_code == 403


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_only_admins_may_open_the_page(app, db, client, role):
    c = as_role(client, db, role)
    assert c.get(PAGE).status_code == 403


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_only_admins_may_save_the_settings(app, db, client, role):
    c = as_role(client, db, role)
    assert c.post(PAGE, data={**smtp_form(), "csrf_token": c.csrf_token}).status_code == 403
    assert stored(db).transport == "off"


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_only_admins_may_send_a_test_email(app, db, client, role):
    c = as_role(client, db, role)
    assert c.post(TEST_PAGE, data={"to": "someone@example.org", "csrf_token": c.csrf_token}).status_code == 403
    assert log_rows(db) == []


def test_post_needs_the_csrf_token(admin_client):
    assert admin_client.post(PAGE, data=smtp_form()).status_code == 403


def test_post_test_needs_the_csrf_token(db, admin_client):
    assert admin_client.post(TEST_PAGE, data={"to": "someone@example.org"}).status_code == 403
    assert log_rows(db) == []


# --------------------------------------------------------------------------- saving
def test_valid_smtp_save_stores_the_settings(app, db, admin_client):
    response = post(admin_client)
    assert response.status_code == 303 and response.headers["location"] == PAGE
    config = stored(db)
    assert config.ready and config.transport == "smtp" and config.has_smtp_password
    assert (config.from_address, config.from_name, config.smtp_host, config.smtp_port) == (
        "assets@example.org", "Asset Register", "mail.example.org", 587)
    assert config.smtp_security == "starttls" and config.smtp_username == "assets@example.org"


def test_graph_save_stores_the_ids_and_the_secret(app, db, admin_client):
    response = post(admin_client, transport="graph")
    assert response.status_code == 303
    config = stored(db)
    assert config.ready and config.transport == "graph" and config.has_graph_secret
    assert config.graph_tenant_id == TENANT and config.graph_client_id == CLIENT


def test_blank_port_takes_the_default_for_the_security(app, db, admin_client):
    assert post(admin_client, smtp_port="", smtp_security="tls").status_code == 303
    assert stored(db).smtp_port == 465


def test_success_redirects_once_and_flashes(admin_client):
    assert post(admin_client).status_code == 303
    page = admin_client.get(PAGE)
    assert page.status_code == 200
    assert "Email settings saved." in page.text
    assert "Email settings saved." not in admin_client.get(PAGE).text


def test_status_line_shows_the_way_of_sending_after_save(admin_client):
    def sending(page):
        return text(one(document_fromstring(page).xpath("//section[@aria-labelledby='email-sending-title']"), "Sending"))

    assert "Method Off" in sending(admin_client.get(PAGE).text)
    assert post(admin_client).status_code == 303
    summary = sending(admin_client.get(PAGE).text)
    assert "Method Mail server (SMTP)" in summary and "Address to send from assets@example.org" in summary
    assert "Password Set" in summary and PASSWORD not in summary


def test_refused_save_rerenders_with_the_message_and_the_submitted_host(admin_client):
    response = post(admin_client, smtp_host="https://mail.example.org", graph_client_secret=GRAPH_SECRET)
    assert response.status_code == 200
    alerts = document_fromstring(response.text).xpath("//*[@role='alert']")
    assert any("errors" in alert.classes and "host name or an IP address" in text(alert) for alert in alerts)
    form = _mail_form(response.text)
    assert form.xpath(".//input[@name='smtp_host']/@value") == ["https://mail.example.org"]
    assert form.xpath(".//input[@name='from_address']/@value") == ["assets@example.org"]


def test_refused_save_keeps_the_chosen_security(admin_client):
    """Review fix: the security select was not refilled after a refused save."""
    response = post(admin_client, smtp_host="https://mail.example.org", smtp_security="tls")
    assert response.status_code == 200
    form = _mail_form(response.text)
    assert form.xpath(".//select[@name='smtp_security']//option[@selected]/@value") == ["tls"]
    assert not document_fromstring(response.text).xpath("//option[@value='starttls'][@selected]")


def test_smtp_security_uses_short_choices_and_keeps_the_full_summary(admin_client):
    assert post(admin_client, smtp_security="none", smtp_username="", smtp_password="").status_code == 303
    assert mail.SMTP_SECURITY_LABELS["none"] in admin_client.get(PAGE).text

    edit = admin_client.get(EDIT_PAGE)
    refused = post(admin_client, smtp_security="none")  # a user name requires encryption
    for response in (edit, refused):
        assert response.status_code == 200
        form = _mail_form(response.text)
        choices = form.xpath(".//select[@name='smtp_security']/option")
        assert [(option.get("value"), text(option)) for option in choices] == [
            ("starttls", "STARTTLS (usually port 587)"),
            ("tls", "Implicit TLS (usually 465)"),
            ("none", "None (internal relay, no login)"),
        ]
        assert [option.get("value") for option in choices if "selected" in option.attrib] == ["none"]
    assert "A connection without encryption cannot use a user name and password" in refused.text


def test_refused_save_keeps_nothing_and_never_shows_the_secrets(db, admin_client):
    response = post(admin_client, smtp_host="not a host", graph_client_secret=GRAPH_SECRET)
    assert response.status_code == 200
    assert PASSWORD not in response.text and GRAPH_SECRET not in response.text
    assert "gAAAAA" not in response.text  # Fernet token prefix, in case an encrypted value leaked
    assert stored(db).transport == "off"


# --------------------------------------------------------------------------- the secrets are write-only
def test_the_page_never_shows_a_secret_or_its_encrypted_value(app, db, admin_client):
    assert post(admin_client, graph_client_secret=GRAPH_SECRET).status_code == 303
    page = admin_client.get(PAGE).text
    assert PASSWORD not in page and GRAPH_SECRET not in page
    db.expire_all()
    for key in (mail.SMTP_PASSWORD_KEY, mail.GRAPH_SECRET_KEY):
        encrypted = str(db.get(AppSetting, key).value)
        assert encrypted and encrypted not in page


def test_the_stored_secrets_say_so_and_the_password_input_stays_empty(admin_client):
    assert post(admin_client, graph_client_secret=GRAPH_SECRET).status_code == 303
    page = admin_client.get(EDIT_PAGE).text
    assert "A password is stored. Leave blank to keep it." in page
    assert "A client secret is stored. Leave blank to keep it." in page
    form = _mail_form(page)
    for name in ("smtp_password", "graph_client_secret"):
        field = one(form.xpath(".//input[@name=$name]", name=name), name)
        assert field.get("type") == "password" and field.get("autocomplete") == "new-password"
        assert "value" not in field.attrib


def test_the_remove_checkbox_only_appears_when_a_password_is_stored(admin_client):
    page = admin_client.get(EDIT_PAGE).text
    assert not document_fromstring(page).xpath("//*[@name='clear_smtp_password']")
    assert "The password is encrypted with the server key and is never shown again." in page
    assert post(admin_client).status_code == 303
    page = admin_client.get(EDIT_PAGE).text
    assert _mail_form(page).xpath(".//input[@type='checkbox'][@name='clear_smtp_password']")
    assert "Remove the stored password" in page
    assert "A password is stored. Leave blank to keep it." in page


def test_the_remove_checkbox_clears_the_stored_password(app, db, admin_client):
    assert post(admin_client).status_code == 303
    assert stored(db).has_smtp_password
    assert post(admin_client, smtp_username="", smtp_password="", clear_smtp_password="on").status_code == 303
    assert stored(db).has_smtp_password is False
    assert "A password is stored." not in admin_client.get(PAGE).text


def test_entering_a_new_password_and_removing_together_is_refused(admin_client):
    assert post(admin_client).status_code == 303
    response = post(admin_client, clear_smtp_password="on")
    assert response.status_code == 200
    assert "not both" in response.text
    assert _mail_form(response.text).xpath(".//input[@type='checkbox'][@name='clear_smtp_password'][@checked]")


# --------------------------------------------------------------------------- the test email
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


def test_blank_to_sends_the_test_to_the_signed_in_admin(app, db, admin_client, fake_smtp):
    assert post(admin_client).status_code == 303
    response = post_test(admin_client, to="")
    assert response.status_code == 303 and response.headers["location"] == PAGE
    assert fake_smtp["smtp"].names() == ["ehlo", "starttls", "ehlo", "login", "send", "close"]
    msg, from_addr, to_addrs = fake_smtp["smtp"].calls[4][1:]
    assert from_addr == "assets@example.org" and to_addrs == [ADMIN_EMAIL]
    assert msg["To"] == ADMIN_EMAIL and msg["Subject"].startswith("Test email from")
    rows = log_rows(db)
    assert len(rows) == 1
    assert (rows[0].status, rows[0].transport, rows[0].template_key) == ("sent", "smtp", "test")
    assert (rows[0].recipient, rows[0].actor, rows[0].error) == (ADMIN_EMAIL, ADMIN_EMAIL, None)
    page = admin_client.get(PAGE).text
    assert f"Test email sent to {ADMIN_EMAIL}. Check that it arrived." in page
    assert "Microsoft accepted it for delivery." not in page


def test_a_given_address_is_the_one_used_and_flashed(app, db, admin_client, fake_smtp):
    assert post(admin_client).status_code == 303
    assert post_test(admin_client, to="someone@example.org").status_code == 303
    assert fake_smtp["smtp"].calls[4][3] == ["someone@example.org"]
    assert [r.recipient for r in log_rows(db)] == ["someone@example.org"]
    assert "Test email sent to someone@example.org. Check that it arrived." in admin_client.get(PAGE).text


def test_a_failed_send_flashes_and_keeps_a_failed_log_row(app, db, admin_client, fake_smtp):
    assert post(admin_client).status_code == 303
    fake_smtp["smtp"] = FakeSMTP(fail={"login": smtplib.SMTPAuthenticationError(535, b"5.7.8 bad credentials")})
    assert post_test(admin_client, to="someone@example.org").status_code == 303
    rows = log_rows(db)
    assert len(rows) == 1 and rows[0].status == "failed"
    assert "refused the user name or password" in rows[0].error and PASSWORD not in rows[0].error
    page = admin_client.get(PAGE).text
    assert "The test email was not sent:" in page and "refused the user name or password" in page
    assert PASSWORD not in page


def test_a_test_send_when_off_flashes_the_switched_off_text(app, db, admin_client):
    response = post_test(admin_client, to="someone@example.org")
    assert response.status_code == 303 and response.headers["location"] == PAGE
    page = admin_client.get(PAGE).text
    assert "The test email was not sent:" in page and "switched off" in page
    assert log_rows(db) == []


def test_an_invalid_recipient_is_refused_without_a_log_row(app, db, admin_client, fake_smtp):
    assert post(admin_client).status_code == 303
    assert post_test(admin_client, to="Ann <someone@example.org>").status_code == 303
    assert "That is not a plain email address." in admin_client.get(PAGE).text
    assert fake_smtp["smtp"].calls == [] and log_rows(db) == []


def test_a_graph_test_send_says_microsoft_accepted_it(app, db, admin_client, monkeypatch):
    assert post(admin_client, transport="graph").status_code == 303
    fake = use_http(monkeypatch, httpx.Response(202))
    assert post_test(admin_client, to="someone@example.org").status_code == 303
    assert len(fake.requests) == 2  # the token request, then sendMail
    page = admin_client.get(PAGE).text
    assert "Test email sent to someone@example.org. Check that it arrived." in page
    assert "Microsoft accepted it for delivery." in page
    assert log_rows(db)[0].transport == "graph"


def test_the_test_form_hides_when_the_settings_are_incomplete(admin_client):
    page = admin_client.get(PAGE).text
    assert "A test email can be sent once the sending settings are complete" in page
    assert not document_fromstring(page).xpath("//*[@action=$url or @name='to']", url=TEST_PAGE)


# --------------------------------------------------------------------------- what the page shows
def test_the_form_carries_every_field_and_the_setup_steps(admin_client):
    page = admin_client.get(EDIT_PAGE).text
    form = _mail_form(page)
    for name in ("transport", "from_address", "from_name", "smtp_host", "smtp_port", "smtp_security",
                 "smtp_username", "smtp_password", "graph_tenant_id", "graph_client_id",
                 "graph_client_secret"):
        assert form.xpath(".//*[@name=$name]", name=name), name
    headings = legend_texts(page)
    for legend in ("How to send", "Sender", "Used only with a mail server (SMTP)",
                   "Used only with Microsoft 365 (Microsoft Graph)"):
        assert legend in headings, legend
    for key, label in (("off", "Off"), ("smtp", "Mail server (SMTP)"), ("graph", "Microsoft 365 (Microsoft Graph)")):
        radio = one(form.xpath(".//input[@type='radio'][@name='transport'][@value=$key]", key=key), key)
        assert text(one(form.xpath(".//label[@for=$id]", id=radio.get("id")), label)) == label
    for help_text in ("With Microsoft 365 this is the mailbox the register sends as.",
                      "Shown with mail server (SMTP) sending. Microsoft 365 shows the mailbox's own name.",
                      "Leave blank for the usual port for the security setting.",
                      "Leave blank for a relay that does not ask for a sign-in."):
        assert help_text in page, help_text
    assert form.xpath(".//input[@name='smtp_port'][@type='number'][@min='1'][@max='65535']")
    assert "Save changes" in text(form)
    assert form.xpath(".//a[@href=$url][normalize-space()='Cancel']", url=PAGE)
    summary = document_fromstring(admin_client.get(PAGE).text)
    title = one([s for s in summary.xpath("//details/summary") if "Setting up Microsoft 365" in text(s)],
                "Microsoft 365 setup")
    steps = one(title.getparent().xpath(".//ol"), "setup steps")
    for step in ("single-tenant application in Microsoft Entra ID",
                 "Do not add the Mail.Send permission in Entra",
                 "Application Mail.Send",
                 "the mailbox as the address to send from"):
        assert step in text(steps), step


def test_the_wording_and_log_links_are_on_the_page(admin_client):
    page = admin_client.get(PAGE).text
    doc = document_fromstring(page)
    for href, label in (("/admin/email/templates", "Change the wording of the emails"),
                        ("/admin/email/log", "Sent email log")):
        assert any(text(a) == label for a in doc.xpath("//a[@href=$url]", url=href))


def test_the_nav_highlights_email(admin_client):
    links = document_fromstring(admin_client.get(PAGE).text).xpath("//a[@href=$url]", url=PAGE)
    assert any("active" in link.classes for link in links)


def test_the_ready_page_offers_the_test_form(admin_client):
    assert post(admin_client).status_code == 303
    page = admin_client.get(PAGE).text
    form = _mail_form(page, TEST_PAGE)
    recipient = one(form.xpath(".//input[@type='email'][@name='to']"), "test recipient")
    assert recipient.get("placeholder") == ADMIN_EMAIL
    assert "Leave blank to send it to yourself." in page
    assert "Send a test email" in page


# --------------------------------------------------------------------------- render then submit
def test_a_real_submit_of_the_rendered_form_saves(app, db, admin_client):
    """The review rule: render the page, submit the form it rendered, check the effect."""
    page = admin_client.get(EDIT_PAGE)
    assert page.status_code == 200
    form = _mail_form(page.text)
    hidden = {node.get("name"): node.get("value") for node in form.xpath(".//input[@type='hidden'][@name][@value]")}
    assert "csrf_token" in hidden
    data = {**hidden, "transport": "smtp", "from_address": "assets@example.org",
            "from_name": "Asset Register", "smtp_host": "mail.example.org", "smtp_port": "587",
            "smtp_security": "starttls", "smtp_username": "assets@example.org",
            "smtp_password": PASSWORD}
    response = admin_client.post(PAGE, data=data)
    assert response.status_code == 303, response.text
    assert stored(db).smtp_host == "mail.example.org" and stored(db).has_smtp_password
