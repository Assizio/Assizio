"""``python -m app.cli fleet-status`` (#413, docs/HOSTED-SERVICE-SPEC.md call 32): one JSON line for the fleet tool."""
from __future__ import annotations

import json
import secrets
from datetime import timedelta

from app import __version__, cli
from app.models import TelemetryDaily, TelemetryEvent, utcnow


def _status(capsys) -> dict:
    lines = [line for line in capsys.readouterr().out.splitlines() if '"fleet_status"' in line]
    assert len(lines) == 1
    return json.loads(lines[0])


def test_a_fresh_register_reports_ready_and_no_backups(app, capsys):
    capsys.readouterr()
    assert cli.main(["fleet-status"], app=app) == 0
    data = _status(capsys)
    assert data["fleet_status"] == 1 and data["version"] == __version__ and data["ready"] is True
    assert {k: v["state"] for k, v in data["backups"].items()} == {
        "nightly": "never", "monthly": "never", "server": "never", "restore_test": "never"}
    assert data["backup_problems"] == [
        "Nightly copy: none finished in the last 26 hours.",
        "Daily server backup: none finished in the last 26 hours.",
    ]
    assert data["telemetry"]["requests"] == 0


def test_backup_results_appear_with_their_time_and_state_but_no_message(app, capsys):
    cli.main(["backup-record", "--kind", "nightly", "--ok", "--message", "SECRET-ACCOUNT-NAME"], app=app)
    cli.main(["backup-record", "--kind", "server", "--failed", "--message", "server backup Failed"], app=app)
    capsys.readouterr()
    cli.main(["fleet-status"], app=app)
    data = _status(capsys)
    assert data["backups"]["nightly"]["state"] == "ok" and data["backups"]["nightly"]["finished_at"].endswith("Z")
    assert data["backups"]["server"]["state"] == "failed"
    assert data["backup_problems"] == ["Daily server backup: the latest one failed."]
    assert "SECRET-ACCOUNT-NAME" not in json.dumps(data)


def test_telemetry_is_yesterdays_totals_with_counts_only(app, db, capsys):
    yesterday = utcnow().date() - timedelta(days=1)
    person = secrets.token_hex(16)
    db.add(TelemetryDaily(day=yesterday, feature="assets", action="assets.view", role="owner", outcome="ok",
                          version="3.5.0", count=10, total_ms=500, max_ms=90, people=3))
    db.add(TelemetryDaily(day=yesterday, feature="assets", action="assets.edit", role="owner", outcome="error",
                          version="3.5.0", count=2, total_ms=100, max_ms=60, people=1))
    db.add(TelemetryDaily(day=yesterday - timedelta(days=1), feature="assets", action="assets.view", role="owner",
                          outcome="ok", version="3.4.0", count=99, total_ms=1, max_ms=1, people=9))
    db.add(TelemetryEvent(at=utcnow(), feature="assets", action="assets.view", role="owner", outcome="ok",
                          duration_ms=1, version="3.5.0", person=person))
    db.commit()
    capsys.readouterr()
    cli.main(["fleet-status"], app=app)
    out = capsys.readouterr().out
    assert person not in out
    telemetry = json.loads([line for line in out.splitlines() if '"fleet_status"' in line][0])["telemetry"]
    assert telemetry["day"] == yesterday.isoformat()
    assert (telemetry["requests"], telemetry["errors"], telemetry["denied"], telemetry["people"]) == (12, 2, 0, 3)
    assert telemetry["versions"] == ["3.5.0"]
