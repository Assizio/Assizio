"""Logs and health answers (2.50.0, #110; docs/HOSTING-READINESS-SPEC.md design calls 20 to 23).

Pins: scrub() masks what design call 21 names and keeps ordinary words; JsonFormatter writes one JSON object per
record with the base fields, the request id and job set from their context variables, and an exception as its type
and stack only; every response carries a fresh X-Request-ID; the request line carries the route's pattern and none of
the private detail; the health answers and their 503 bodies; uvicorn's access log is off; and the start-up retry of
the database.
"""
from __future__ import annotations

import io
import json
import logging
import re

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.exc import OperationalError

from app import migrate
from app.logging_setup import JOB, REQUEST_ID, JsonFormatter, scrub
from app.models import AppSetting, User
from app.product import SESSION_COOKIE
from app.platform.services import health, keyring
from tests.hosting_fixtures import hosted_app, hosted_env, hosted_settings, tunnel_client  # noqa: F401

TUNNEL_VISITOR = "203.0.113.9"


# ------------------------------------------------------------------ helpers
@pytest.fixture()
def json_lines():
    """Every log record from here on, written by JsonFormatter into a buffer (the server's journal, in tests)."""
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(JsonFormatter("acme"))
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    yield buffer
    root.removeHandler(handler)
    root.setLevel(previous)


def _lines(buffer: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in buffer.getvalue().splitlines() if line.strip()]


def _request_lines(buffer: io.StringIO) -> list[dict]:
    return [line for line in _lines(buffer) if line["logger"] == "assizio.request"]


class BrokenEngine:
    """Stands in for a database that refuses every connection."""

    def connect(self):
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))


class _Answering:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement):
        return None


class FlakyEngine:
    """Refuses the first ``failures`` connections, then answers (a database that starts late)."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.connects = 0

    def connect(self):
        self.connects += 1
        if self.connects <= self.failures:
            raise OperationalError("x", {}, Exception("y"))
        return _Answering()


# ------------------------------------------------------------------ scrub()
@pytest.mark.parametrize("text, expected", [
    ("Mail x.y@example.org now", "Mail <email> now"),
    ("token Qx7_Lp2vN9kRt4wYzA1bC3dE5fG6hJ8iK0mO-PqRsTu here", "token <hidden> here"),
    ("digest 9f86d081884c7d659a2feaa0c55ad0159f86d081884c7d659a2feaa0c55ad015 end", "digest <hidden> end"),
    ("https://x.example/a?code=abc", "https://x.example/a?<query>"),
    ("from 192.0.2.10 today", "from <address> today"),
    ("addr 2001:db8:0:0:0:0:0:1 seen", "addr <address> seen"),
    ("opened /invite/Qx7_Lp2vN9kRt4wYzA1bC3dE5fG6hJ8iK0mO-PqRsTu today", "opened /invite/<id> today"),
    ("reset /password/reset/Qx7_Lp2vN9kRt4wYzA1bC3dE5fG6hJ8iK0mO-PqRsTu today", "reset /password/reset/<id> today"),
    ("Scheduled job failed", "Scheduled job failed"),
    ("version 2.50.0 is ok", "version 2.50.0 is ok"),
])
def test_scrub_masks_personal_and_secret_detail_and_keeps_ordinary_words(text, expected):
    assert scrub(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("addr 2001:db8::1 seen", "addr <address> seen"),
    ("from fe80::1%eth0 now", "from <address> now"),
    ("mapped ::ffff:10.0.0.1 here", "mapped <address> here"),
    ("at 21:47:31 today", "at 21:47:31 today"),
])
def test_scrub_masks_compressed_ipv6_addresses_and_keeps_times(text, expected):
    assert scrub(text) == expected


# ------------------------------------------------------------------ JsonFormatter
def test_each_record_is_one_json_object_with_the_base_fields(json_lines):
    logging.getLogger("assizio.test").info("Checked %s", "the thing")
    [line] = [v for v in _lines(json_lines) if v["logger"] == "assizio.test"]
    assert set(line) == {"time", "level", "logger", "org", "message"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00", line["time"])
    assert line["level"] == "info"
    assert line["logger"] == "assizio.test"
    assert line["org"] == "acme"
    assert line["message"] == "Checked the thing"


def test_the_message_is_scrubbed(json_lines):
    logging.getLogger("assizio.test").info("mail to x.y@example.org from 192.0.2.10")
    [line] = [v for v in _lines(json_lines) if v["logger"] == "assizio.test"]
    assert line["message"] == "mail to <email> from <address>"


def test_a_request_id_is_added_inside_a_request_only(json_lines):
    log = logging.getLogger("assizio.test")
    token = REQUEST_ID.set("a" * 32)
    try:
        log.info("inside")
    finally:
        REQUEST_ID.reset(token)
    log.info("outside")
    inside, outside = [v for v in _lines(json_lines) if v["logger"] == "assizio.test"]
    assert inside["request_id"] == "a" * 32
    assert "request_id" not in outside


def test_a_job_name_is_added_inside_a_job_only(json_lines):
    log = logging.getLogger("assizio.test")
    token = JOB.set("sync")
    try:
        log.info("inside")
    finally:
        JOB.reset(token)
    log.info("outside")
    inside, outside = [v for v in _lines(json_lines) if v["logger"] == "assizio.test"]
    assert inside["job"] == "sync"
    assert "job" not in outside


def test_an_exception_is_its_type_and_stack_and_never_its_message(json_lines):
    try:
        raise ValueError("secret value 4242")
    except ValueError as exc:
        raised_on = exc.__traceback__.tb_lineno
        logging.getLogger("assizio.test").error("it broke", exc_info=True)
    raw = json_lines.getvalue()
    assert "4242" not in raw and "secret value" not in raw
    [line] = [v for v in _lines(json_lines) if v["logger"] == "assizio.test"]
    assert line["error"] == "ValueError"
    assert line["stack"] == [
        f"test_logging_health.py:{raised_on} test_an_exception_is_its_type_and_stack_and_never_its_message"]


# ------------------------------------------------------------------ over HTTP
def test_every_response_carries_a_fresh_request_id(client):
    first = client.get("/login").headers["x-request-id"]
    second = client.get("/login").headers["x-request-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", first) and re.fullmatch(r"[0-9a-f]{32}", second)
    assert first != second


def test_the_request_line_has_the_route_pattern_and_no_private_detail(hosted_app, json_lines):
    client = tunnel_client(hosted_app)
    with hosted_app.state.session_factory() as db:
        admin_id = db.query(User).filter_by(email="admin@example.test").one().id
    assert client.post(f"/test/sign-in/{admin_id}").status_code == 200
    cookie = client.cookies.get(SESSION_COOKIE)
    assert cookie

    response = client.get("/assets/12345?q=private-search-words", headers={"CF-Connecting-IP": TUNNEL_VISITOR})
    [line] = [v for v in _request_lines(json_lines) if v.get("route") == "/assets/{asset_id}"]
    assert line["method"] == "GET"
    assert line["message"] == "request"
    assert line["request_id"] == response.headers["x-request-id"]
    text = json.dumps(line)
    for private in ("12345", "private-search-words", cookie, TUNNEL_VISITOR, "203.0.113", "admin@example.test"):
        assert private not in text, private


def test_health_answers_write_no_request_line(client, json_lines):
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200
    assert _request_lines(json_lines) == []


def test_uvicorn_access_log_is_switched_off(app):
    assert logging.getLogger("uvicorn.access").disabled is True


# ------------------------------------------------------------------ health answers
def test_healthz_is_ok_while_the_database_is_broken(app, client):
    app.state.engine = BrokenEngine()
    response = client.get("/healthz")
    assert response.status_code == 200 and response.text == "ok"


def test_readyz_is_ok_when_database_schema_and_key_are_right(client):
    response = client.get("/readyz")
    assert response.status_code == 200 and response.text == "ok"


def test_readyz_is_not_ready_when_the_database_is_broken(app, client):
    app.state.engine = BrokenEngine()
    response = client.get("/readyz")
    assert response.status_code == 503 and response.text == "not ready"


def test_readyz_is_not_ready_when_the_schema_is_behind(client, monkeypatch):
    monkeypatch.setattr(migrate, "current_revision", lambda engine: "0000")
    response = client.get("/readyz")
    assert response.status_code == 503 and response.text == "not ready"


def test_readyz_is_not_ready_when_the_key_cannot_decrypt_the_check_value(app, client):
    with app.state.session_factory() as db:
        db.get(AppSetting, keyring.CHECK_SETTING).value = Fernet(Fernet.generate_key()).encrypt(b"x").decode()
        db.commit()
    response = client.get("/readyz")
    assert response.status_code == 503 and response.text == "not ready"


# ------------------------------------------------------------------ start-up retry
def test_start_up_waits_for_a_database_that_comes_up_late():
    engine = FlakyEngine(failures=2)
    waits: list[float] = []
    health.wait_for_database(engine, sleep=waits.append)
    assert waits == [1.0, 2.0]
    assert engine.connects == 3


def test_start_up_gives_up_after_five_tries_over_about_fifteen_seconds():
    engine = FlakyEngine(failures=99)
    waits: list[float] = []
    with pytest.raises(OperationalError):
        health.wait_for_database(engine, sleep=waits.append)
    assert engine.connects == 5
    assert waits == [1.0, 2.0, 4.0, 8.0]
    assert sum(waits) == 15.0
