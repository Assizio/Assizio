"""Support access (2.36.0, FINAL): how our support accounts exist in a register, sign in, and what they can do; and
that an organisation's admins cannot create, raise or impersonate one (docs/PROBLEM-REPORTS-SPEC.md, calls 17 to 20)."""
from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import cli
from app.models import AuditEvent, ProblemReport, SignInAccount, SupportOperator, User
from app.platform.services import problem_reports as pr
from app.platform.services import support_access as sa
from app.platform.services import totp
from tests.html_query import one

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "support password 1234"


@pytest.fixture()
def on(app):
    app.state.settings = replace(app.state.settings, support_access=True)
    return app


def _operator(db, app, email="help@support.test", name="Pat Support"):
    op, uri = sa.add_operator(db, email, name, PASSWORD, app.state.settings.encryption_key, 12)
    db.commit()
    secret = totp.from_base32(parse_qs(urlparse(uri).query)["secret"][0])
    return op, secret


def _code(secret, offset=0):
    return totp.code_at(secret, totp.step_at(time.time()) + offset)


def _post_form(page, action):
    form = one(document_fromstring(page).xpath("//form[@action=$url]", url=action), f"form for {action}")
    assert form.get("method") == "post"
    return form


def _csrf_token(page, action, *, first=False):
    form = _post_form(page, action)
    token = one(form.xpath(".//input[@name='csrf_token']"), f"CSRF token for {action}")
    assert token.get("type") == "hidden" and token.get("value")
    assert "disabled" not in token.attrib and "form" not in token.attrib
    if first:
        assert form.xpath("(.//input | .//select | .//textarea | .//button)[1]") == [token]
    return token.get("value")


def _support_client(app, db, op, secret):
    c = TestClient(app, follow_redirects=False)
    page = c.get("/support/login")
    token = _csrf_token(page.text, "/support/login")
    response = c.post("/support/login", data={"csrf_token": token, "email": op.email, "password": PASSWORD,
                                              "code": _code(secret)})
    assert response.status_code == 303 and response.headers["location"] == "/support/reports", response.text[:300]
    c.csrf_token = _csrf_token(c.get("/support/login").text, "/support/login")
    return c


def _report(db, text="It broke"):
    user = User(email="sam@x.test", display_name="Sam", role="staff", is_active=True)
    db.add(user)
    db.commit()
    report, _ = pr.create(db, user, "problem", "", text, "/assets", None)
    db.commit()
    return report, user


# ------------------------------------------------------------------ off unless the install switches it on
@pytest.mark.parametrize("method,path", [("GET", "/support/login"), ("POST", "/support/login"), ("GET", "/support"),
                                         ("GET", "/support/reports"), ("GET", "/support/reports/1"),
                                         ("POST", "/support/reports/1/reply"), ("POST", "/support/logout")])
def test_every_support_page_is_404_while_support_access_is_off(app, admin_client, method, path):
    response = admin_client.request(method, path, data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 404


def test_support_access_comes_only_from_the_environment(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("SUPPORT_ACCESS", raising=False)
    assert Settings().support_access is False
    monkeypatch.setenv("SUPPORT_ACCESS", "on")
    assert Settings().support_access is True


# ------------------------------------------------------------------ signing in
def test_email_password_and_code_sign_in(on, db):
    op, secret = _operator(db, on)
    c = _support_client(on, db, op, secret)
    assert c.get("/support/reports").status_code == 200
    events = [e.action for e in db.query(AuditEvent).filter_by(entity_type="support_operator")]
    assert "login" in events and "create" in events


@pytest.mark.parametrize("field", ["email", "password", "code"])
def test_any_wrong_part_gets_the_same_answer(on, db, field):
    op, secret = _operator(db, on)
    c = TestClient(on, follow_redirects=False)
    token = _csrf_token(c.get("/support/login").text, "/support/login")
    data = {"csrf_token": token, "email": op.email, "password": PASSWORD, "code": _code(secret)}
    data[field] = {"email": "nobody@support.test", "password": "wrong password 1234", "code": "000000"}[field]
    if field == "code" and data["code"] == _code(secret):
        data["code"] = "111111"
    response = c.post("/support/login", data=data)
    assert response.status_code == 400 and sa.LOGIN_ERROR in response.text
    assert "op_uid" not in str(c.cookies)  # nothing was signed in
    assert c.get("/support/reports").status_code == 303


def test_a_code_works_once(on, db):
    op, secret = _operator(db, on)
    code = _code(secret)
    assert sa.authenticate(db, on.state.settings, op.email, PASSWORD, code) is not None
    assert sa.authenticate(db, on.state.settings, op.email, PASSWORD, code) is None


def test_five_failures_lock_the_account(on, db):
    op, secret = _operator(db, on)
    for _ in range(sa.LOCKOUT_THRESHOLD):
        assert sa.authenticate(db, on.state.settings, op.email, "wrong password 1234", _code(secret)) is None
    db.refresh(op)
    assert op.locked_until is not None
    assert sa.authenticate(db, on.state.settings, op.email, PASSWORD, _code(secret)) is None


def test_a_switched_off_account_cannot_sign_in_and_its_session_ends(on, db):
    op, secret = _operator(db, on)
    c = _support_client(on, db, op, secret)
    assert sa.disable_operator(db, op.email)
    db.commit()
    assert c.get("/support/reports").status_code == 303
    assert sa.authenticate(db, on.state.settings, op.email, PASSWORD, _code(secret, 1)) is None


def test_the_sign_in_never_works_while_support_access_is_off(app, db):
    op, secret = _operator(db, app)
    assert sa.authenticate(db, app.state.settings, op.email, PASSWORD, _code(secret)) is None


# ------------------------------------------------------------------ two separate kinds of session
def test_a_support_session_opens_no_register_page(on, db):
    op, secret = _operator(db, on)
    c = _support_client(on, db, op, secret)
    for path in ("/", "/assets", "/my-reports", "/admin/problem-reports", "/admin/users", "/account"):
        response = c.get(path)
        assert response.status_code == 303 and response.headers["location"].startswith("/login"), path


def test_a_register_admin_session_opens_no_support_page_and_cannot_reply(on, db, admin_client):
    report, _ = _report(db)
    assert admin_client.get("/support/reports").headers["location"] == "/support/login"
    response = admin_client.post(f"/support/reports/{report.id}/reply",
                                 data={"csrf_token": admin_client.csrf_token, "reply": "Fixed"})
    assert response.status_code == 303 and response.headers["location"] == "/support/login"
    db.refresh(report)
    assert report.replies == [] and report.status == "open"


def test_signing_in_to_support_ends_a_register_session_in_that_browser(on, db, admin_client):
    op, secret = _operator(db, on)
    assert admin_client.get("/").status_code == 200
    token = _csrf_token(admin_client.get("/support/login").text, "/support/login")
    admin_client.post("/support/login", data={"csrf_token": token, "email": op.email, "password": PASSWORD,
                                              "code": _code(secret)})
    assert admin_client.get("/").status_code == 303


# ------------------------------------------------------------------ what support can do
def test_support_replies_and_the_report_is_answered_and_audited(on, db):
    op, secret = _operator(db, on)
    report, reporter = _report(db)
    c = _support_client(on, db, op, secret)
    assert "It broke" in c.get(f"/support/reports/{report.id}").text
    response = c.post(f"/support/reports/{report.id}/reply", data={"csrf_token": c.csrf_token, "reply": "Fixed now."})
    assert response.status_code == 303
    db.refresh(report)
    assert report.status == "answered" and [r.body for r in report.replies] == ["Fixed now."]
    assert report.replies[0].author_label == "Support (Pat Support)"
    event = db.query(AuditEvent).filter_by(entity_type="problem_report", entity_id=report.id).order_by(AuditEvent.id.desc()).first()
    assert event.actor == "Support: Pat Support <help@support.test>"
    response = c.post(f"/support/reports/{report.id}/status", data={"csrf_token": c.csrf_token, "status": "closed"})
    db.refresh(report)
    assert report.status == "closed"
    c.post(f"/support/reports/{report.id}/status", data={"csrf_token": c.csrf_token, "status": "bogus"})
    db.refresh(report)
    assert report.status == "closed"


def test_an_empty_reply_is_refused(on, db):
    op, secret = _operator(db, on)
    report, _ = _report(db)
    c = _support_client(on, db, op, secret)
    assert c.post(f"/support/reports/{report.id}/reply", data={"csrf_token": c.csrf_token, "reply": "  "}).status_code == 400
    db.refresh(report)
    assert report.replies == []


def test_admins_see_support_accounts_read_only(on, db, admin_client):
    _operator(db, on)
    page = admin_client.get("/admin/problem-reports")
    assert page.status_code == 200 and "Pat Support" in page.text and "Support access is on" in page.text


# ------------------------------------------------------------------ admins cannot create, raise or impersonate
def test_no_register_route_writes_support_accounts():
    """Only the server command and the service create or change support accounts: no route module constructs one or
    calls the service's add or disable, and only the support pages and the admins' read-only list use the service."""
    users = []
    route_paths = list(ROOT.glob("app/*/routes/*.py"))
    if (ROOT / "ee").is_dir():
        route_paths.extend(ROOT.glob("ee/**/routes/*.py"))
    for path in sorted(route_paths):
        source = path.read_text(encoding="utf-8")
        assert "SupportOperator(" not in source, path.name
        assert "add_operator" not in source and "disable_operator" not in source, path.name
        if "support_access" in source:
            users.append(path.name)
    # 2.51.0: the support telemetry page (app/platform/routes/hosted_service.py) reads the support session, never writes accounts.
    # 2.59.0: the quick answer routes (ee/intelligence/ai/routes/support_drafts.py) read the support session too.
    expected = ["hosted_service.py", "problem_reports.py", "support.py"]
    if (ROOT / "ee").is_dir():
        expected.append("support_drafts.py")
    assert sorted(users) == sorted(expected)
    builders = [p.name for p in ROOT.glob("app/*/services/*.py") if "SupportOperator(" in p.read_text(encoding="utf-8")]
    assert builders == ["support_access.py"]
    cli_source = (ROOT / "app" / "cli.py").read_text(encoding="utf-8")
    assert "support_access.add_operator" in cli_source and "support_access.disable_operator" in cli_source


def test_an_admin_cannot_give_someone_a_support_role(on, db, admin_client):
    response = admin_client.post("/admin/users/new", data={"csrf_token": admin_client.csrf_token,
                                                            "email": "x@x.test", "display_name": "X", "role": "operator",
                                                            "password": "a long password 1234"})
    assert db.query(SignInAccount).join(User, User.id == SignInAccount.person_id).filter(
        User.email == "x@x.test", SignInAccount.role == "operator").count() == 0
    assert db.query(SupportOperator).count() == 0
    assert response.status_code in (200, 303, 400)


def test_a_register_password_reset_or_sign_in_never_reaches_a_support_account(on, db, client):
    op, secret = _operator(db, on)
    token = _csrf_token(client.get("/login").text, "/login")
    response = client.post("/login", data={"csrf_token": token, "email": op.email, "password": PASSWORD})
    assert response.status_code != 303 or not response.headers["location"].startswith("/support")
    assert client.get("/support/reports").status_code == 303
    assert db.query(User).filter_by(email=op.email).count() == 0


# ------------------------------------------------------------------ the server command
def test_the_command_adds_lists_and_switches_off(on, db, monkeypatch, capsys):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    assert cli.main(["support-operator", "add", "Op@Support.test", "Op Name"], app=on) == 0
    out = capsys.readouterr().out
    assert "otpauth://totp/" in out and PASSWORD not in out
    op = db.query(SupportOperator).filter_by(email="op@support.test").one()
    assert op.password_hash != PASSWORD and "otpauth" not in op.mfa_secret
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    assert cli.main(["support-operator", "add", "op@support.test", "Again"], app=on) == 1
    assert cli.main(["support-operator", "list"], app=on) == 0
    assert "op@support.test" in capsys.readouterr().out
    assert cli.main(["support-operator", "disable", "op@support.test"], app=on) == 0
    db.refresh(op)
    assert op.is_active is False
    assert cli.main(["support-operator", "disable", "nobody@support.test"], app=on) == 1


def test_the_command_refuses_a_short_password(on, monkeypatch, capsys):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert cli.main(["support-operator", "add", "a@support.test", "A"], app=on) == 1
    assert "at least" in capsys.readouterr().out


def test_a_new_password_ends_support_sessions(on, db):
    from app import security

    op, secret = _operator(db, on)
    c = _support_client(on, db, op, secret)
    op.password_hash = security.hash_password("another support password 99")
    db.commit()
    assert c.get("/support/reports").status_code == 303


def test_the_code_step_is_taken_once_even_when_two_checks_pass(on, db, monkeypatch):
    """Two sign-ins racing with one code both pass the code check; the stored step lets only the first through."""
    op, secret = _operator(db, on)
    step = totp.step_at(time.time())
    monkeypatch.setattr(totp, "verify", lambda *a, **k: step)
    assert sa.authenticate(db, on.state.settings, op.email, PASSWORD, "123456") is not None
    assert sa.authenticate(db, on.state.settings, op.email, PASSWORD, "123456") is None


def test_a_switched_off_account_is_refused_with_a_right_code(on, db):
    op, secret = _operator(db, on)
    assert sa.disable_operator(db, op.email)
    db.commit()
    assert sa.authenticate(db, on.state.settings, op.email, PASSWORD, _code(secret)) is None


def test_authenticate_releases_db_connection_before_hashing_for_unknown_inactive_and_locked(on, db, monkeypatch):
    """#458: db.commit() runs before verify_password/_HASH_SLOTS on every path (unknown, inactive, locked)."""
    from datetime import timedelta

    from app import security
    from app.models import utcnow

    op_inactive, _ = _operator(db, on, email="inactive@support.test")
    op_inactive.is_active = False
    op_locked, _ = _operator(db, on, email="locked@support.test")
    op_locked.locked_until = utcnow() + timedelta(minutes=10)
    db.commit()

    in_tx_during_hash: list[bool] = []
    real_verify = security.verify_password

    def spy_verify(password, stored):
        in_tx_during_hash.append(db.in_transaction())
        return real_verify(password, stored)

    monkeypatch.setattr(security, "verify_password", spy_verify)
    assert sa.authenticate(db, on.state.settings, "nobody@support.test", PASSWORD, "000000") is None
    assert sa.authenticate(db, on.state.settings, "inactive@support.test", PASSWORD, "000000") is None
    assert sa.authenticate(db, on.state.settings, "locked@support.test", PASSWORD, "000000") is None
    assert in_tx_during_hash == [False, False, False]


def test_support_logout_revokes_a_copied_cookie(on, db):
    """#458: /support/logout calls security.end_session() so a copied cookie cannot keep accessing /support."""
    from app.models import EndedSession

    op, secret = _operator(db, on)
    c = _support_client(on, db, op, secret)
    cookie = c.cookies.get("assizio_session")
    assert c.post("/support/logout", data={"csrf_token": c.csrf_token}).status_code == 303
    assert db.query(EndedSession).count() == 1

    copy = TestClient(on, follow_redirects=False)
    copy.cookies.set("assizio_session", cookie)
    response = copy.get("/support/reports")
    assert response.status_code == 303 and response.headers["location"] == "/support/login"


def test_support_session_has_24h_absolute_limit(on, db, monkeypatch):
    """#458: support sessions age out after security.SESSION_ABSOLUTE_SECONDS."""
    from app import security

    op, secret = _operator(db, on)
    c = _support_client(on, db, op, secret)
    assert c.get("/support/reports").status_code == 200
    real = time.time
    monkeypatch.setattr(security.time, "time", lambda: real() + security.SESSION_ABSOLUTE_SECONDS + 60)
    response = c.get("/support/reports")
    assert response.status_code == 303 and response.headers["location"] == "/support/login"

