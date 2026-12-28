"""The 2.51.0 commands (docs/HOSTED-SERVICE-SPEC.md, design calls 5, 8, 12 to 14, 23 and 24): backup-record, backup-check,
backup-seal and backup-open through their standard streams, and the telemetry commands, through app.cli.main."""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import sys
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app import cli
from app.models import BackupRun, TelemetryDaily, TelemetryEvent, utcnow
from app.platform.services import backup_seal

SHOW_KEY_TEXT = "MARKER-7781-not-a-key"


class _Stream:
    """A standard stream with a byte buffer, as the commands use them."""

    def __init__(self, data: bytes = b""):
        self.buffer = io.BytesIO(data)


def _lines(text: str) -> list[str]:
    """The command's own lines: the job wrapper's JSON log lines are left out."""
    return [line for line in text.splitlines() if not line.startswith("{")]


# ------------------------------------------------------------------ backup-record (design call 12)
def test_backup_record_stores_an_ok_result_with_its_size_start_and_message(app, db, capsys):
    capsys.readouterr()
    code = cli.main(["backup-record", "--kind", "nightly", "--ok", "--size", "1234",
                     "--started", "2026-12-04T02:30:00Z", "--message", "Copied"], app=app)
    assert code == 0
    assert _lines(capsys.readouterr().out) == ["nightly: recorded (ok)"]
    (row,) = db.query(BackupRun).all()
    assert (row.kind, row.ok, row.size_bytes, row.started_at, row.message) == (
        "nightly", True, 1234, datetime(2026, 12, 4, 2, 30), "Copied")


def test_backup_record_stores_a_failed_result(app, db, capsys):
    capsys.readouterr()
    assert cli.main(["backup-record", "--kind", "server", "--failed", "--message", "vault job failed"], app=app) == 0
    assert _lines(capsys.readouterr().out) == ["server: recorded (failed)"]
    (row,) = db.query(BackupRun).all()
    assert (row.kind, row.ok, row.message) == ("server", False, "vault job failed")


def test_an_offset_in_started_is_stored_as_utc(app, db):
    assert cli.main(["backup-record", "--kind", "nightly", "--ok", "--started", "2026-12-04T03:30:00+01:00"],
                    app=app) == 0
    (row,) = db.query(BackupRun).all()
    assert row.started_at == datetime(2026, 12, 4, 2, 30)  # --started is UTC; +01:00 is an hour earlier in UTC


def test_a_bad_started_time_is_refused_and_nothing_is_stored(app, db, capsys):
    capsys.readouterr()
    assert cli.main(["backup-record", "--kind", "nightly", "--ok", "--started", "yesterday"], app=app) == 1
    assert _lines(capsys.readouterr().out) == ["--started must be an ISO 8601 time."]
    assert db.query(BackupRun).count() == 0


def test_a_negative_size_is_refused_and_nothing_is_stored(app, db, capsys):
    capsys.readouterr()
    assert cli.main(["backup-record", "--kind", "nightly", "--ok", "--size", "-5"], app=app) == 1
    assert _lines(capsys.readouterr().out) == ["The size cannot be negative."]
    assert db.query(BackupRun).count() == 0


def test_an_unknown_kind_is_refused_by_the_parser(app, db):
    with pytest.raises(SystemExit) as refused:
        cli.main(["backup-record", "--kind", "weekly", "--ok"], app=app)
    assert refused.value.code == 2
    assert db.query(BackupRun).count() == 0


def test_the_outcome_must_be_ok_or_failed_and_not_both(app):
    with pytest.raises(SystemExit) as refused:
        cli.main(["backup-record", "--kind", "nightly", "--ok", "--failed"], app=app)
    assert refused.value.code == 2


# ------------------------------------------------------------------ backup-check (design call 14)
def test_backup_check_fails_and_names_both_when_nothing_has_been_recorded(app, capsys):
    capsys.readouterr()
    assert cli.main(["backup-check"], app=app) == 1
    assert _lines(capsys.readouterr().out) == [
        "Nightly copy: none finished in the last 26 hours.",
        "Daily server backup: none finished in the last 26 hours.",
    ]


def test_backup_check_passes_when_the_nightly_copy_and_the_server_backup_are_fresh(app, capsys):
    assert cli.main(["backup-record", "--kind", "nightly", "--ok"], app=app) == 0
    assert cli.main(["backup-record", "--kind", "server", "--ok"], app=app) == 0
    capsys.readouterr()
    assert cli.main(["backup-check"], app=app) == 0
    assert _lines(capsys.readouterr().out) == [
        "backup-check: ok - the nightly copy and the server backup are current."]


def test_backup_check_fails_when_the_latest_server_backup_failed(app, capsys):
    assert cli.main(["backup-record", "--kind", "nightly", "--ok"], app=app) == 0
    assert cli.main(["backup-record", "--kind", "server", "--ok"], app=app) == 0
    assert cli.main(["backup-record", "--kind", "server", "--failed"], app=app) == 0
    capsys.readouterr()
    assert cli.main(["backup-check"], app=app) == 1
    assert _lines(capsys.readouterr().out) == ["Daily server backup: the latest one failed."]


def test_backup_check_fails_when_the_nightly_copy_is_older_than_26_hours(app, db, capsys):
    now = utcnow()
    db.add(BackupRun(kind="nightly", started_at=now - timedelta(hours=27), finished_at=now - timedelta(hours=27),
                     ok=True, message=""))
    db.add(BackupRun(kind="server", started_at=now, finished_at=now, ok=True, message=""))
    db.commit()
    capsys.readouterr()
    assert cli.main(["backup-check"], app=app) == 1
    assert _lines(capsys.readouterr().out) == ["Nightly copy: none finished in the last 26 hours."]


# ------------------------------------------------------------------ backup-seal and backup-open (design calls 8 and 9)
def test_seal_then_open_gives_back_the_same_bytes_through_the_standard_streams(monkeypatch, tmp_path, capsys):
    public, private = backup_seal.generate_keypair()
    monkeypatch.setenv("BACKUP_PUBLIC_KEY", public)
    plain = os.urandom(backup_seal.CHUNK + 1000)
    out = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(plain))
    monkeypatch.setattr(sys, "stdout", out)
    assert cli.main(["backup-seal"]) == 0
    sealed = out.buffer.getvalue()
    assert sealed.startswith(backup_seal.MAGIC) and plain[:64] not in sealed
    summary = capsys.readouterr().err.strip().splitlines()[-1]  # an unsigned copy warns first (#355)
    assert summary == (f"sealed {len(plain)} bytes into {len(sealed)}; "
                       f"sha256 {hashlib.sha256(sealed).hexdigest()}")

    key_file = tmp_path / "private.pem"
    key_file.write_bytes(private)
    back = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(sealed))
    monkeypatch.setattr(sys, "stdout", back)
    assert cli.main(["backup-open", "--private-key-file", str(key_file)]) == 0
    assert back.buffer.getvalue() == plain


def test_a_missing_public_key_stops_the_seal_with_exit_1_and_writes_nothing(monkeypatch, capsys):
    monkeypatch.delenv("BACKUP_PUBLIC_KEY", raising=False)
    out = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(b"dump bytes"))
    monkeypatch.setattr(sys, "stdout", out)
    assert cli.main(["backup-seal"]) == 1
    assert capsys.readouterr().err == "BACKUP_PUBLIC_KEY is not an X25519 public key.\n"
    assert out.buffer.getvalue() == b""


def test_a_bad_public_key_stops_the_seal_and_its_value_is_never_echoed(monkeypatch, capsys):
    monkeypatch.setenv("BACKUP_PUBLIC_KEY", "-----BEGIN PUBLIC KEY-----\n" + SHOW_KEY_TEXT + "\n-----END PUBLIC KEY-----")
    out = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(b"dump bytes"))
    monkeypatch.setattr(sys, "stdout", out)
    assert cli.main(["backup-seal"]) == 1
    captured = capsys.readouterr()
    assert captured.err == "BACKUP_PUBLIC_KEY is not an X25519 public key.\n"
    assert SHOW_KEY_TEXT not in captured.out + captured.err
    assert out.buffer.getvalue() == b""


def test_opening_with_the_wrong_private_key_exits_1_and_writes_nothing(monkeypatch, tmp_path, capsys):
    public, _private = backup_seal.generate_keypair()
    _other_public, other_private = backup_seal.generate_keypair()
    monkeypatch.setenv("BACKUP_PUBLIC_KEY", public)
    sealed_out = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(b"rows and more rows"))
    monkeypatch.setattr(sys, "stdout", sealed_out)
    assert cli.main(["backup-seal"]) == 0
    key_file = tmp_path / "other.pem"
    key_file.write_bytes(other_private)
    out = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(sealed_out.buffer.getvalue()))
    monkeypatch.setattr(sys, "stdout", out)
    capsys.readouterr()
    assert cli.main(["backup-open", "--private-key-file", str(key_file)]) == 1
    assert capsys.readouterr().err == "This copy was encrypted to a different key.\n"
    assert out.buffer.getvalue() == b""


def test_a_private_key_file_that_is_not_a_key_exits_1(monkeypatch, tmp_path, capsys):
    key_file = tmp_path / "bad.pem"
    key_file.write_bytes(b"not a key at all")
    monkeypatch.setattr(sys, "stdin", _Stream(b""))
    monkeypatch.setattr(sys, "stdout", _Stream())
    assert cli.main(["backup-open", "--private-key-file", str(key_file)]) == 1
    assert capsys.readouterr().err == "The private key file is not an unencrypted PEM private key.\n"


# ------------------------------------------------------------------ the telemetry commands (design calls 23 and 24)
def test_telemetry_export_csv_gives_the_daily_totals_and_today_with_no_person_code(app, db, capsys):
    today = utcnow().date()
    person_a, person_b = secrets.token_hex(16), secrets.token_hex(16)
    db.add(TelemetryDaily(day=today - timedelta(days=3), feature="assets", action="assets.view", role="owner",
                          outcome="ok", version="2.50.0", count=7, total_ms=900, max_ms=300, people=2))
    db.add(TelemetryEvent(at=utcnow(), feature="assets", action="assets.view", role="owner", outcome="ok",
                          duration_ms=100, version="2.51.0", person=person_a))
    db.add(TelemetryEvent(at=utcnow(), feature="assets", action="assets.view", role="owner", outcome="ok",
                          duration_ms=250, version="2.51.0", person=person_b))
    db.commit()
    capsys.readouterr()
    assert cli.main(["telemetry-export", "--format", "csv"], app=app) == 0
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "day,feature,action,role,outcome,version,count,total_ms,max_ms,people",
        f"{(today - timedelta(days=3)).isoformat()},assets,assets.view,owner,ok,2.50.0,7,900,300,2",
        f"{today.isoformat()},assets,assets.view,owner,ok,2.51.0,2,350,250,2",
    ]
    assert person_a not in out and person_b not in out


def test_telemetry_export_json_gives_the_same_rows(app, db, capsys):
    today = utcnow().date()
    person = secrets.token_hex(16)
    db.add(TelemetryEvent(at=utcnow(), feature="support", action="support.view", role="support", outcome="ok",
                          duration_ms=40, version="2.51.0", person=person))
    db.commit()
    capsys.readouterr()
    assert cli.main(["telemetry-export", "--format", "json", "--days", "30"], app=app) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == [{
        "day": today.isoformat(), "feature": "support", "action": "support.view", "role": "support", "outcome": "ok",
        "version": "2.51.0", "count": 1, "total_ms": 40, "max_ms": 40, "people": 1}]
    assert person not in out


def test_telemetry_housekeeping_rolls_up_and_prints_its_summary(app, db, capsys):
    for _ in range(2):
        db.add(TelemetryEvent(at=utcnow() - timedelta(days=100), feature="assets", action="assets.view", role="owner",
                              outcome="ok", duration_ms=5, version="2.50.0", person=None))
    db.commit()
    capsys.readouterr()
    assert cli.main(["telemetry-housekeeping"], app=app) == 0
    assert _lines(capsys.readouterr().out) == [
        "telemetry-housekeeping: ok - 2 events rolled into daily totals; 0 old daily rows and 0 old errors deleted."]
    assert db.query(TelemetryEvent).count() == 0


def test_telemetry_warnings_with_no_intake_prints_its_summary_and_exits_0(app, capsys):
    app.state.settings = replace(app.state.settings, problem_intake_url="", problem_intake_key="")
    capsys.readouterr()
    assert cli.main(["telemetry-warnings"], app=app) == 0
    assert _lines(capsys.readouterr().out) == ["telemetry-warnings: ok - 0 new warnings; nothing to send."]
