"""Scheduled job results (2.50.0, #110; docs/HOSTING-READINESS-SPEC.md design calls 24 and 25).

Pins: every run records one job_runs row with its outcome, exit code, duration and scrubbed summary; a crash is
recorded and logged as its type only; a failed run emails every active support account and nobody else through the
register's mail settings, and without mail the error line is the alert; the internal email is not on the wording
page; the CLI records scheduled commands and not the others; rows past 400 days go.

Core's tests. Those that need ee/ are in ee/tests/test_job_runs.py.
"""

from __future__ import annotations

import io
import json
import logging
from datetime import timedelta

import pytest

from app import cli
from app.logging_setup import JsonFormatter
from app.models import JobRun, SupportOperator, utcnow
from app.platform.services import job_runs, mail


ACTOR = "admin@example.test"


SMTP_FORM = {"transport": "smtp", "from_address": "assets@example.org", "smtp_host": "relay.example.org",
             "smtp_security": "none", "smtp_port": "25"}


# ------------------------------------------------------------------ helpers
class Outbox:
    """Stands in for the mail server: records (to, subject, text) for every message."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def factory(self, config, context):
        outbox = self

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def ehlo(self):
                pass

            def send_message(self, msg, from_addr=None, to_addrs=None):
                outbox.sent.append((to_addrs[0], str(msg["Subject"]), msg.get_body(("plain",)).get_content()))

        return Conn()


@pytest.fixture()
def outbox(monkeypatch, app, settings):
    """Mail set up (SMTP to a fake server) so a failed job can be emailed."""
    box = Outbox()
    monkeypatch.setattr(mail, "smtp_factory", box.factory)
    with app.state.session_factory() as db:
        assert mail.save(db, settings.encryption_key, SMTP_FORM, ACTOR) == []
        db.commit()
    return box


@pytest.fixture()
def json_lines():
    """Every log record from here on, as JsonFormatter writes it."""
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


def _runs(app) -> list[dict]:
    with app.state.session_factory() as db:
        rows = db.query(JobRun).order_by(JobRun.id).all()
        return [{c: getattr(r, c) for c in ("job", "ok", "exit_code", "duration_ms", "message", "notified",
                                            "started_at", "finished_at")} for r in rows]


def _operators(app) -> None:
    """Two support accounts: one active, one switched off. Nobody else is a support account."""
    with app.state.session_factory() as db:
        db.add(SupportOperator(email="ops-active@example.org", display_name="Ops", password_hash="x",
                               mfa_secret="x", is_active=True))
        db.add(SupportOperator(email="ops-off@example.org", display_name="Old", password_hash="x",
                               mfa_secret="x", is_active=False))
        db.commit()


def _boom():
    raise RuntimeError("password=hunter2 for x@example.org")


# ------------------------------------------------------------------ recording a run
def test_a_run_that_returns_zero_is_recorded_as_ok(app):
    assert job_runs.run(app.state.session_factory, "email-alerts", lambda: 0, app.state.settings) == 0
    [row] = _runs(app)
    assert row["job"] == "email-alerts"
    assert row["ok"] is True and row["exit_code"] == 0
    assert row["duration_ms"] >= 0
    assert row["finished_at"] is not None
    assert row["message"] == "finished" and row["notified"] is False


def test_a_run_that_returns_one_is_recorded_as_failed(app):
    assert job_runs.run(app.state.session_factory, "email-alerts", lambda: 1, app.state.settings) == 1
    [row] = _runs(app)
    assert row["ok"] is False and row["exit_code"] == 1
    assert row["message"] == "finished with exit code 1"


def test_a_crash_is_recorded_and_logged_without_its_message(app, json_lines):
    assert job_runs.run(app.state.session_factory, "email-alerts", _boom, app.state.settings) == 1
    [row] = _runs(app)
    assert row["ok"] is False and row["exit_code"] == 1
    assert row["message"] == "stopped with an unexpected error (RuntimeError)"
    raw = json_lines.getvalue()
    assert "hunter2" not in raw and "x@example.org" not in raw
    crash = [v for v in _lines(json_lines) if v["level"] == "error" and v["logger"] == "assizio.jobs"]
    assert crash[0]["message"] == "job email-alerts failed with RuntimeError"
    assert crash[0]["error"] == "RuntimeError"
    assert "hunter2" not in json.dumps(crash)


# ------------------------------------------------------------------ alerting support
def test_a_failed_run_emails_every_active_support_account_and_nobody_else(app, outbox):
    _operators(app)
    assert job_runs.run(app.state.session_factory, "email-alerts", lambda: 1, app.state.settings) == 1
    [(to, subject, body)] = outbox.sent  # exactly one email
    assert to == "ops-active@example.org"
    assert subject == "your organisation: scheduled job email-alerts failed"
    assert "The scheduled job email-alerts" in body
    [row] = _runs(app)
    assert row["notified"] is True


def test_without_mail_no_email_goes_and_the_error_line_is_the_alert(app, monkeypatch, json_lines):
    def must_not_connect(config, context):
        raise AssertionError("no mail should be sent")

    monkeypatch.setattr(mail, "smtp_factory", must_not_connect)
    _operators(app)
    assert job_runs.run(app.state.session_factory, "email-alerts", lambda: 1, app.state.settings) == 1
    [row] = _runs(app)
    assert row["notified"] is False
    messages = [v["message"] for v in _lines(json_lines) if v["level"] == "error"]
    assert ("job email-alerts failed and no support email could be sent "
            "(no support account or email not set up)") in messages


def test_a_successful_run_sends_nothing(app, outbox):
    _operators(app)
    assert job_runs.run(app.state.session_factory, "email-alerts", lambda: 0, app.state.settings) == 0
    assert outbox.sent == []
    [row] = _runs(app)
    assert row["notified"] is False


# ------------------------------------------------------------------ the wording page
def test_the_internal_email_is_not_on_the_wording_page(admin_client):
    page = admin_client.get("/admin/email/templates")
    assert page.status_code == 200
    assert mail.TEMPLATES["test"].name in page.text  # the page lists the organisation's own emails
    assert "Scheduled job failed" not in page.text
    assert admin_client.get("/admin/email/templates/job_failed").status_code == 404


def test_a_command_that_is_not_scheduled_records_nothing(app, capsys):
    assert cli.main(["mfa-reset", ACTOR], app=app) == 1  # the admin has no authenticator app to reset
    assert _runs(app) == []


# ------------------------------------------------------------------ retention
def test_rows_older_than_400_days_go_when_the_next_run_is_recorded(app):
    now = utcnow()
    with app.state.session_factory() as db:
        for days, message in ((401, "old"), (399, "kept")):
            started = now - timedelta(days=days)
            db.add(JobRun(job="sync", started_at=started, finished_at=started, ok=True, exit_code=0,
                          duration_ms=1, message=message, notified=False))
        db.commit()
    job_runs.run(app.state.session_factory, "sync", lambda: 0, app.state.settings)
    assert [row["message"] for row in _runs(app)] == ["kept", "finished"]


def test_quick_answers_success_writes_no_job_run_and_triggers_no_delete(app, outbox):
    """#475(2): 1-minute quick-answers no-op/ok runs do not bloat job_runs or run per-minute DELETEs."""
    with app.state.session_factory() as db:
        old_time = utcnow() - timedelta(days=job_runs.KEEP_DAYS + 1)
        db.add(JobRun(job="sync", started_at=old_time, finished_at=old_time, ok=True, exit_code=0,
                      duration_ms=1, message="old", notified=False))
        db.commit()

    assert job_runs.run(app.state.session_factory, "quick-answers", lambda: 0, app.state.settings) == 0
    assert [r["job"] for r in _runs(app)] == ["sync"]  # no quick-answers row, and old row was NOT deleted

    # A failing quick-answers run IS still recorded and alerts support, without running a DELETE query
    _operators(app)
    assert job_runs.run(app.state.session_factory, "quick-answers", lambda: 1, app.state.settings) == 1
    assert [(r["job"], r["ok"], r["notified"]) for r in _runs(app)] == [
        ("sync", True, False),
        ("quick-answers", False, True),
    ]

    # Hourly housekeeping (jobs.prune) cleans up old job_runs rows
    from app.platform.services import jobs

    with app.state.session_factory() as db:
        jobs.prune(db)
    assert [r["job"] for r in _runs(app)] == ["quick-answers"]
