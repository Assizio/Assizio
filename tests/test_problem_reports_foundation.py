"""Report a problem or ask for a feature (2.36.0, FINAL): saving reports, the page path, rate limits, who sees what,
feature request names, and what a register sends to the intake (docs/PROBLEM-REPORTS-SPEC.md)."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.models import FeatureSupporter, ProblemReport, User, utcnow
from app.platform.services import problem_reports as pr
from app.platform.services import run_lock
from tests.template_files import product_code

ROOT = Path(__file__).resolve().parents[1]
INTAKE = "https://intake.example.test"
KEY = "rik_" + "k" * 43


def _user(db, email="sam.staff@example.test", role="staff", name="Sam Staff"):
    user = User(email=email, display_name=name, role=role, is_active=True)
    db.add(user)
    db.commit()
    return user


def _settings(**kw):
    return replace(Settings(database_url="", secret_key="x" * 40), problem_intake_url=INTAKE, problem_intake_key=KEY, **kw)


def _signed_in(app, db, user):
    from fastapi.testclient import TestClient

    c = TestClient(app, follow_redirects=False)
    response = c.post(f"/test/sign-in/{user.id}")
    c.csrf_token = response.json()["csrf"]
    return c


# ------------------------------------------------------------------ the page path
@pytest.mark.parametrize("raw,expected", [
    ("/assets/12", "/assets/12"),
    ("/assets/12?tab=history&q=secret", "/assets/12"),
    ("/assets#top", "/assets"),
    ("/invite/AbCdEfGhIjKlMnOpQrStUvWxYz012345", "/invite/:token"),
    ("https://evil.example/x", "/"),
    ("//evil.example/x", "/"),
    ("assets/12", "/"),
    ("/a b", "/"),
    ("/assets/<script>", "/"),
    ("/x/../admin", "/"),
    ("/" + "a" * 250, "/"),
    ("", "/"),
    (None, "/"),
])
def test_clean_page_keeps_a_path_only(raw, expected):
    assert pr.clean_page(raw) == expected


# ------------------------------------------------------------------ saving
def test_a_problem_report_keeps_text_page_version_time_and_reporter(db):
    user = _user(db)
    report, errors = pr.create(db, user, "problem", "ignored title", "  The list is empty.  ", "/assets?q=x", _settings())
    db.commit()
    assert errors == []
    assert (report.kind, report.title, report.body, report.page_path) == ("problem", "", "The list is empty.", "/assets")
    from app import __version__

    assert report.app_version == __version__ and report.status == "open"
    assert (report.reporter_email, report.reporter_name, report.created_by_id) == (user.email, "Sam Staff", user.id)
    assert re.fullmatch(r"[0-9a-f]{32}", report.uid)
    assert report.delivery_state == "pending" and report.delivery_next_at is not None


def test_a_feature_request_needs_a_title_and_its_author_is_the_first_name(db):
    user = _user(db)
    report, errors = pr.create(db, user, "feature", "", "Please add dark mode.", "/", _settings())
    assert report is None and any("title" in e for e in errors)
    report, errors = pr.create(db, user, "feature", "Dark mode", "Please add dark mode.", "/", _settings())
    db.commit()
    assert errors == [] and report.title == "Dark mode"
    assert db.query(FeatureSupporter).filter_by(report_id=report.id, user_id=user.id).count() == 1


@pytest.mark.parametrize("kind,title,body,fragment", [
    ("bug", "", "x", "problem or a feature"),
    ("problem", "", "   ", "Say what happened"),
    ("problem", "", "x" * (pr.MAX_TEXT + 1), "4000"),
    ("feature", "t" * (pr.MAX_TITLE + 1), "x", "120"),
])
def test_bad_reports_are_refused_and_nothing_is_stored(db, kind, title, body, fragment):
    user = _user(db)
    report, errors = pr.create(db, user, kind, title, body, "/", _settings())
    assert report is None and any(fragment in e for e in errors)
    assert db.query(ProblemReport).count() == 0


def test_without_an_intake_a_report_stays_in_the_register(db):
    user = _user(db)
    report, _ = pr.create(db, user, "problem", "", "x", "/", replace(_settings(), problem_intake_key=""))
    assert report.delivery_state == "not_set" and report.delivery_next_at is None
    report, _ = pr.create(db, user, "problem", "", "x", "/", replace(_settings(), problem_intake_url="http://evil.example"))
    assert report.delivery_state == "not_set"


def test_a_person_can_send_five_of_each_kind_an_hour(db):
    user = _user(db)
    for _ in range(pr.PER_PERSON_HOUR):
        assert pr.create(db, user, "problem", "", "x", "/", _settings())[0] is not None
    report, errors = pr.create(db, user, "problem", "", "x", "/", _settings())
    assert report is None and errors == [pr.LIMIT_MESSAGE]
    assert pr.create(db, user, "feature", "t", "x", "/", _settings())[0] is not None  # the other kind still goes
    for row in db.query(ProblemReport).filter_by(kind="problem"):
        row.created_at = utcnow() - timedelta(hours=1, minutes=1)
    db.flush()
    assert pr.create(db, user, "problem", "", "x", "/", _settings())[0] is not None


def test_a_register_takes_fifty_of_each_kind_a_day(db):
    people = [_user(db, f"p{i}@example.test") for i in range(11)]
    sent = 0
    for person in people:
        for _ in range(pr.PER_PERSON_HOUR):
            if sent < pr.PER_REGISTER_DAY:
                assert pr.create(db, person, "problem", "", "x", "/", _settings())[0] is not None
                sent += 1
    report, errors = pr.create(db, people[-1], "problem", "", "x", "/", _settings())
    assert report is None and errors == [pr.REGISTER_LIMIT_MESSAGE]


def test_the_report_form_saves_only_its_own_fields(app, db):
    """Anything else posted with the form (as if a page's fields came along) is never stored."""
    app.state.settings = replace(app.state.settings, support_access=True)
    user = _user(db)
    c = _signed_in(app, db, user)
    response = c.post("/report", data={"csrf_token": c.csrf_token, "kind": "problem", "body": "It broke.",
                                       "from": "/people/new?email=a@b.c", "password": "hunter2-secret",
                                       "email": "typed@example.test", "note": "half-typed note"})
    assert response.status_code == 303 and response.headers["location"] == "/my-reports"
    report = db.query(ProblemReport).one()
    stored = json.dumps({c.name: str(getattr(report, c.name)) for c in ProblemReport.__table__.columns})
    for value in ("hunter2-secret", "typed@example.test", "half-typed note", "email=a@b.c"):
        assert value not in stored
    assert report.page_path == "/people/new"


@pytest.mark.parametrize("role", ["staff", "viewer", "editor", "admin"])
def test_everyone_signed_in_can_report_and_see_feature_requests(app, db, role):
    app.state.settings = replace(app.state.settings, support_access=True)
    user = _user(db, f"{role}@x.test", role=role)
    c = _signed_in(app, db, user)
    for path in ("/report?from=/assets", "/my-reports", "/feature-requests"):
        assert c.get(path).status_code == 200, path


def test_the_pages_need_a_sign_in(app, client):
    app.state.settings = replace(app.state.settings, support_access=True)
    for path in ("/report", "/my-reports", "/feature-requests", "/admin/problem-reports"):
        assert client.get(path).status_code == 303


def test_routes_answer_404_when_hosted_and_support_access_are_off(app, db, client):
    user = _user(db, "admin-off@x.test", role="admin")
    report, _ = pr.create(db, user, "feature", "Dark mode", "Please.", "/", _settings())
    db.commit()
    signed = _signed_in(app, db, user)
    for path in ("/report", "/my-reports", "/feature-requests", "/admin/problem-reports"):
        assert client.get(path).status_code == 303, path
        assert signed.get(path).status_code == 404, path
    assert signed.post("/report", data={"csrf_token": signed.csrf_token, "kind": "problem", "body": "x"}).status_code == 404
    assert signed.post(
        f"/feature-requests/{report.id}/support", data={"csrf_token": signed.csrf_token}
    ).status_code == 404


@pytest.mark.parametrize("role,status", [("staff", 403), ("viewer", 403), ("editor", 403), ("admin", 200)])
def test_only_admins_open_the_read_only_list(app, db, role, status):
    app.state.settings = replace(app.state.settings, support_access=True)
    user = _user(db, f"{role}@x.test", role=role)
    assert _signed_in(app, db, user).get("/admin/problem-reports").status_code == status


def test_my_reports_shows_only_my_own(db):
    me, other = _user(db, "me@x.test"), _user(db, "other@x.test")
    mine, _ = pr.create(db, me, "problem", "", "mine", "/", _settings())
    pr.create(db, other, "problem", "", "theirs", "/", _settings())
    db.commit()
    assert [r.id for r in pr.mine(db, me)] == [mine.id]
    assert len(pr.for_admin(db)) == 2


# ------------------------------------------------------------------ feature request names
def test_adding_and_removing_a_name(db):
    asker, fan = _user(db, "asker@x.test"), _user(db, "fan@x.test")
    report, _ = pr.create(db, asker, "feature", "Dark mode", "x", "/", _settings())
    assert pr.toggle_supporter(db, report, fan) is True
    assert pr.supporter_count(db, report) == 2
    assert pr.toggle_supporter(db, report, fan) is False
    assert pr.supporter_count(db, report) == 1
    assert pr.toggle_supporter(db, report, asker) is None  # the person who asked stays on it
    report.status = "closed"
    assert pr.toggle_supporter(db, report, fan) is None
    problem, _ = pr.create(db, fan, "problem", "", "x", "/", _settings())
    assert pr.toggle_supporter(db, problem, asker) is None


def test_feature_rows_count_names_and_mark_mine(db):
    asker, fan = _user(db, "asker@x.test"), _user(db, "fan@x.test")
    report, _ = pr.create(db, asker, "feature", "Dark mode", "x", "/", _settings())
    pr.toggle_supporter(db, report, fan)
    db.commit()
    (row,) = pr.feature_requests(db, fan)
    assert (row.supporters, row.mine, row.asked) == (2, True, False)
    (row,) = pr.feature_requests(db, asker)
    assert (row.mine, row.asked) == (True, True)


def test_the_support_button_route(app, db):
    app.state.settings = replace(app.state.settings, support_access=True)
    asker, fan = _user(db, "asker@x.test"), _user(db, "fan@x.test")
    report, _ = pr.create(db, asker, "feature", "Dark mode", "x", "/", _settings())
    db.commit()
    c = _signed_in(app, db, fan)
    assert c.post(f"/feature-requests/{report.id}/support", data={"csrf_token": c.csrf_token}).status_code == 303
    assert pr.supporter_count(db, report) == 2
    problem, _ = pr.create(db, asker, "problem", "", "x", "/", _settings())
    db.commit()
    assert c.post(f"/feature-requests/{problem.id}/support", data={"csrf_token": c.csrf_token}).status_code == 404
    assert c.post("/feature-requests/999999/support", data={"csrf_token": c.csrf_token}).status_code == 404


# ------------------------------------------------------------------ what reaches the intake
def test_the_notice_holds_exactly_six_fields_and_never_the_text(db):
    user = _user(db, name="Secret Name")
    report, _ = pr.create(db, user, "feature", "Secret title", "Secret body text", "/assets/7?x=1", _settings())
    db.commit()
    body = pr.payload(report)
    assert set(body) == {"uid", "number", "kind", "version", "page", "reported_at"}
    assert body["kind"] == "feature request" and body["page"] == "/assets/7" and body["number"] == report.id
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", body["reported_at"])
    text = json.dumps(body)
    for secret in ("Secret title", "Secret body text", "Secret Name", user.email):
        assert secret not in text


class _Intake:
    def __init__(self, status=201):
        self.status = status
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(httpx.Request(request.method, request.url, headers=request.headers.copy(),
                                           content=request.content))
        if self.status == 0:
            raise httpx.ConnectError("down")
        return httpx.Response(self.status, json={"result": "x"})


def test_sending_goes_only_to_the_intake_with_the_register_key(db):
    user = _user(db)
    report, _ = pr.create(db, user, "problem", "", "Private words", "/assets", _settings())
    db.commit()
    intake = _Intake()
    result = pr.deliver_pending(db, _settings(), client=httpx.Client(transport=httpx.MockTransport(intake.handler)))
    assert result.ok and result.sent == 1
    (request,) = intake.requests
    assert str(request.url) == INTAKE + "/v1/reports" and request.method == "POST"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert b"Private words" not in request.content and user.email.encode() not in request.content
    assert set(json.loads(request.content)) == set(pr.payload(report))
    db.refresh(report)
    assert report.delivery_state == "sent" and report.delivered_at is not None and report.delivery_last_code == 201


def test_a_refused_notice_is_tried_again_later_with_growing_waits(db):
    user = _user(db)
    report, _ = pr.create(db, user, "problem", "", "x", "/", _settings())
    db.commit()
    now = utcnow()
    down = httpx.Client(transport=httpx.MockTransport(_Intake(status=0).handler))
    assert not pr.deliver_pending(db, _settings(), now=now, client=down).ok
    db.refresh(report)
    assert (report.delivery_state, report.delivery_last_code, report.delivery_attempts) == ("pending", 0, 1)
    assert report.delivery_next_at == now + timedelta(minutes=1)
    busy = _Intake(status=503)
    assert pr.deliver_pending(db, _settings(), now=now, client=httpx.Client(transport=httpx.MockTransport(busy.handler))).sent == 0
    assert busy.requests == []  # not due yet
    later = now + timedelta(minutes=2)
    pr.deliver_pending(db, _settings(), now=later, client=httpx.Client(transport=httpx.MockTransport(busy.handler)))
    db.refresh(report)
    assert report.delivery_attempts == 2 and report.delivery_next_at == later + timedelta(minutes=2)
    for _ in range(10):
        report.delivery_next_at = None
        db.commit()
        pr.deliver_pending(db, _settings(), now=later, client=httpx.Client(transport=httpx.MockTransport(busy.handler)))
        db.refresh(report)
    assert report.delivery_next_at - later == timedelta(minutes=pr.MAX_WAIT_MINUTES)
    assert report.delivery_state == "pending"  # it keeps trying, whatever the answer


def test_each_notice_is_saved_as_soon_as_it_is_sent(db):
    user = _user(db)
    first, _ = pr.create(db, user, "problem", "", "one", "/", _settings())
    second, _ = pr.create(db, user, "problem", "", "two", "/", _settings())
    db.commit()
    first_id = first.id
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("the sender broke part way")
        return httpx.Response(201, json={})

    with pytest.raises(RuntimeError):
        pr.deliver_pending(db, _settings(), client=httpx.Client(transport=httpx.MockTransport(handler)))
    db.rollback()
    assert db.get(pr.ProblemReport, first_id).delivery_state == "sent"  # kept, so it is never sent twice (#395)


def test_a_second_sender_waits_its_turn_without_holding_a_transaction(db):
    user = _user(db)
    pr.create(db, user, "problem", "", "x", "/", _settings())
    db.commit()
    intake = _Intake()
    with run_lock.held(db, pr.ADVISORY_LOCK_ID) as got:
        assert got
        result = pr.deliver_pending(db, _settings(), client=httpx.Client(transport=httpx.MockTransport(intake.handler)))
    assert result.ok and result.sent == 0 and "Another sender" in result.message and intake.requests == []
    assert pr.deliver_pending(db, _settings(),
                              client=httpx.Client(transport=httpx.MockTransport(intake.handler))).sent == 1


def test_a_duplicate_answer_counts_as_accepted(db):
    user = _user(db)
    report, _ = pr.create(db, user, "problem", "", "x", "/", _settings())
    db.commit()
    pr.deliver_pending(db, _settings(), client=httpx.Client(transport=httpx.MockTransport(_Intake(status=200).handler)))
    db.refresh(report)
    assert report.delivery_state == "sent"


def test_no_intake_means_no_request(db):
    user = _user(db)
    pr.create(db, user, "problem", "", "x", "/", replace(_settings(), problem_intake_key=""))
    db.commit()
    intake = _Intake()
    result = pr.deliver_pending(db, replace(_settings(), problem_intake_key=""),
                                client=httpx.Client(transport=httpx.MockTransport(intake.handler)))
    assert result.ok and intake.requests == []


@pytest.mark.parametrize("url,ok", [("https://intake.example", True), ("http://127.0.0.1:9000", True),
                                    ("http://localhost:9000", True), ("http://intake.example", False),
                                    ("https://u:p@intake.example", False), ("https://intake.example?x=1", False),
                                    ("ftp://intake.example", False), ("", False)])
def test_the_intake_address_must_be_https(url, ok):
    assert (pr.intake_url_problem(url) is None) is ok


# ------------------------------------------------------------------ no GitHub token in the register
def test_no_register_code_holds_or_sends_a_github_token():
    """The register's code never names GitHub's API, a GitHub token or a token setting; the only outgoing call for
    reports is to the intake, and its only credential is this register's intake key (checked above)."""
    patterns = re.compile(r"api\.github\.com|ghp_|github_pat_|gho_|ghs_|GITHUB_|github_token|INTAKE_GITHUB", re.I)
    offenders = []
    for path in product_code(".py", ".html", ".js", ".json", ".css"):
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if patterns.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{n}")
    assert offenders == []
    fields = {f for f in Settings.__dataclass_fields__}
    assert not [f for f in fields if "github" in f.lower()]
    assert {"problem_intake_url", "problem_intake_key"} <= fields
    assert "problem_intake_key" not in repr(_settings())
    assert KEY not in repr(_settings())


def test_the_register_image_leaves_the_intake_out():
    assert "intake" in (ROOT / ".dockerignore").read_text().split()
