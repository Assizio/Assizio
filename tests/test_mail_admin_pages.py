"""Task E2 (docs/EMAIL-SPEC.md): the email wording pages and the sent email log.

Black-box tests over /admin/email/templates, /admin/email/templates/{key} (plus its reset)
and /admin/email/log: role and CSRF enforcement, unknown keys, what the list and the wording
form show (placeholders written literally, the built-in text for reference, a filled preview
that is escaped and never evaluated), how saves and resets drive the mail service, and how
the log pages, orders, escapes and retires rows. The service rules themselves are FINAL and
tested in tests/test_mail_foundation.py; here we check only that the pages drive them. Log
rows are inserted directly because the pages under test only read the log.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import EmailLog, SignInAccount, User, utcnow
from app.platform.routes.mail_admin import ALERT_EMAILS
from app.platform.services import entitlements, mail
from tests.html_query import one, text

LIST = "/admin/email/templates"
EDIT = "/admin/email/templates/test"
RESET = "/admin/email/templates/test/reset"
LOG = "/admin/email/log"
BAD_KEY = "/admin/email/templates/no-such-email"

SUBJECT = "Test email from {{ product_name }} at {{ organisation }}"
BODY = "Hello,\n\nthis checks email for {{ organisation }}.\n\n{{ sender_name }} sent it on {{ sent_at }}.\n"
SAMPLE_AT = "27 Nov 2026 10:00 UTC"  # the fixed time the wording page previews with


def wording(**overrides) -> dict[str, str]:
    """A wording submission with valid text; pass None for a field to leave it out."""
    data = {"subject": SUBJECT, "body": BODY}
    data.update({key: value for key, value in overrides.items() if value is not None})
    for key in [key for key, value in overrides.items() if value is None]:
        data.pop(key, None)
    return data


def post_wording(admin_client: TestClient, page: str = EDIT, **overrides):
    """POST a wording form, with a CSRF token, as the signed-in admin."""
    data = {**wording(**overrides), "csrf_token": admin_client.csrf_token}
    return admin_client.post(page, data=data)


def post_reset(admin_client: TestClient, page: str = RESET):
    """POST the reset form, with a CSRF token, as the signed-in admin."""
    return admin_client.post(page, data={"csrf_token": admin_client.csrf_token})


def as_role(client: TestClient, db, role: str) -> TestClient:
    """Sign the anonymous client in as a fresh viewer/editor of that role."""
    user = User(email=f"{role}@example.test", display_name=role.capitalize(), role=role, is_active=True)
    db.add(user)
    db.commit()
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def words(db) -> mail.TemplateText:
    """The wording in use for the test email, read fresh (the page committed it, not this session)."""
    db.expire_all()
    return mail.template_text(db, "test")


def add_log(db, count: int = 1, **fields) -> None:
    """Put rows straight into the send log: these pages only read it, they never write it."""
    created = utcnow()
    rows = []
    for number in range(count):
        row = EmailLog(template_key="test", recipient=f"user{number}@example.test",
                       subject=f"Test email {number}", transport="smtp", status="sent", error=None,
                       actor="admin@example.test", created_at=created - timedelta(minutes=number))
        for key, value in fields.items():
            setattr(row, key, value(recipient=row.recipient, number=number) if callable(value) else value)
        rows.append(row)
    db.add_all(rows)
    db.commit()


def recipients_in(page_text: str) -> list[str]:
    """The recipients shown on a log page, in the order the page lists them."""
    return [match for match in re.findall(r"user\d+@example\.test", page_text)]


# --------------------------------------------------------------------------- access control
@pytest.mark.parametrize("path", [LIST, EDIT, LOG])
def test_anonymous_caller_is_redirected_to_sign_in(client, path):
    response = client.get(path)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_anonymous_post_is_refused(client):
    assert client.post(EDIT, data=wording()).status_code == 403
    assert client.post(RESET, data={}).status_code == 403


@pytest.mark.parametrize("path", [LIST, EDIT, LOG])
@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_only_admins_may_open_the_pages(app, db, client, role, path):
    assert as_role(client, db, role).get(path).status_code == 403


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_only_admins_may_change_the_wording(app, db, client, role):
    caller = as_role(client, db, role)
    assert caller.post(EDIT, data={**wording(), "csrf_token": caller.csrf_token}).status_code == 403
    assert caller.post(RESET, data={"csrf_token": caller.csrf_token}).status_code == 403
    assert words(db).customised is False


def test_saving_wording_needs_the_csrf_token(db, admin_client):
    assert admin_client.post(EDIT, data=wording()).status_code == 403
    assert words(db).customised is False


def test_resetting_wording_needs_the_csrf_token(db, admin_client):
    assert post_wording(admin_client).status_code == 303
    assert admin_client.post(RESET, data={}).status_code == 403
    assert words(db).customised is True


# --------------------------------------------------------------------------- unknown keys
def test_an_unknown_email_key_gets_a_404(admin_client):
    assert admin_client.get(BAD_KEY).status_code == 404


def test_an_unknown_email_key_refuses_both_posts(db, admin_client):
    wording_form = {**wording(), "csrf_token": admin_client.csrf_token}
    assert admin_client.post(BAD_KEY, data=wording_form).status_code == 404
    reset_form = {"csrf_token": admin_client.csrf_token}
    assert admin_client.post(BAD_KEY + "/reset", data=reset_form).status_code == 404
    assert words(db).customised is False


# --------------------------------------------------------------------------- the list of emails
def test_the_list_names_each_email_and_links_to_it(admin_client):
    page = admin_client.get(LIST)
    assert page.status_code == 200
    template = mail.TEMPLATES["test"]
    assert template.name in page.text
    assert template.description in page.text
    doc = document_fromstring(page.text)
    edit = one(doc.xpath("//tbody/tr/td//a[@href=$url]", url=EDIT), "test email edit link")
    row = one(edit.xpath("ancestor::tr"), "test email row")
    assert template.name in [text(cell) for cell in row.findall("td")]
    assert "Built-in wording" in page.text
    assert "Changed" not in page.text
    tabs = one(doc.find_class("section-tabs"), "settings tabs")
    active = one(tabs.xpath(".//a[@href='/admin/email'][@aria-current='page']"), "current email tab")
    assert "active" in active.classes


def test_the_list_says_when_the_wording_is_changed(app, admin_client):
    # One row per built-in email (2.8.0 added the coverage gap alert): only the edited one changes.
    alerts = entitlements.current(app).can_read("intelligence")  # #1006: Core never sends the emails of the alerts
    listed = len(mail.TEMPLATES) - (0 if alerts else len(ALERT_EMAILS))
    assert admin_client.get(LIST).text.count("Built-in wording") == listed
    assert admin_client.get(f"{LIST}/alert_digest").status_code == (200 if alerts else 404)
    assert post_wording(admin_client).status_code == 303
    page = admin_client.get(LIST).text
    assert "Changed" in page
    assert page.count("Built-in wording") == listed - 1


# --------------------------------------------------------------------------- the wording form
def _wording_fields(page):
    form = one(document_fromstring(page).xpath("//form[@method='post'][@action=$url]", url=EDIT), "wording form")
    subject = one(form.xpath(".//input[@name='subject']"), "subject")
    assert subject.get("type") == "text" and subject.get("id") == "subject" and subject.get("maxlength") == "200"
    body = one(form.xpath(".//textarea[@name='body']"), "body")
    assert body.get("id") == "body" and body.get("rows") == "12"
    for field, label in (("subject", "Subject"), ("body", "Text")):
        assert text(one(form.xpath(".//label[@for=$field]", field=field), label)) == label
    hidden = form.xpath(".//input[@type='hidden'][@name]")
    fields = {node.get("name"): node.attrib["value"] for node in hidden}
    assert len(fields) == len(hidden) and fields.get("csrf_token")
    return {**fields, "subject": subject.attrib["value"], "body": body.text_content()}


def test_the_form_holds_the_wording_in_use_and_its_limits(admin_client):
    page = admin_client.get(EDIT)
    assert page.status_code == 200
    fields = _wording_fields(page.text)
    assert fields["subject"] == mail.TEMPLATES["test"].subject
    assert fields["body"] == mail.TEMPLATES["test"].body
    assert mail.TEMPLATES["test"].subject in page.text
    assert mail.TEMPLATES["test"].body in page.text
    assert "Save wording" in page.text
    assert fields["csrf_token"]


def test_the_saved_wording_is_what_the_form_shows_next(admin_client):
    assert post_wording(admin_client).status_code == 303
    page = admin_client.get(EDIT).text
    assert SUBJECT in page
    assert BODY in page


def test_the_form_lists_the_placeholders_this_email_can_use(admin_client):
    page = admin_client.get(EDIT).text
    for name in mail.allowed_placeholders(mail.TEMPLATES["test"]):
        assert "{{ " + name + " }}" in page, name
        # autoescape writes the apostrophes in the help text as an entity
        assert mail.PLACEHOLDER_HELP[name].replace("'", "&#39;") in page, name


def test_the_form_shows_the_builtin_wording_for_reference(admin_client):
    assert post_wording(admin_client, subject="My own subject", body="My own text.").status_code == 303
    page = admin_client.get(EDIT).text
    assert "My own subject" in page
    assert "Built-in wording" in page
    assert "Test email from {{ product_name }}" in page
    assert "If you can read this, email sending works." in page


def test_the_preview_fills_the_placeholders_this_email_declares(db, admin_client):
    """The preview is what the service would send: sample values, filled by build_message."""
    user = db.query(User).join(SignInAccount, SignInAccount.person_id == User.id).filter(SignInAccount.role == "admin").order_by(User.id).first()
    who = user.display_name or user.email
    page = admin_client.get(EDIT).text
    assert "{{ sender_name }} sent it from Admin, Email on {{ sent_at }}" in page  # the wording itself
    assert f"{who} sent it from Admin, Email on {SAMPLE_AT}" in page  # ... and the preview of it


def test_the_preview_fills_in_the_common_placeholders(admin_client):
    """Review fix: E2's own test claimed the preview left {{ product_name }} unfilled. Its count
    of two came from the subject field and the built-in reference copy; the preview is filled."""
    page = admin_client.get(EDIT).text
    doc = document_fromstring(page)
    heading = one([h for h in doc.iter("h2") if text(h) == "Preview"], "preview heading")
    assert not heading.xpath("following::node()[contains(., '{{')] | following::*/@*[contains(., '{{')]")
    subject = one([h for h in heading.xpath("following-sibling::h3") if text(h) == "Subject"], "preview subject")
    payload = one(subject.xpath("following-sibling::*[1][self::pre]"), "preview subject payload")
    assert "payload" in payload.classes and not len(payload)
    assert re.fullmatch(r"Test email from [^<{]+", text(payload))
    assert page.count("Test email from {{ product_name }}") == 2  # the subject field and the built-in copy


def test_the_preview_is_escaped_and_never_html(admin_client):
    assert post_wording(admin_client, body="Hello <b>bold</b> & goodbye").status_code == 303
    page = admin_client.get(EDIT).text
    assert "&lt;b&gt;bold&lt;/b&gt; &amp; goodbye" in page
    assert "<b>bold</b>" not in page


def test_a_saved_body_is_never_evaluated(admin_client):
    """Wording is plain text: an edit cannot run code, and the service refuses it outright."""
    response = post_wording(admin_client, subject="Answer: {{ 7*7 }}")
    assert response.status_code == 200
    assert "Unknown placeholders" in response.text
    assert "Answer: {{ 7*7 }}" in response.text
    assert "Answer: 49" not in response.text


# --------------------------------------------------------------------------- saving wording
def test_saving_valid_wording_stores_it_and_redirects(app, db, admin_client):
    response = post_wording(admin_client)
    assert response.status_code == 303 and response.headers["location"] == EDIT
    saved = words(db)
    assert saved.customised and saved.subject == SUBJECT and saved.body == BODY
    assert "Wording saved." in admin_client.get(EDIT).text
    assert "Wording saved." not in admin_client.get(EDIT).text


def test_an_unknown_placeholder_is_refused_and_the_text_kept(db, admin_client):
    response = post_wording(admin_client, body="Hello {{ owner_name }}, check this.")
    assert response.status_code == 200
    assert "Unknown placeholders" in response.text
    assert "Hello {{ owner_name }}, check this." in response.text
    assert words(db).customised is False


def test_a_multi_line_subject_is_refused_and_the_body_kept(admin_client):
    response = post_wording(admin_client, subject="Two\nlines")
    assert response.status_code == 200
    assert "The subject must be on one line." in response.text
    assert BODY in response.text


def test_an_empty_subject_or_text_is_refused(admin_client):
    empty_subject = post_wording(admin_client, subject="   ")
    assert empty_subject.status_code == 200 and "The subject cannot be empty." in empty_subject.text
    empty_body = post_wording(admin_client, body="")
    assert empty_body.status_code == 200 and "The text cannot be empty." in empty_body.text


def test_saving_the_builtin_wording_counts_as_no_change(db, admin_client):
    template = mail.TEMPLATES["test"]
    assert post_wording(admin_client, subject=template.subject, body=template.body).status_code == 303
    assert words(db).customised is False


# --------------------------------------------------------------------------- resetting wording
def test_reset_goes_back_to_the_builtin_wording(db, admin_client):
    assert post_wording(admin_client).status_code == 303
    assert words(db).customised is True
    response = post_reset(admin_client)
    assert response.status_code == 303 and response.headers["location"] == EDIT
    assert words(db).customised is False
    assert words(db).subject == mail.TEMPLATES["test"].subject
    page = admin_client.get(EDIT).text
    assert "Back to the built-in wording." in page


def test_reset_when_nothing_was_changed_says_so(admin_client):
    assert post_reset(admin_client).status_code == 303
    assert "Already the built-in wording." in admin_client.get(EDIT).text


def test_the_reset_button_only_shows_when_the_wording_is_changed(admin_client):
    page = admin_client.get(EDIT).text
    assert 'action="/admin/email/templates/test/reset"' not in page
    assert not document_fromstring(page).xpath("//*[@action=$url]", url=RESET)
    assert post_wording(admin_client).status_code == 303
    page = admin_client.get(EDIT).text
    reset = one(document_fromstring(page).xpath("//form[@action=$url]", url=RESET), "reset form")
    assert reset.get("method") == "post"
    assert reset.get("data-confirm") == "Go back to the built-in wording for this email?"
    assert 'data-confirm="Go back to the built-in wording for this email?"' in page
    assert "Back to the built-in wording" in page


# --------------------------------------------------------------------------- the send log
def test_the_log_lists_rows_newest_first_with_every_column(app, db, admin_client):
    add_log(db, template_key="test", recipient="new@example.test", subject="Newest",
            transport="graph", status="failed", error="Microsoft Graph answered HTTP 500.")
    add_log(db, recipient="old@example.test", subject="Second", created_at=utcnow() - timedelta(hours=3))
    response = admin_client.get(LOG)
    assert response.status_code == 200
    page = response.text
    assert "Sent email log" in page
    assert page.index("new@example.test") < page.index("old@example.test")
    assert "Test email" in page  # the template's own name, not the key
    assert "Microsoft 365 (Microsoft Graph)" in page and "Mail server (SMTP)" in page
    assert "Failed" in page and "Sent" in page
    assert "Microsoft Graph answered HTTP 500." in page
    assert "Kept for one year, then deleted automatically. The log never holds the text of an email." in page


def test_the_log_shows_the_time_in_the_agreed_format(app, db, admin_client):
    """The column is UTC, written the way the spec asks: 27 Nov 2026 10:00."""
    when = utcnow().replace(microsecond=0)
    add_log(db, recipient="stamp@example.test", created_at=when)
    page = admin_client.get(LOG).text
    assert "When (UTC)" in page
    assert when.strftime("%d %b %Y %H:%M") in page


def test_a_failed_row_shows_its_error_escaped(app, db, admin_client):
    add_log(db, status="failed", error="The server said <script>alert(1)</script>")
    page = admin_client.get(LOG).text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert" not in page


def test_a_key_that_is_no_longer_a_builtin_email_shows_the_key(app, db, admin_client):
    add_log(db, template_key="retired_alert", subject="An old alert")
    page = admin_client.get(LOG).text
    assert "retired_alert" in page


def _assert_next(page, url):
    pager = one(document_fromstring(page).find_class("pager"), "email log pager")
    link = one(pager.xpath(".//a[@href=$url]", url=url), "next log page")
    assert text(link) == "Next"


def test_the_log_pages_at_fifty_rows(app, db, admin_client):
    add_log(db, count=120)
    first = admin_client.get(LOG)
    assert first.status_code == 200
    assert len(recipients_in(first.text)) == 50
    assert "user0@example.test" in first.text and "user50@example.test" not in first.text
    assert "Page 1 of 3" in first.text
    assert "120 emails kept" in first.text
    _assert_next(first.text, "/admin/email/log?page=2")
    assert "Previous" not in first.text

    second = admin_client.get(LOG, params={"page": 2})
    assert len(recipients_in(second.text)) == 50
    assert "user50@example.test" in second.text and "user100@example.test" not in second.text
    assert "user0@example.test" not in second.text
    assert "Previous" in second.text
    _assert_next(second.text, "/admin/email/log?page=3")

    third = admin_client.get(LOG, params={"page": 3})
    assert len(recipients_in(third.text)) == 20
    assert "user119@example.test" in third.text
    assert "Page 3 of 3" in third.text
    assert "Next" not in third.text


@pytest.mark.parametrize("raw", ["abc", "0", "²", "-1", "1.5", ""])
def test_a_page_value_that_is_not_a_plain_number_is_page_one(app, db, admin_client, raw):
    add_log(db, count=60)
    page = admin_client.get(LOG, params={"page": raw})
    assert page.status_code == 200
    assert "user0@example.test" in page.text and "user50@example.test" not in page.text
    assert "Page 1 of 2" in page.text


def test_rows_older_than_a_year_are_not_shown(app, db, admin_client):
    add_log(db, recipient="recent@example.test")
    add_log(db, recipient="stale@example.test", created_at=utcnow() - timedelta(days=400))
    page = admin_client.get(LOG).text
    assert "recent@example.test" in page
    assert "stale@example.test" not in page
    assert "1 email kept" in page


def test_the_log_page_is_honest_when_nothing_was_sent(admin_client):
    page = admin_client.get(LOG).text
    assert "No emails have been sent yet." in page
    assert "0 emails kept" in page
    assert "Page 1 of 1" in page


# --------------------------------------------------------------------------- render then submit
def test_a_real_submit_of_the_rendered_form_saves_the_wording(app, db, admin_client):
    """The review rule: render the page, submit the form it rendered, check the effect."""
    page = admin_client.get(EDIT)
    assert page.status_code == 200
    submitted = _wording_fields(page.text)
    submitted["subject"] += " (checked)"
    submitted["body"] += "\nThanks.\n"
    response = admin_client.post(EDIT, data=submitted)
    assert response.status_code == 303, response.text
    saved = words(db)
    assert saved.customised and saved.subject.endswith("(checked)") and saved.body.endswith("Thanks.\n")
