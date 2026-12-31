"""``python -m app.cli fleet-status`` (#413, docs/HOSTED-SERVICE-SPEC.md call 32): one JSON line for the fleet tool."""
from __future__ import annotations

import json

from app import __version__, cli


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
    assert "telemetry" not in data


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
