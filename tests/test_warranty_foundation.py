"""Warranty dates from the maker (2.46.0, issue #79; docs/CONNECTORS-FIXES-2.46.0-SPEC.md, design calls 11 to 19):
the Lenovo client (connectors/warranty.py) against a fake Lenovo, and the lookups (app/register/services/warranty.py)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest

from app.connectors import warranty as makers
from app.connectors.base import HttpClient
from app.models import AppSetting, Asset, AuditEvent, User, WarrantyLookup
from app.register.services import warranty
from app.register.services.assets import next_asset_tag

ACTOR = "admin@example.test"
KEY = "lenovo-client-id-never-shown-0001"
NOW = datetime(2026, 12, 3, 9, 0)


class Lenovo:
    """POST /v2.5/warranty over httpx.MockTransport. ``known`` maps a serial to its answer object (without Serial);
    ``status`` answers every request with that HTTP status; ``throttle`` answers the first request 429."""

    def __init__(self, known=None, status=None, throttle=False):
        self.known = known if known is not None else {}
        self.status, self.throttle = status, throttle
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.throttle:
            self.throttle = False
            return httpx.Response(429, headers={"Retry-After": "0"})
        if request.headers.get("ClientID") != KEY:
            return httpx.Response(401, text="Authorization required")
        if self.status:
            return httpx.Response(self.status, text=KEY)
        serials = parse_qs(request.content.decode())["Serial"][0].split(",")
        out = []
        for serial in serials:
            answer = self.known.get(serial, {"ErrorCode": 100, "ErrorMessage": "Warranty data is not found"})
            out.append({"Serial": serial, **answer})
        return httpx.Response(200, json=out)

    def client(self, retries=0) -> HttpClient:
        http = HttpClient(max_retries=retries, max_sleep=0)
        http._client = httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=False)
        return http

    def sent(self) -> list[list[str]]:
        return [parse_qs(r.content.decode())["Serial"][0].split(",") for r in self.requests
                if r.headers.get("ClientID") == KEY]


def _found(start="2024-03-01", end="2027-02-28", upgrade_end=None):
    entries = [{"ID": "5WS0A", "Name": "Base warranty", "Type": "BASE", "Start": start, "End": end}]
    if upgrade_end:
        entries.append({"ID": "5PS0B", "Name": "Premier Support", "Type": "UPGRADE", "Start": end,
                        "End": upgrade_end + "T00:00:00Z"})
    return {"Product": "20XW", "InWarranty": True, "Warranty": entries}


def _asset(db, serial, manufacturer="LENOVO", category="hardware", stage="in_use", **kw):
    asset = Asset(asset_tag=next_asset_tag(db, category), name=f"Laptop {serial}", category=category,
                  manufacturer=manufacturer, serial_number=serial, lifecycle_stage=stage, **kw)
    db.add(asset)
    db.commit()
    return asset


@pytest.fixture()
def configured(db, settings):
    errors = warranty.save_settings(db, settings.encryption_key, {"lenovo_enabled": "1", "lenovo_key": KEY}, ACTOR)
    assert errors == []
    db.commit()


def run(db, settings, fake, now=NOW):
    result = warranty.run_lookups(db, settings.encryption_key, ACTOR, client_factory=fake.client, now=now)
    db.commit()
    return result


# ------------------------------------------------------------------ the client

def test_the_client_posts_serials_only_in_batches_of_twenty():
    fake = Lenovo()
    serials = [f"PF{i:06d}" for i in range(45)]
    with fake.client() as http:
        makers.LenovoClient(http, KEY).lookup(serials)
    batches = fake.sent()
    assert [len(b) for b in batches] == [20, 20, 5] and sum(batches, []) == serials
    request = fake.requests[0]
    assert request.url == makers.LENOVO_URL and request.method == "POST"
    assert set(parse_qs(request.content.decode())) == {"Serial"}  # nothing but the serial numbers


def test_dates_are_the_earliest_start_and_latest_end_over_warranty_and_contract():
    answer = makers.read_answer({**_found(upgrade_end="2029-02-28"),
                                 "Contract": [{"Start": "2023-12-01", "End": "2028-01-01", "SLA": "NBD"}]}, "PF1")
    assert answer.status == "found" and answer.start == date(2023, 12, 1) and answer.end == date(2029, 2, 28)
    assert {c["type"] for c in answer.cover} == {"BASE", "UPGRADE", "Contract"}
    assert makers.parse_day("28/02/2027") is None and makers.parse_day("2027-02-30") is None


def test_codes_100_and_101_are_not_found_and_ambiguous():
    assert makers.read_answer({"ErrorCode": 100}, "PF1").status == "not_found"
    assert makers.read_answer({"ErrorCode": "101"}, "PF1").status == "ambiguous"


def test_a_serial_a_comma_list_could_split_is_never_sent():
    fake = Lenovo()
    with fake.client() as http:
        makers.LenovoClient(http, KEY).lookup(["PF1,PF2", "PF 3", "PF4"])
    assert fake.sent() == [["PF4"]]


def test_a_refused_key_and_an_error_never_show_the_key():
    for fake in (Lenovo(status=500), Lenovo()):
        with fake.client() as http:
            client = makers.LenovoClient(http, KEY if fake.status else "wrong-key")
            with pytest.raises(makers.ConnectorError) as exc:
                client.test()
        assert KEY not in str(exc.value) and KEY not in repr(client)
    assert "401" in str(exc.value)


def test_test_connection_sends_the_fixed_serial_only(db, settings, configured):
    _asset(db, "PF0REAL1")
    fake = Lenovo()
    ok, message = warranty.test_connection(db, settings.encryption_key, client_factory=fake.client)
    assert ok and message.startswith("Connected") and fake.sent() == [[makers.TEST_SERIAL]]


def test_a_429_with_retry_after_is_retried():
    fake = Lenovo(known={"PF1": _found()}, throttle=True)
    with fake.client(retries=2) as http:
        answers = makers.LenovoClient(http, KEY).lookup(["PF1"])
    assert answers["PF1"].status == "found" and len(fake.requests) == 2


# ------------------------------------------------------------------ the lookups

def test_only_lenovo_hardware_with_a_real_serial_is_sent(db, settings, configured):
    lenovo = _asset(db, "PF0AAAA1", manufacturer="Lenovo Group")
    _asset(db, "DELL0001", manufacturer="Dell Inc.")
    _asset(db, "to be filled by o.e.m.")
    _asset(db, "123456789")  # a placeholder a firmware vendor leaves, with no space to fail the serial pattern
    _asset(db, "PF0RETIR", stage="retired")
    _asset(db, "PF0VIRTU", category="virtual")
    no_maker = _asset(db, "PF0NOMKR", manufacturer=None)
    fake = Lenovo(known={"PF0AAAA1": _found()})
    result = run(db, settings, fake)
    assert result.ok and fake.sent() == [["PF0AAAA1"]] and result.counts["sent"] == 1
    db.refresh(lenovo)
    assert lenovo.warranty_end == date(2027, 2, 28) and lenovo.warranty_start == date(2024, 3, 1)
    assert lenovo.attributes["field_sources"]["warranty_end"] == "lenovo"
    assert db.query(WarrantyLookup).filter(WarrantyLookup.asset_id == no_maker.id).count() == 0


def test_a_typed_date_is_kept_unless_the_admin_chose_to_replace_it(db, settings, configured):
    typed = _asset(db, "PF0TYPED", warranty_end=date(2026, 6, 30),
                   attributes={"field_sources": {"warranty_end": "manual"}})
    legacy = _asset(db, "PF0LEGCY", warranty_end=date(2025, 1, 1))  # a date from before 2.46.0, no mark
    fake = Lenovo(known={"PF0TYPED": _found(), "PF0LEGCY": _found()})
    run(db, settings, fake)
    db.refresh(typed)
    db.refresh(legacy)
    assert typed.warranty_end == date(2026, 6, 30) and legacy.warranty_end == date(2025, 1, 1)
    assert typed.warranty_start == date(2024, 3, 1)  # the empty start was filled
    typed_lookup = db.query(WarrantyLookup).filter(WarrantyLookup.asset_id == typed.id).one()
    assert typed_lookup.applied is False  # a start alone does not make the asset show the maker's dates
    lookup = db.query(WarrantyLookup).filter(WarrantyLookup.asset_id == legacy.id).one()
    assert lookup.status == "found" and lookup.warranty_end == date(2027, 2, 28)
    warranty.save_settings(db, settings.encryption_key, {"lenovo_enabled": "1", "replace_typed": "1"}, ACTOR)
    db.commit()
    run(db, settings, fake, now=NOW + timedelta(days=31))
    db.refresh(typed)
    assert typed.warranty_end == date(2027, 2, 28) and typed.attributes["field_sources"]["warranty_end"] == "lenovo"


def test_the_makers_own_date_is_refreshed_and_a_persons_change_takes_it_over(app, db, settings, configured):
    asset = _asset(db, "PF0REFRS")
    run(db, settings, Lenovo(known={"PF0REFRS": _found()}))
    run(db, settings, Lenovo(known={"PF0REFRS": _found(upgrade_end="2029-02-28")}), now=NOW + timedelta(days=31))
    db.refresh(asset)
    assert asset.warranty_end == date(2029, 2, 28)
    from app.register.services.assets import apply_asset_form

    form = {"name": asset.name, "category": "hardware", "lifecycle_stage": "in_use", "manufacturer": "LENOVO",
            "serial_number": "PF0REFRS", "warranty_start": "2024-03-01", "warranty_end": "2030-01-01", "currency": "GBP"}
    assert apply_asset_form(asset, form, db, settings) == []
    db.commit()
    assert asset.attributes["field_sources"]["warranty_end"] == "manual"
    assert asset.attributes["field_sources"]["warranty_start"] == "lenovo"  # unchanged, so still the maker's
    run(db, settings, Lenovo(known={"PF0REFRS": _found()}), now=NOW + timedelta(days=62))
    db.refresh(asset)
    assert asset.warranty_end == date(2030, 1, 1)


def test_a_maker_date_that_would_contradict_a_kept_date_changes_nothing(db, settings, configured):
    asset = _asset(db, "PF0CNFLT", warranty_start=date(2028, 1, 1),
                   attributes={"field_sources": {"warranty_start": "manual"}})
    run(db, settings, Lenovo(known={"PF0CNFLT": _found()}))
    db.refresh(asset)
    assert asset.warranty_end is None and asset.warranty_start == date(2028, 1, 1)


def test_not_found_and_ambiguous_change_nothing_and_are_recorded(db, settings, configured):
    asset = _asset(db, "PF0NOTFD", warranty_end=date(2026, 1, 1),
                   attributes={"field_sources": {"warranty_end": "lenovo"}})
    other = _asset(db, "PF0AMBIG")
    result = run(db, settings, Lenovo(known={"PF0AMBIG": {"ErrorCode": 101}}))
    assert result.counts["not_found"] == 2
    db.refresh(asset)
    assert asset.warranty_end == date(2026, 1, 1)
    statuses = {r.asset_id: r.status for r in db.query(WarrantyLookup).all()}
    assert statuses == {asset.id: "not_found", other.id: "ambiguous"}


def test_assets_are_checked_again_after_thirty_days_only(db, settings, configured):
    _asset(db, "PF0AGAIN")
    fake = Lenovo(known={"PF0AGAIN": _found()})
    run(db, settings, fake)
    run(db, settings, fake, now=NOW + timedelta(days=10))
    assert len(fake.sent()) == 1
    run(db, settings, fake, now=NOW + timedelta(days=31))
    assert len(fake.sent()) == 2


def test_nothing_runs_until_lenovo_is_on_with_a_key(db, settings):
    _asset(db, "PF0OFFFF")
    fake = Lenovo()
    result = run(db, settings, fake)
    assert not result.ok and fake.requests == []
    errors = warranty.save_settings(db, settings.encryption_key, {"lenovo_enabled": "1"}, ACTOR)
    assert [e.field for e in errors] == ["lenovo_key"]


def test_the_key_is_stored_encrypted_and_audited_without_its_value(db, settings, configured):
    row = db.get(AppSetting, warranty.SECRET_KEYS["lenovo"])
    assert KEY not in str(row.value)
    summaries = " ".join(e.summary + str(e.changes or "") for e in db.query(AuditEvent).all())
    assert "Set the Lenovo warranty client ID" in summaries and KEY not in summaries
    warranty.save_settings(db, settings.encryption_key, {"lenovo_enabled": "", "clear_lenovo_key": "1"}, ACTOR)
    db.commit()
    assert not warranty.config(db).has_key["lenovo"]


def test_a_failed_run_keeps_the_answers_already_applied_and_never_shows_the_key(db, settings, configured):
    first = _asset(db, "PF0BATCH")
    fake = Lenovo(status=503)
    result = run(db, settings, fake)
    assert not result.ok and KEY not in result.message and "503" in result.message
    db.refresh(first)
    assert first.warranty_end is None


def test_a_change_is_audited_with_its_dates(db, settings, configured):
    asset = _asset(db, "PF0AUDIT")
    run(db, settings, Lenovo(known={"PF0AUDIT": _found()}))
    event = db.query(AuditEvent).filter(AuditEvent.entity_id == asset.id, AuditEvent.action == "update").one()
    assert "from Lenovo" in event.summary and event.changes["warranty_end"] == [None, "2027-02-28"]


# ------------------------------------------------------------------ routes and the command line

def _client(app, db, role):
    from fastapi.testclient import TestClient

    n = db.query(User).count()
    user = User(email=f"{role}.wl{n}@example.test", display_name=role.title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    client.csrf = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


def test_the_settings_page_is_for_admins_only_and_never_shows_the_key(app, db, settings, configured):
    for role, status in (("staff", 403), ("viewer", 403), ("editor", 403), ("admin", 200)):
        assert _client(app, db, role).get("/admin/warranty").status_code == status, role
    page = _client(app, db, "admin").get("/admin/warranty").text
    assert KEY not in page and "Set" in page
    editor = _client(app, db, "editor")
    assert _client(app, db, "editor").get("/admin/warranty/edit").status_code == 403
    for path in ("/admin/warranty", "/admin/warranty/test", "/admin/warranty/run"):
        assert editor.post(path, data={"csrf_token": editor.csrf}).status_code == 403


def test_run_now_and_the_command_line(app, db, settings, configured, capsys, run_jobs):
    from app import cli

    _asset(db, "PF0CLI01")
    fake = Lenovo(known={"PF0CLI01": _found()})
    app.state.warranty_client_factory = fake.client
    admin = _client(app, db, "admin")
    assert admin.post("/admin/warranty/run", data={"csrf_token": admin.csrf}).status_code == 303
    assert fake.sent() == []  # queued for the worker (#411)
    assert run_jobs() == 1
    assert len(fake.sent()) == 1
    assert cli.main(["warranty-lookup"], app=app) == 0
    assert "warranty-lookup: ok" in capsys.readouterr().out


def test_duplicate_and_malformed_serials_are_recorded_as_skipped_and_leave_the_queue(db, settings, configured):
    """#350: every asset considered gets a lookup row, so none blocks the queue."""
    first = _asset(db, "PF0DUPE1")
    second = _asset(db, "PF0DUPE1")
    bad = _asset(db, "PF 0 BAD,1")
    placeholder = _asset(db, "to be filled by o.e.m.")
    good = _asset(db, "PF0GOOD1")
    fake = Lenovo(known={"PF0DUPE1": _found(), "PF0GOOD1": _found()})
    result = run(db, settings, fake)
    assert result.ok and fake.sent() == [["PF0DUPE1", "PF0GOOD1"]]
    assert result.counts["sent"] == 2 and result.counts["skipped"] == 3
    rows = {r.asset_id: r for r in db.query(WarrantyLookup).all()}
    assert set(rows) == {first.id, second.id, bad.id, placeholder.id, good.id}
    for asset in (second, bad, placeholder):
        assert rows[asset.id].status == "error" and rows[asset.id].note.startswith("Skipped:")
        assert rows[asset.id].applied is False
    assert "same serial number" in rows[second.id].note
    assert rows[first.id].status == "found"
    # A second run finds nothing due: the skipped ones are out of the queue until the recheck period passes.
    again = Lenovo()
    run(db, settings, again)
    assert again.sent() == []


def test_many_bad_serials_do_not_starve_the_good_ones(db, settings, configured, monkeypatch):
    monkeypatch.setattr(warranty, "MAX_PER_RUN", 2)
    for n in range(5):
        _asset(db, f"BAD {n}")
    _asset(db, "PF0LATE1")
    fake = Lenovo(known={"PF0LATE1": _found()})
    for _ in range(3):  # each run records the bad ones it met, so the good one is reached
        run(db, settings, fake)
    assert ["PF0LATE1"] in fake.sent()


def test_lost_stolen_devices_are_excluded_from_warranty_lookups(db, settings, configured):
    """#466: lost_stolen is in constants.INACTIVE_STAGES so warranty lookups never send it."""
    _asset(db, "PF0LOST1", stage="lost_stolen")
    _asset(db, "PF0DISP1", stage="disposed")
    _asset(db, "PF0ACTV1", stage="in_use")
    fake = Lenovo(known={"PF0ACTV1": _found()})
    result = run(db, settings, fake)
    assert result.ok and fake.sent() == [["PF0ACTV1"]]


def test_consider_deduplicates_serials_case_insensitively(db, settings, configured):
    """#472: 'pf123' and 'PF123' are the same serial in LenovoClient.lookup(); skip the second as a duplicate."""
    first = _asset(db, "pf0case1")
    second = _asset(db, "PF0CASE1")
    send, skipped = warranty.consider(db, now=NOW)
    assert [a.id for a in send] == [first.id]
    assert len(skipped) == 1 and skipped[0][0].id == second.id and "same serial number" in skipped[0][1]

    fake = Lenovo(known={"pf0case1": _found()})
    result = run(db, settings, fake)
    assert result.ok and result.counts["sent"] == 1 and result.counts["skipped"] == 1
    assert db.query(WarrantyLookup).filter_by(asset_id=first.id).one().status == "found"
    assert db.query(WarrantyLookup).filter_by(asset_id=second.id).one().status == "error"
