"""Product usage telemetry (2.51.0, #269; docs/HOSTED-SERVICE-SPEC.md, design calls 18 to 24): the recorder and the
request middleware, driven with real content, the off switch, writes outside the request, the full queue, errors, the
person id, the roles, and the roll-up and deletion at 90, 730 days."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient

from app import __version__ as APP_VERSION
from app.models import (Supplier, TelemetryDaily, TelemetryError, TelemetryEvent, User, utcnow)
from app.models import issue_token
from app.platform.services import feature_catalogue, telemetry
from app.platform.services import support_access as sa
from app.platform.services import totp
from tests.test_auth_dashboard import csrf_from

PERSON_KEY = "pk-" + secrets.token_hex(20)  # 43 characters; a random value, never a hex id
PASSWORD = "correct " + "horse " + "battery " + "staple"  # a test password for a support account
MARKER = "Zebra-Unicorn-7781"


def _without_hex(text: str) -> str:
    """#295: the stored rows hold pseudonymous hex references, where four digits like 7781 occur by chance; the
    digits of the marker count as content only outside them. 3.10.0: the same goes for the timestamps the rows
    carry (``at=2026-12-09 23:07:55.778175``), whose microseconds held 7781 often enough to fail the suite now and
    then (CI on main, 5 and 9 Dec 2026). #511: and the values that are a number and nothing else (ids, durations,
    counts and totals), where 7781 can turn up just as well; the marker always sits in text, never alone."""
    text = re.sub(r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}:\d{2}(\.\d+)?)?", "", text)
    text = re.sub(r"^(\w+)=\d+(\.\d+)?$", r"\1=", text, flags=re.MULTILINE)
    return re.sub(r"[0-9a-f]{12,}", "", text)
TABLES = (TelemetryEvent, TelemetryError, TelemetryDaily)
HEX32 = re.compile(r"[0-9a-f]{32}")


# ------------------------------------------------------------------ helpers
@pytest.fixture()
def telemetry_on(monkeypatch):
    monkeypatch.setenv("TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_PERSON_KEY", PERSON_KEY)


@pytest.fixture()
def tapp(app, telemetry_on):
    """The app with telemetry on. No background writer: a test writes the queue with flush(), so it needs no timing."""
    recorder = app.state.telemetry
    recorder._ensure_thread = lambda: None
    yield app
    recorder.stop()


def _table(app, model) -> list[dict]:
    with app.state.session_factory() as db:
        return [{column.key: getattr(row, column.key) for column in model.__table__.columns}
                for row in db.query(model).order_by(model.id).all()]


def _stored(app, include_stack: bool = False) -> str:
    """Every value in every telemetry table as text. The stack's file names contain slashes, so it is left out
    unless asked for; the other columns are checked for slashes."""
    parts = []
    for model in TABLES:
        for row in _table(app, model):
            for key, value in row.items():
                if key != "stack" or include_stack:
                    parts.append(f"{key}={value}")
    return "\n".join(parts)


def _served(app) -> list[tuple[str, str]]:
    """Every (path pattern, METHOD) the app serves. app.routes is no use here: on FastAPI 0.164 include_router keeps
    each router behind a wrapper with no path, so the schema is the complete list."""
    return sorted((path, method.upper()) for path, ops in app.openapi()["paths"].items() for method in ops)


def _catalogue_outputs(app) -> set[tuple[str, str]]:
    return {feature_catalogue.classify(method, path) for path, method in _served(app)
            if not path.startswith("/test/")}


# ------------------------------------------------------------------ the big one (design call 18)
def _seed(app, db, make_asset, make_contract):
    asset = make_asset(name=MARKER, notes=f"{MARKER} ann.marker@example.org")
    person = User(email="ann.marker@example.org", display_name=MARKER, role="viewer", is_active=True,
                  department=MARKER)
    supplier = Supplier(name=MARKER, contact_email="ann.marker@example.org", notes=MARKER)
    contract = make_contract(name=MARKER, reference=MARKER)
    db.add_all([person, supplier])
    db.flush()
    ids = {"asset_id": asset.id, "person_id": person.id, "user_id": person.id, "supplier_id": supplier.id,
           "contract_id": contract.id}
    from app.platform import extensions

    if extensions.load().has("ee.identity"):
        from ee.identity.models import Identity

        ident = Identity(
            company_id=asset.company_id,
            provider="entra",
            identity_kind="app_registration",
            external_id="telemetry-seed-ext-1",
            app_id="00000000-0000-0000-0000-000000007781",
            display_name=MARKER,
            provenance_tier="internal",
        )
        db.add(ident)
        db.flush()
        ids["identity_id"] = ident.id
    db.commit()
    return ids


def _path(route_path: str, ids: dict) -> str:
    out = route_path
    for name in re.findall(r"\{(\w+)\}", route_path):
        out = out.replace("{" + name + "}", str(ids.get(name, MARKER)))
    return out


def test_the_digit_check_ignores_numbers_and_times_but_not_text():
    """#511: 7781 inside an id, a duration, a count or a time is chance; next to text it is the marker leaking."""
    chance = "id=17781\nat=2026-12-09 23:07:55.778175\nduration_ms=7781\ntotal_ms=77810.5\nday=2026-12-10\nperson=" + "7781ab" * 6
    assert "7781" not in _without_hex(chance)
    for leak in ("name=Zebra-Unicorn-7781", "action=assets.7781", "feature=x7781", "role=7781 staff"):
        assert "7781" in _without_hex(leak), leak


def test_every_route_driven_with_real_content_stores_no_content(tapp, admin_client, db, make_asset, make_contract):
    ids = _seed(tapp, db, make_asset, make_contract)
    requests = 0
    gets = [path for path, method in _served(tapp) if method == "GET"]
    for path in sorted(gets, key=lambda p: "logout" in p):  # sign-out last, so the admin session lasts
        admin_client.get(_path(path, ids))
        requests += 1
    assert len(gets) >= 100  # every GET route of the app, not a sample
    from app.platform import extensions

    queries = ["/search?q=Zebra-Unicorn-7781", "/assets?q=Zebra-Unicorn-7781&category=Zebra-Unicorn-7781",
               "/people?q=ann.marker@example.org"]
    if extensions.load().has("ee.identity"):
        queries.append("/reports/leavers.csv?team=ann.marker@example.org")
    for path in queries:
        admin_client.get(path)
        requests += 1
    forms = [
        (f"/suppliers/{ids['supplier_id']}/edit", {"name": MARKER, "contact_email": "ann.marker@example.org"}),
        (f"/people/{ids['person_id']}/edit", {"display_name": MARKER, "email": "ann.marker@example.org",
                                              "department": MARKER}),
        (f"/assets/{ids['asset_id']}/edit", {"name": MARKER, "notes": "ann.marker@example.org?q=Zebra"}),
        (f"/contracts/{ids['contract_id']}/edit", {"name": MARKER, "reference": "ann.marker@example.org"}),
        ("/people/new", {"email": "ann.marker@example.org", "display_name": MARKER}),
    ]
    for path, fields in forms:
        admin_client.post(path, data={"csrf_token": admin_client.csrf_token, **fields})
        requests += 1
    assert requests >= 100  # the drive really covered the app

    flushed = tapp.state.telemetry.flush()
    events = _table(tapp, TelemetryEvent)
    assert flushed == len(events) + len(_table(tapp, TelemetryError)) == requests
    assert tapp.state.telemetry.dropped == 0

    stored = _stored(tapp)
    for marker in ("Zebra", "Unicorn", "ann.marker", "example.org"):
        assert marker not in stored, marker
    assert "7781" not in _without_hex(stored)
    assert "@" not in stored and "?" not in stored and "/" not in stored
    assert not re.search(r"/assets/\d+", stored)
    assert PERSON_KEY not in _stored(tapp, include_stack=True)

    catalogue = _catalogue_outputs(tapp)
    assert {(e["feature"], e["action"]) for e in events} <= catalogue
    assert {e["role"] for e in events} <= telemetry.ROLES
    assert {e["outcome"] for e in events} <= telemetry.OUTCOMES
    assert all(e["person"] is None or HEX32.fullmatch(e["person"]) for e in events)
    for error in _table(tapp, TelemetryError):
        assert MARKER not in repr(error) and "ann.marker" not in repr(error)

    with tapp.state.session_factory() as session:
        rolled = telemetry.housekeeping(session, today=utcnow().date() + timedelta(days=200))
        session.commit()
    assert rolled[0] == len(events)
    assert _table(tapp, TelemetryEvent) == []
    daily = _table(tapp, TelemetryDaily)
    assert sum(row["count"] for row in daily) == len(events)
    stored_after = _stored(tapp)
    for marker in ("Zebra", "Unicorn", "ann.marker", "example.org", "@", "?"):
        assert marker not in stored_after, marker
    assert "7781" not in _without_hex(stored_after)
    assert not re.search(r"/assets/\d+", stored_after) and "/" not in stored_after


def test_the_admin_request_is_recorded_with_the_role_and_the_keyed_person_code(tapp, admin_client, db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    admin_client.get("/assets")
    tapp.state.telemetry.flush()
    (event,) = _table(tapp, TelemetryEvent)
    assert (event["feature"], event["action"], event["role"], event["outcome"], event["version"]) == (
        "assets", "assets.view", "owner", "ok", APP_VERSION)  # the bootstrap admin is the first Owner (#358)
    keyed = hmac.new(PERSON_KEY.encode(), f"account:{admin.id}".encode(), hashlib.sha256).hexdigest()[:32]
    assert event["person"] == keyed  # computed here, not by the app's own function
    assert event["person"] != str(admin.id).zfill(32)
    assert PERSON_KEY not in repr(_table(tapp, TelemetryEvent))
    assert event["duration_ms"] >= 0
    assert telemetry.person_ref(admin.id) != telemetry.person_ref(admin.id + 1)


# ------------------------------------------------------------------ the switch
def test_with_telemetry_off_driving_routes_stores_nothing(app, admin_client, monkeypatch):
    monkeypatch.delenv("TELEMETRY", raising=False)
    for path in ("/assets", "/people", "/search?q=Zebra-Unicorn-7781"):
        assert admin_client.get(path).status_code == 200
    assert len(app.state.telemetry.queue) == 0
    assert app.state.telemetry.flush() == 0
    for model in TABLES:
        assert _table(app, model) == []


# ------------------------------------------------------------------ writes happen outside the request (design call 20)
def test_a_request_that_fails_after_a_write_keeps_its_event_and_its_write_never_joins_the_request(tapp, monkeypatch):
    recorder = tapp.state.telemetry
    seen = {}

    def probe(request: Request, person_id: int):
        seen["session"] = request.state.db
        request.state.db.add(Supplier(name="Probe-Supplier-7781"))
        request.state.db.flush()
        raise RuntimeError("after a write")

    tapp.add_api_route("/people/{person_id}/probe", probe, methods=["POST"])
    opened = []
    original = recorder.session_factory

    def spy():
        session = original()
        opened.append(session)
        return session

    monkeypatch.setattr(recorder, "session_factory", spy)
    response = TestClient(tapp, raise_server_exceptions=False).post("/people/1/probe")
    assert response.status_code == 500
    assert recorder.flush() == 2  # one event and one error
    assert len(opened) == 1 and opened[0] is not seen["session"]
    with tapp.state.session_factory() as db:
        assert db.query(Supplier).filter_by(name="Probe-Supplier-7781").count() == 0  # rolled back
    events = _table(tapp, TelemetryEvent)
    assert [(e["feature"], e["action"], e["outcome"], e["role"]) for e in events] == [
        ("people", "people.save", "error", "anonymous")]


def test_the_background_writer_stores_queued_events_without_a_flush(app, admin_client, monkeypatch):
    monkeypatch.setenv("TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_PERSON_KEY", PERSON_KEY)
    monkeypatch.setattr(telemetry, "FLUSH_SECONDS", 0.05)
    recorder = app.state.telemetry
    try:
        assert admin_client.get("/assets").status_code == 200
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not _table(app, TelemetryEvent):
            time.sleep(0.05)
        assert [(e["feature"], e["outcome"]) for e in _table(app, TelemetryEvent)] == [("assets", "ok")]
    finally:
        recorder.stop()


# ------------------------------------------------------------------ the queue and the shape
def test_a_full_queue_drops_new_events_and_counts_them(tapp, admin_client, monkeypatch):
    monkeypatch.setattr(telemetry, "QUEUE_MAX", 3)
    for _ in range(5):
        assert admin_client.get("/assets").status_code == 200
    recorder = tapp.state.telemetry
    assert len(recorder.queue) == 3 and recorder.dropped == 2
    assert recorder.flush() == 3
    assert len(_table(tapp, TelemetryEvent)) == 3


def test_an_event_that_does_not_match_the_catalogue_shape_is_never_queued(tapp, monkeypatch):
    recorder = tapp.state.telemetry
    monkeypatch.setattr(feature_catalogue, "classify", lambda method, path: ("assets/42", "assets/42.view"))
    recorder.event("GET", "/assets/{asset_id}", None, 200, 3.0)
    assert len(recorder.queue) == 0 and recorder.dropped == 0


@pytest.mark.parametrize("status,outcome", [(200, "ok"), (302, "ok"), (404, "ok"), (401, "denied"),
                                            (403, "denied"), (429, "denied"), (500, "error"), (503, "error")])
def test_the_outcome_of_a_status(status, outcome):
    assert telemetry.outcome_of(status) == outcome


def test_the_role_of_a_user():
    assert telemetry.role_of(None) == "anonymous"
    assert telemetry.role_of(SimpleNamespace(is_owner=True, role="admin")) == "owner"
    assert telemetry.role_of(SimpleNamespace(is_owner=False, role="viewer")) == "viewer"
    assert telemetry.role_of(SimpleNamespace(is_owner=False, role="custom")) == "custom"
    assert telemetry.role_of(SimpleNamespace(is_owner=False, role="ministry")) == "custom"


# ------------------------------------------------------------------ roles: support and tokens
def _support_client(app, db, **options):
    app.state.settings = replace(app.state.settings, support_access=True)
    operator, uri = sa.add_operator(db, "help@support.test", "Pat Support", PASSWORD,
                                    app.state.settings.encryption_key, 12)
    db.commit()
    secret = totp.from_base32(parse_qs(urlparse(uri).query)["secret"][0])
    client = TestClient(app, follow_redirects=False, **options)
    csrf = csrf_from(client.get("/support/login").text, "/support/login")
    response = client.post("/support/login", data={
        "csrf_token": csrf, "email": "help@support.test", "password": PASSWORD,
        "code": totp.code_at(secret, totp.step_at(time.time()))})
    assert response.status_code == 303
    return client


def test_support_pages_are_recorded_under_the_support_role(tapp, db):
    client = _support_client(tapp, db)
    assert client.get("/support/reports").status_code == 200
    tapp.state.telemetry.flush()
    rows = [(e["feature"], e["action"], e["role"], e["outcome"]) for e in _table(tapp, TelemetryEvent)]
    assert rows == [  # the sign-in page, its form, then the reports page: every one under the support role
        ("support", "support.view", "support", "ok"),
        ("support", "support.save", "support", "ok"),
        ("support", "support.view", "support", "ok"),
    ]


def test_a_support_request_that_fails_is_still_recorded_under_the_support_role(tapp, db):
    def probe_support(request: Request):
        raise ValueError("support probe")

    tapp.add_api_route("/support/probe-error", probe_support, methods=["GET"])
    client = _support_client(tapp, db, raise_server_exceptions=False)
    assert client.get("/support/probe-error").status_code == 500
    tapp.state.telemetry.flush()
    assert _table(tapp, TelemetryEvent)[-1]["role"] == "support"


def test_an_api_token_request_that_fails_is_still_recorded_under_the_token_role(tapp, db):
    from app.deps import api_user

    def probe_token(request: Request, asset_id: int, user=Depends(api_user)):
        raise ValueError("token probe")

    tapp.add_api_route("/api/v1/assets/{asset_id}/probe-error", probe_token, methods=["GET"])
    admin = db.query(User).filter_by(email="admin@example.test").one()
    _token, plaintext = issue_token(db, "Reporting", admin)
    db.commit()
    client = TestClient(tapp, follow_redirects=False, raise_server_exceptions=False)
    assert client.get("/api/v1/assets/3/probe-error",
                      headers={"Authorization": f"Bearer {plaintext}"}).status_code == 500
    tapp.state.telemetry.flush()
    assert _table(tapp, TelemetryEvent)[-1]["role"] == "token"


def test_api_token_requests_are_recorded_under_the_token_role(tapp, db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    _token, plaintext = issue_token(db, "Reporting", admin)
    db.commit()
    client = TestClient(tapp, follow_redirects=False)
    assert client.get("/api/v1/assets", headers={"Authorization": f"Bearer {plaintext}"}).status_code == 200
    assert client.get("/api/v1/assets", headers={"Authorization": "Bearer not-a-token"}).status_code == 401
    tapp.state.telemetry.flush()
    rows = [(e["feature"], e["action"], e["role"], e["outcome"]) for e in _table(tapp, TelemetryEvent)]
    assert rows == [("api_assets", "api_assets.view", "token", "ok"),
                    ("api_assets", "api_assets.view", "anonymous", "denied")]


# ------------------------------------------------------------------ unhandled errors (design call 21)
def test_an_unhandled_error_stores_its_type_and_frames_but_never_its_message(tapp):
    def probe_error(request: Request, asset_id: int):
        raise ValueError("secret ann.marker@example.org")

    tapp.add_api_route("/assets/{asset_id}/probe-error", probe_error, methods=["GET"])
    response = TestClient(tapp, raise_server_exceptions=False).get("/assets/3/probe-error")
    assert response.status_code == 500 and "secret" not in response.text
    tapp.state.telemetry.flush()
    (error,) = _table(tapp, TelemetryError)
    assert (error["feature"], error["action"], error["version"], error["error_type"]) == (
        "assets", "assets.view", APP_VERSION, "ValueError")
    assert error["stack"] and all(re.fullmatch(r"[^\s:]+\.py:\d+ \S+", frame) for frame in error["stack"])
    assert error["stack"][-1].startswith("test_telemetry.py:") and error["stack"][-1].endswith(" probe_error")
    (event,) = _table(tapp, TelemetryEvent)
    assert (event["feature"], event["action"], event["outcome"]) == ("assets", "assets.view", "error")
    everything = repr(_table(tapp, TelemetryEvent)) + repr(_table(tapp, TelemetryError)) + repr(
        _table(tapp, TelemetryDaily))
    for word in ("secret", "ann.marker", "example.org", "@"):
        assert word not in everything


# ------------------------------------------------------------------ roll-up and deletion (design call 24)
def _event(db, at, outcome="ok", person=None, duration=10, version="2.50.0"):
    db.add(TelemetryEvent(at=at, feature="assets", action="assets.view", role="owner", outcome=outcome,
                          duration_ms=duration, version=version, person=person))


def _daily(db):
    return [(d.day.isoformat(), d.feature, d.action, d.role, d.outcome, d.version, d.count, d.total_ms, d.max_ms,
             d.people) for d in db.query(TelemetryDaily).order_by(TelemetryDaily.day, TelemetryDaily.outcome).all()]


def test_events_older_than_90_days_roll_up_and_events_of_89_days_stay(db):
    now = utcnow()
    for duration, person in [(10, "a" * 32), (20, "a" * 32), (30, "b" * 32)]:
        _event(db, now - timedelta(days=91), person=person, duration=duration)
    _event(db, now - timedelta(days=120), outcome="error", duration=5)
    _event(db, now - timedelta(days=120), outcome="error", duration=5)
    _event(db, now - timedelta(days=89), person="c" * 32)
    _event(db, now - timedelta(days=89), person="c" * 32)
    db.commit()
    assert telemetry.housekeeping(db) == (5, 0, 0)
    db.commit()
    assert db.query(TelemetryEvent).count() == 2
    assert db.query(TelemetryEvent).filter(TelemetryEvent.at < now - timedelta(days=89)).count() == 0
    old = (now - timedelta(days=91)).date().isoformat()
    older = (now - timedelta(days=120)).date().isoformat()
    assert _daily(db) == [
        (older, "assets", "assets.view", "owner", "error", "2.50.0", 2, 10, 5, 0),
        (old, "assets", "assets.view", "owner", "ok", "2.50.0", 3, 60, 30, 2),
    ]
    assert telemetry.housekeeping(db) == (0, 0, 0)  # a second run changes nothing
    db.commit()
    assert len(_daily(db)) == 2


def test_daily_rows_older_than_two_years_go_and_newer_ones_stay(db):
    today = utcnow().date()
    for days in (731, 729):
        db.add(TelemetryDaily(day=today - timedelta(days=days), feature="assets", action="assets.view", role="owner",
                              outcome="ok", version="2.50.0", count=1, total_ms=1, max_ms=1, people=1))
    db.commit()
    assert telemetry.housekeeping(db) == (0, 1, 0)
    db.commit()
    assert [row[0] for row in _daily(db)] == [(today - timedelta(days=729)).isoformat()]


def test_errors_older_than_90_days_go_and_newer_ones_stay(db):
    now = utcnow()
    for days in (91, 89):
        db.add(TelemetryError(at=now - timedelta(days=days), feature="assets", action="assets.view", version="2.50.0",
                              error_type="ValueError", stack=["app/x.py:1 f"]))
    db.commit()
    assert telemetry.housekeeping(db) == (0, 0, 1)
    db.commit()
    (left,) = db.query(TelemetryError).all()
    assert left.at.date() == (now - timedelta(days=89)).date()

