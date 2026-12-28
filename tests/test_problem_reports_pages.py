"""Page tests for reporting a problem and asking for a feature (2.36.0, docs/PROBLEM-REPORTS-SPEC.md).

These cover the pages people see: the report form, My reports, the feature requests list, the admin's
read-only list, the account menu link, the help articles and the support pages; plus the CSS block, the
smoke script and the smoke runner entry, in the style of tests/test_whats_new_pages.py.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import models
from app.platform.services import problem_reports as pr
from app.platform.services import support_access as sa
from app.platform.services import totp
from tests.html_query import one, text
from tests.template_files import TemplateTree
from tests.test_support_access import _csrf_token, _post_form

ROOT = Path(__file__).resolve().parents[1]
CSS = ROOT / "app" / "static" / "css" / "app.css"
TEMPLATES = TemplateTree()
SMOKE = ROOT / "scripts" / "smoke-problem-reports.sh"
RUN_SMOKES = ROOT / "dev" / "probes" / "run-smokes.sh"
CSS_BLOCK_START = "/* ---------- Problem reports, feature requests and support access (2.36.0) ---------- */"
PRINT_START = "/* ---------- Print ---------- */"
PASSWORD = "***" + " sign-in " + "passphrase"  # built in parts so the value stays out of the file text
INTAKE = {"problem_intake_url": "https://intake.example.test", "problem_intake_key": "k" * 40}


# ------------------------------------------------------------------ helpers
def _user(db, email, role="viewer", name="Pat Page"):
    user = models.User(email=email, display_name=name, role=role, is_active=True)
    db.add(user)
    db.commit()
    return user


def _assert_kind(page, selected):
    form = _post_form(page, "/report")
    for value, label in (("problem", "Problem report"), ("feature", "Feature request")):
        radio = one(form.xpath(".//input[@name='kind' and @value=$value]", value=value), label)
        assert radio.get("type") == "radio" and ("checked" in radio.attrib) == (value == selected)
        labels = radio.xpath("ancestor::label[not(@for)]")
        if radio.get("id"):
            labels += form.xpath(".//label[@for=$id]", id=radio.get("id"))
        assert text(one(labels, label)) == label


def _assert_badge(heading, label, tone):
    badge = one([node for node in heading.iterdescendants() if "badge" in node.classes], "status badge")
    states = {"ok", "warn", "bad", "info", "muted", "status-next", "status-planned"}
    assert states.intersection(badge.classes) == {tone}
    assert text(badge) == label


def _assert_report_tab(page, href, label):
    nav = one(document_fromstring(page).xpath("//nav[@aria-label='Kind of report']"), "report tabs")
    current = one(nav.xpath(".//a[@aria-current='page']"), "current report tab")
    assert current.get("href") == href and "active" in current.classes and text(current) == label


def _client(app, db, role="viewer", email=None):
    """A signed-in register session, with support access on and the csrf token its first page rendered."""
    app.state.settings = replace(app.state.settings, support_access=True)
    user = _user(db, email or f"pages-{role}@example.test", role=role)
    client = TestClient(app, follow_redirects=False)
    assert client.post(f"/test/sign-in/{user.id}").status_code == 200
    client.csrf_token = _csrf_token(client.get("/my-reports").text, "/logout")
    return user, client


def _make(db, app, user, kind="problem", title="", body="It broke badly.", page="/assets", settings=None):
    report, errors = pr.create(db, user, kind, title, body, page, settings or app.state.settings)
    assert not errors, errors
    db.commit()
    return report


def _support(app, db, email="help@support.test"):
    """Support access on, one operator, and a signed-in support session."""
    app.state.settings = replace(app.state.settings, support_access=True)
    op, uri = sa.add_operator(db, email, "Pat Support", PASSWORD, app.state.settings.encryption_key, 12)
    db.commit()
    secret = totp.from_base32(parse_qs(urlparse(uri).query)["secret"][0])
    client = TestClient(app, follow_redirects=False)
    code = totp.code_at(secret, totp.step_at(time.time()))
    token = _csrf_token(client.get("/support/login").text, "/support/login")
    response = client.post("/support/login", data={"csrf_token": token,
                                                   "email": email, "password": PASSWORD, "code": code})
    assert response.status_code == 303, response.text[:300]
    client.csrf_token = _csrf_token(client.get("/support/reports").text, "/support/logout")
    return client


def _reply(db, report, body="We fixed it.", label="Support (Pat Support)"):
    db.add(models.ProblemReply(report_id=report.id, body=body, author_label=label))
    db.commit()


# ------------------------------------------------------------------ the report form
@pytest.mark.parametrize("role", ["staff", "viewer", "editor", "admin"])
def test_the_report_form_opens_for_every_level(app, db, role):
    _, client = _client(app, db, role)
    assert client.get("/report?from=/assets").status_code == 200


def test_the_form_shows_the_page_it_came_from(app, db):
    _, client = _client(app, db)
    page = client.get("/report?from=%2Fassets%3Fq%3Dsecret").text
    assert "Page: /assets" in page
    origin = one(_post_form(page, "/report").xpath(".//input[@name='from']"), "originating page")
    assert origin.get("type") == "hidden" and origin.get("value") == "/assets"
    assert "secret" not in page  # the query string is dropped before the form renders


def test_the_form_offers_both_kinds(app, db):
    _, client = _client(app, db)
    page = client.get("/report").text
    _assert_kind(page, "problem")
    assert not document_fromstring(page).xpath("//*[@value='feature' and @checked]")
    feature = client.get("/report?kind=feature").text
    _assert_kind(feature, "feature")


def test_the_form_wording(app, db, monkeypatch):
    monkeypatch.setenv("HOSTED_MODE", "on")
    _, client = _client(app, db)
    page = client.get("/report").text
    assert text(one(document_fromstring(page).xpath("//h1"), "page title")) == "Report a problem or ask for a feature"
    assert "What happened, or what you need" in page
    assert "For a feature request: a few words naming it." in page
    assert "Up to 4,000 characters." in page
    assert "We see what you write here, the page you came from, the version and the time. " \
           "Nothing you had typed on that page is included." in page
    assert "you can add your name to one instead of writing it again" in page
    monkeypatch.delenv("HOSTED_MODE")  # #1006: on the organisation's own server the reports do not come to us
    page = client.get("/report").text
    assert "The support accounts on this register read every report" in page
    assert "The support accounts see what you write here, the page you came from, the version and the time." in page
    assert "We see" not in page and "We read" not in page


def test_a_problem_without_a_description_is_refused(app, db):
    _, client = _client(app, db)
    response = client.post("/report", data={"csrf_token": client.csrf_token, "kind": "problem", "body": "",
                                            "from": "/assets"})
    assert response.status_code == 400
    assert "Say what happened or what you need." in response.text
    assert "aria-invalid" in response.text


def test_a_feature_request_needs_a_title(app, db):
    _, client = _client(app, db)
    response = client.post("/report", data={"csrf_token": client.csrf_token, "kind": "feature", "title": "",
                                            "body": "Something new please.", "from": "/assets"})
    assert response.status_code == 400
    assert "Give the feature request a short title." in response.text


def test_answers_that_are_too_long_are_refused(app, db):
    _, client = _client(app, db)
    response = client.post("/report", data={"csrf_token": client.csrf_token, "kind": "problem",
                                            "body": "x" * (pr.MAX_TEXT + 1), "from": "/assets"})
    assert response.status_code == 400 and f"Keep it to {pr.MAX_TEXT} characters." in response.text
    response = client.post("/report", data={"csrf_token": client.csrf_token, "kind": "feature",
                                            "title": "t" * (pr.MAX_TITLE + 1), "body": "Fine.", "from": "/assets"})
    assert response.status_code == 400 and f"Keep the title to {pr.MAX_TITLE} characters." in response.text


def test_the_hour_limit_shows_as_one_line(app, db):
    user, client = _client(app, db)
    for _ in range(pr.PER_PERSON_HOUR):
        _make(db, app, user)
    response = client.post("/report", data={"csrf_token": client.csrf_token, "kind": "problem", "body": "Again.",
                                            "from": "/assets"})
    assert response.status_code == 400 and pr.LIMIT_MESSAGE in response.text


def test_sending_a_problem_lands_on_my_reports(app, db):
    _, client = _client(app, db)
    response = client.post("/report", data={"csrf_token": client.csrf_token, "kind": "problem",
                                            "body": "Smoke problem report", "from": "/assets"})
    assert response.status_code == 303 and response.headers["location"] == "/my-reports"
    assert "Thank you. Problem report" in client.get("/my-reports").text


def test_sending_a_feature_lands_on_feature_requests(app, db):
    _, client = _client(app, db)
    response = client.post("/report", data={"csrf_token": client.csrf_token, "kind": "feature",
                                            "title": "Smoke feature", "body": "Please add it.", "from": "/assets"})
    assert response.status_code == 303 and response.headers["location"] == "/feature-requests"


def test_the_form_sends_with_the_token_it_was_rendered_with(app, db):
    """Fill the page the server rendered and post that form: its csrf input must be the working one."""
    _, client = _client(app, db)
    rendered = client.get("/report?from=/assets").text
    token = _csrf_token(rendered, "/report", first=True)
    response = client.post("/report", data={"csrf_token": token, "kind": "problem", "body": "Token test.",
                                            "from": "/assets"})
    assert response.status_code == 303


@pytest.mark.parametrize("name", ["report_form.html", "feature_requests.html", "support_login.html",
                                  "support_report.html", "support_base.html"])
def test_every_post_form_in_the_new_templates_carries_a_csrf(name):
    html = (TEMPLATES / name).read_text(encoding="utf-8")
    forms = re.findall(r"<form\b[^>]*>", html)
    assert forms and all("csrf_token" in html[html.index(form):html.index(form) + 400] for form in forms)


# ------------------------------------------------------------------ my reports
def test_my_reports_shows_only_your_own(app, db):
    me, client = _client(app, db, email="me@example.test")
    other = _user(db, "other@example.test")
    _make(db, app, me, body="Mine alone.")
    _make(db, app, other, body="Someone else's.")
    page = client.get("/my-reports").text
    assert "Mine alone." in page and "Someone else's." not in page


def test_my_reports_shows_the_feature_title(app, db):
    user, client = _client(app, db)
    _make(db, app, user, kind="feature", title="Dark mode", body="Please.")
    assert "Feature request 1: Dark mode" in client.get("/my-reports").text


def test_my_reports_shows_the_page_line_and_badge(app, db):
    user, client = _client(app, db)
    report = _make(db, app, user, body="It broke on the assets page.", page="/assets")
    page = client.get("/my-reports").text
    assert "Page /assets" in page
    heading = one(document_fromstring(page).xpath("//*[@id=$id]//h2", id=f"report-{report.id}"), "report title")
    _assert_badge(heading, "Open", "info")


@pytest.mark.parametrize("status,label,tone", [("open", "Open", "info"), ("answered", "Answered", "ok"),
                                               ("closed", "Closed", "muted")])
def test_my_reports_marks_each_status(app, db, status, label, tone):
    user, client = _client(app, db)
    report = _make(db, app, user)
    report.status = status
    db.commit()
    doc = document_fromstring(client.get("/my-reports").text)
    heading = one(doc.xpath("//*[@id=$id]//h2", id=f"report-{report.id}"), "report title")
    _assert_badge(heading, label, tone)


def test_my_reports_shows_replies_with_their_author(app, db):
    user, client = _client(app, db)
    report = _make(db, app, user, body="The export failed.")
    _reply(db, report, body="We fixed the export.", label="Support (Pat Support)")
    page = client.get("/my-reports").text
    assert "We fixed the export." in page and "Support (Pat Support)" in page


def test_my_reports_keeps_line_breaks_and_escapes(app, db):
    user, client = _client(app, db)
    _make(db, app, user, body="Line one\nLine two <b>bold</b> & more")
    page = client.get("/my-reports").text
    body = one(document_fromstring(page).find_class("pr-text"), "report body")
    assert body.text_content() == "Line one\nLine two <b>bold</b> & more"
    assert "Line two &lt;b&gt;bold&lt;/b&gt; &amp; more" in page


def test_my_reports_says_when_there_is_nothing_yet(app, db):
    _, client = _client(app, db)
    page = client.get("/my-reports").text
    assert "You have not sent a report yet." in page
    empty = one(document_fromstring(page).find_class("empty"), "empty reports")
    assert text(one(empty.xpath(".//a[@href='/report']"), "report link")) == "Report a problem"


# ------------------------------------------------------------------ feature requests
def test_the_feature_page_lists_only_feature_requests(app, db):
    user, client = _client(app, db)
    _make(db, app, user, kind="feature", title="Dark mode", body="Please.")
    _make(db, app, user, body="A plain problem body.")
    page = client.get("/feature-requests").text
    assert "Dark mode" in page and "A plain problem body." not in page


def test_each_request_has_the_anchor_the_redirect_targets(app, db):
    user, client = _client(app, db)
    report = _make(db, app, user, kind="feature", title="Dark mode", body="Please.")
    doc = document_fromstring(client.get("/feature-requests").text)
    request = one(doc.xpath("//*[@id=$id]", id=f"request-{report.id}"), "feature request")
    assert text(one(request.xpath(".//h2"), "request title")).startswith("Dark mode ")


def test_the_count_reads_right(app, db):
    asker, _ = _client(app, db, email="asker@example.test")
    fan, fan_client = _client(app, db, email="fan@example.test")
    report = _make(db, app, asker, kind="feature", title="Dark mode", body="Please.")
    assert "1 person wants this" in fan_client.get("/feature-requests").text
    fan_client.post(f"/feature-requests/{report.id}/support", data={"csrf_token": fan_client.csrf_token})
    assert "2 people want this" in fan_client.get("/feature-requests").text


def test_the_asker_sees_their_own_line_and_no_button(app, db):
    asker, client = _client(app, db)
    _make(db, app, asker, kind="feature", title="Dark mode", body="Please.")
    page = client.get("/feature-requests").text
    assert "You asked for this." in page
    assert "I want this too" not in page and "Take my name off" not in page


def test_the_button_marks_a_name_already_on_it(app, db):
    asker, _ = _client(app, db, email="asker@example.test")
    fan, fan_client = _client(app, db, email="fan@example.test")
    report = _make(db, app, asker, kind="feature", title="Dark mode", body="Please.")
    assert "I want this too" in fan_client.get("/feature-requests").text
    fan_client.post(f"/feature-requests/{report.id}/support", data={"csrf_token": fan_client.csrf_token})
    page = fan_client.get("/feature-requests").text
    form = _post_form(page, f"/feature-requests/{report.id}/support")
    button = one(form.xpath(".//button[@type='submit']"), "remove support")
    assert {"btn", "secondary"} <= button.classes and text(button) == "Take my name off"


def test_a_closed_request_offers_nothing(app, db):
    asker, _ = _client(app, db, email="asker@example.test")
    _, fan_client = _client(app, db, email="fan@example.test")
    report = _make(db, app, asker, kind="feature", title="Dark mode", body="Please.")
    report.status = pr.STATUS_CLOSED
    db.commit()
    page = fan_client.get("/feature-requests").text
    assert "I want this too" not in page and "Take my name off" not in page


def test_pressing_the_button_adds_and_takes_the_name_with_a_jump(app, db):
    asker, _ = _client(app, db, email="asker@example.test")
    fan, fan_client = _client(app, db, email="fan@example.test")
    report = _make(db, app, asker, kind="feature", title="Dark mode", body="Please.")
    response = fan_client.post(f"/feature-requests/{report.id}/support", data={"csrf_token": fan_client.csrf_token})
    assert response.status_code == 303
    assert response.headers["location"] == f"/feature-requests#request-{report.id}"
    assert "Your name is added to this feature request." in fan_client.get("/feature-requests").text
    fan_client.csrf_token = _csrf_token(fan_client.get("/feature-requests").text,
                                        f"/feature-requests/{report.id}/support")
    response = fan_client.post(f"/feature-requests/{report.id}/support", data={"csrf_token": fan_client.csrf_token})
    assert response.status_code == 303
    assert "Your name is taken off this feature request." in fan_client.get("/feature-requests").text


def test_the_feature_page_links_to_asking(app, db):
    _, client = _client(app, db)
    page = client.get("/feature-requests").text
    link = one(document_fromstring(page).xpath("//a[@href='/report?kind=feature']"), "ask for a feature")
    assert text(link) == "Ask for a feature"
    assert "Nobody has asked for a feature yet." in page


# ------------------------------------------------------------------ the admin's read-only list
@pytest.mark.parametrize("role,status", [("staff", 403), ("viewer", 403), ("editor", 403), ("admin", 200)])
def test_only_admins_open_the_read_only_list(app, db, role, status):
    _, client = _client(app, db, role)
    assert client.get("/admin/problem-reports").status_code == status


def test_the_admin_page_tabs_and_filters(app, db, admin_client):
    app.state.settings = replace(app.state.settings, support_access=True)
    reporter = _user(db, "asker@example.test")
    _make(db, app, reporter, kind="feature", title="Dark mode", body="Please.")
    _make(db, app, reporter, body="It broke.")
    page = admin_client.get("/admin/problem-reports").text
    _assert_report_tab(page, "/admin/problem-reports", "All")
    assert "It broke." in page and "Dark mode" in page
    only = admin_client.get("/admin/problem-reports?kind=feature").text
    _assert_report_tab(only, "/admin/problem-reports?kind=feature", "Feature requests")
    assert "Dark mode" in only and "It broke." not in only
    assert "/support/" not in only  # the admin page never links to support


def test_the_admin_page_when_support_and_the_intake_are_off(app, db, admin_client, monkeypatch):
    monkeypatch.setenv("HOSTED_MODE", "on")
    page = admin_client.get("/admin/problem-reports")
    assert "Support access is off for this register." in page.text
    assert "Reports are kept in this register only." in page.text
    assert "There are no support accounts." in page.text  # listed whether support access is on or off


def test_the_admin_page_lists_the_support_accounts(app, db, admin_client):
    app.state.settings = replace(app.state.settings, support_access=True)
    sa.add_operator(db, "help@support.test", "Pat Support", PASSWORD, app.state.settings.encryption_key, 12)
    off = sa.add_operator(db, "gone@support.test", "Lou Left", PASSWORD, app.state.settings.encryption_key, 12)[0]
    off.is_active = False
    db.commit()
    page = admin_client.get("/admin/problem-reports").text
    assert "Support access is on for this register." in page
    assert "Pat Support" in page and "help@support.test" in page
    assert "Lou Left" in page and "Switched off" in page and "Active" in page
    assert "Never" in page


def test_the_admin_page_when_no_support_accounts_exist(app, db, admin_client):
    app.state.settings = replace(app.state.settings, support_access=True)
    page = admin_client.get("/admin/problem-reports").text
    assert "There are no support accounts." in page
    assert "Support accounts are added on the server, not here." in page


def test_the_admin_page_says_when_the_intake_is_configured(app, db, admin_client):
    app.state.settings = replace(app.state.settings, support_access=True, **INTAKE)
    assert "We are told about each new report by a short notice that holds none of its text." in \
        admin_client.get("/admin/problem-reports").text


def test_the_admin_page_shows_who_sent_each_report(app, db, admin_client):
    app.state.settings = replace(app.state.settings, support_access=True)
    reporter = _user(db, "sam@example.test", name="Sam")
    report = _make(db, app, reporter, body="It broke.")
    _reply(db, report)
    page = admin_client.get("/admin/problem-reports").text
    assert "From Sam (sam@example.test)" in page
    assert "We fixed it." in page and "Support (Pat Support)" in page


def test_the_admin_page_when_nothing_is_reported_yet(app, admin_client):
    app.state.settings = replace(app.state.settings, support_access=True)
    assert "No reports yet." in admin_client.get("/admin/problem-reports").text


# ------------------------------------------------------------------ the account menu and the help articles
@pytest.mark.parametrize("path", ["/assets", "/my-reports", "/feature-requests", "/admin/problem-reports"])
def test_the_account_menu_links_to_reporting_from_that_page(app, admin_client, path):
    app.state.settings = replace(app.state.settings, support_access=True)
    page = admin_client.get(path).text
    menu = one(document_fromstring(page).find_class("account-menu"), "account menu")
    link = one(menu.xpath(".//a[@href=$url]", url=f"/report?from={path}"), "report link")
    assert text(link) == "Report a problem"


@pytest.mark.parametrize("role", ["staff", "viewer", "editor", "admin"])
@pytest.mark.parametrize("path", ["/report?from=/assets", "/my-reports", "/feature-requests", "/help",
                                  "/whats-new", "/roadmap"])
def test_the_help_group_links_open_for_every_level(app, db, role, path):
    _, client = _client(app, db, role)
    assert client.get(path).status_code == 200, path


@pytest.mark.parametrize("path", ["/help/getting-started", "/help/portal"])
def test_the_help_articles_hold_the_new_section(app, admin_client, path, monkeypatch):
    monkeypatch.setenv("HOSTED_MODE", "on")
    page = admin_client.get(path).text
    assert "Reporting a problem or asking for a feature" in [text(h) for h in document_fromstring(page).iter("h2")]
    assert "hosted in the UK" in page
    monkeypatch.delenv("HOSTED_MODE")  # #1006: a register on the organisation's own server with support access on
    app.state.settings = replace(app.state.settings, support_access=True)
    page = admin_client.get(path).text
    assert "hosted in the UK" not in page and "our support team" not in page
    assert "Replies come from the support accounts on this register" in page
    # Default self-hosted Core (HOSTED_MODE off and SUPPORT_ACCESS off) points to GitHub Issues instead.
    app.state.settings = replace(app.state.settings, support_access=False)
    page = admin_client.get(path).text
    assert "https://github.com/Assizio/Assizio/issues" in page
    assert "support accounts on this register" not in page and "/my-reports" not in page and "/feature-requests" not in page


def test_default_self_hosted_hides_problem_reports_and_returns_404(app, db, admin_client):
    assets_page = admin_client.get("/assets").text
    menu = one(document_fromstring(assets_page).find_class("account-menu"), "account menu")
    assert not menu.xpath(".//a[starts-with(@href, '/report')]")
    for path in ("/report", "/my-reports", "/feature-requests", "/admin/problem-reports"):
        assert admin_client.get(path).status_code == 404, path


# ------------------------------------------------------------------ the support pages
def test_the_support_pages_do_not_exist_while_access_is_off(app):
    assert TestClient(app, follow_redirects=False).get("/support/login").status_code == 404


def test_the_sign_in_page_wording(app):
    app.state.settings = replace(app.state.settings, support_access=True)
    page = TestClient(app, follow_redirects=False).get("/support/login")
    assert page.status_code == 200
    assert text(one(document_fromstring(page.text).xpath("//h1"), "sign-in title")) == "Support sign-in"
    assert "Code from your authenticator app" in page.text
    _csrf_token(page.text, "/support/login")


def test_the_reports_list_needs_a_support_session(app):
    """A support session is separate from a register session; without one the page sends you to its own sign-in."""
    app.state.settings = replace(app.state.settings, support_access=True)
    response = TestClient(app, follow_redirects=False).get("/support/reports")
    assert response.status_code == 303 and response.headers["location"] == "/support/login"


def test_the_reports_list_shows_each_notice_state(app, db):
    reporter = _user(db, "sam@example.test", name="Sam")
    kept = _make(db, app, reporter, body="Kept here only.")
    waiting = _make(db, app, reporter, body="Waiting to be told.", settings=replace(app.state.settings, **INTAKE))
    assert waiting.delivery_state == pr.DELIVERY_PENDING
    sent = _make(db, app, reporter, body="Already told.")
    sent.delivery_state = pr.DELIVERY_SENT
    db.commit()
    client = _support(app, db)
    page = client.get("/support/reports")
    assert page.status_code == 200
    doc = document_fromstring(page.text)
    link = one(doc.xpath("//tbody/tr/td//a[@href=$url]", url=f"/support/reports/{kept.id}"), "kept report")
    assert text(link) == f"Problem report {kept.id}"
    assert "Kept here" in page.text and "Waiting" in page.text and "Sent" in page.text
    assert "Sam" in page.text
    assert page.headers["cache-control"] == "no-store"


def test_the_reports_list_is_empty(app, db):
    client = _support(app, db)
    assert "No reports yet." in client.get("/support/reports").text


def test_the_report_page_shows_the_facts(app, db):
    reporter = _user(db, "sam@example.test", name="Sam")
    report = _make(db, app, reporter, kind="feature", title="Dark mode", body="Please.", page="/assets/42")
    fan = _user(db, "fan@example.test")
    pr.toggle_supporter(db, report, fan)
    db.commit()
    client = _support(app, db)
    page = client.get(f"/support/reports/{report.id}")
    doc = document_fromstring(page.text)
    heading = one(doc.xpath("//h1"), "report heading")
    assert text(heading).startswith(f"Feature request {report.id}: Dark mode ")
    assert "Sam (sam@example.test)" in page.text
    assert "/assets/42" in page.text
    facts = one(doc.xpath("//dl"), "report facts")
    version = one([dt for dt in facts.iter("dt") if text(dt) == "Version"], "version label")
    assert version.xpath("following-sibling::*[1][self::dd]")
    people = one([dt for dt in facts.iter("dt") if text(dt) == "People who want it"], "supporter label")
    count = one(people.xpath("following-sibling::*[1][self::dd]"), "supporter count")
    assert text(count) == "2"
    reply = _post_form(page.text, f"/support/reports/{report.id}/reply")
    status = _post_form(page.text, f"/support/reports/{report.id}/status")
    one(reply.xpath(".//textarea[@name='reply']"), "reply field")
    one(status.xpath(".//select[@name='status']"), "status field")
    assert "Send reply" in page.text and "Set status" in page.text


def test_a_reply_round_trips_from_the_rendered_page(app, db):
    reporter = _user(db, "sam@example.test", name="Sam")
    report = _make(db, app, reporter, body="It broke.")
    client = _support(app, db)
    rendered = client.get(f"/support/reports/{report.id}").text
    token = _csrf_token(rendered, f"/support/reports/{report.id}/reply", first=True)
    response = client.post(f"/support/reports/{report.id}/reply", data={"csrf_token": token,
                                                                        "reply": "We fixed it."})
    assert response.status_code == 303
    page = client.get(f"/support/reports/{report.id}")
    assert "We fixed it." in page.text and "Support (Pat Support)" in page.text
    assert "Reply saved. The person who sent the report sees it on My reports." in page.text


def test_an_empty_reply_is_refused(app, db):
    reporter = _user(db, "sam@example.test", name="Sam")
    report = _make(db, app, reporter, body="It broke.")
    client = _support(app, db)
    response = client.post(f"/support/reports/{report.id}/reply", data={"csrf_token": client.csrf_token,
                                                                        "reply": "   "})
    assert response.status_code == 400
    assert "Write a reply." in response.text
    assert "aria-invalid" in response.text


def test_the_status_form_moves_the_report(app, db):
    reporter = _user(db, "sam@example.test", name="Sam")
    report = _make(db, app, reporter, body="It broke.")
    client = _support(app, db)
    response = client.post(f"/support/reports/{report.id}/status", data={"csrf_token": client.csrf_token,
                                                                         "status": pr.STATUS_CLOSED})
    assert response.status_code == 303
    assert re.search(r"Report \d+ is now closed\.", client.get(f"/support/reports/{report.id}").text)
    doc = document_fromstring(client.get(f"/support/reports/{report.id}").text)
    _assert_badge(one(doc.xpath("//h1"), "report title"), "Closed", "muted")


def test_the_sign_out_form_ends_the_session(app, db):
    client = _support(app, db)
    assert "Pat Support" in client.get("/support/reports").text
    response = client.post("/support/logout", data={"csrf_token": client.csrf_token})
    assert response.status_code == 303 and response.headers["location"] == "/support/login"
    gone = client.get("/support/reports")
    assert gone.status_code == 303 and gone.headers["location"] == "/support/login"


# ------------------------------------------------------------------ CSS, smoke script and the runner
def test_the_new_css_reuses_the_theme_and_adds_no_colours():
    css = CSS.read_text(encoding="utf-8")
    start = css.index(CSS_BLOCK_START)
    end = css.index(PRINT_START)
    assert start < end
    block = css[start:end]
    assert "!important" not in block
    for forbidden in ("#", "rgb(", "rgba(", "oklch(", "hsl("):
        assert forbidden not in block


def test_the_css_still_holds_exactly_one_print_block():
    assert CSS.read_text(encoding="utf-8").count("@media print") == 1


@pytest.mark.parametrize("needle", ["Report a problem or ask for a feature", "Page: /assets",
                                    "Smoke problem report", "You asked for this.",
                                    "Support access is off for this register.", "q=hidden",
                                    "/support/login is 404 while support access is off",
                                    "exit $FAILED"])
def test_the_smoke_script_covers_the_flow(needle):
    if not SMOKE.is_file():
        pytest.skip("Internal smoke scripts are not part of the public Core export")
    assert os.access(SMOKE, os.X_OK)
    assert needle in SMOKE.read_text(encoding="utf-8")


def test_the_smoke_runner_lists_the_new_script_last():
    if not RUN_SMOKES.is_file():
        pytest.skip("Internal smoke runner is not part of the public Core export")
    runner = RUN_SMOKES.read_text(encoding="utf-8")
    names = re.search(r"for s in ([^;]+); do", runner).group(1).split()
    assert names[-1] == "smoke-tenants-roles.sh"
