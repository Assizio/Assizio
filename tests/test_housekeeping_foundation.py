"""Database housekeeping (2.14.0): exact money, dead-run detection through run locks, the connect-time
address check, the admin Unlock action and next_asset_tag from SQL (docs/HOUSEKEEPING-SPEC.md; FINAL).

Core's tests. Those that need ee/ are in ee/tests/test_housekeeping_foundation.py.
"""

from __future__ import annotations

import ssl
import time
from datetime import timedelta
from decimal import Decimal

import httpcore
import pytest
from sqlalchemy import text

from app.connectors import base
from app.connectors.base import ConnectorError, GuardedBackend, HttpClient, address_problem
from app.connectors.reconcile import ABANDONED, RUN_LOCK_CLASS, abandon_dead_runs, execute_sync, run_is_alive
from app.main import create_app
from app.models import AuditEvent, Contract, Integration, IntegrationRun, User, utcnow
from app.platform.services import money
from app.register.services.assets import next_asset_tag
from tests.test_reconcile import FakeConnector, dev  # noqa: F401


# ------------------------------------------------------------------ money
@pytest.mark.parametrize("raw,expected", [("", None), (None, None), ("12.5", Decimal("12.50")), ("0", Decimal("0.00")),
                                          ("2.50", Decimal("2.50")), ("1,200.00", Decimal("1200.00")),
                                          ("1,234.56", Decimal("1234.56")), ("10,000", Decimal("10000.00")),
                                          ("12.340", Decimal("12.34")), ("999999999999.99", money.MAX_MONEY)])
def test_parse_money_accepts(raw, expected):
    assert money.parse_money(raw, "Cost") == (expected, None)


@pytest.mark.parametrize("raw,message", [("12.345", "at most 2 decimal places"), ("-1", "zero or more"),
                                         ("NaN", "ordinary number"), ("Infinity", "ordinary number"),
                                         ("1e999", "ordinary number"), ("abc", "must be a number"),
                                         ("1000000000000", "at most"),
                                         ("2,50", "full stop"), ("12,5", "full stop"),
                                         ("1,23", "full stop"), ("1,23,4", "full stop"),
                                         ("0,500", "full stop"), ("0,050", "full stop"), ("0,000", "full stop"),
                                         (",500", "full stop"), ("1000,000", "full stop")])
def test_parse_money_refuses(raw, message):
    value, problem = money.parse_money(raw, "Cost")
    assert value is None and problem.startswith("Cost") and message in problem


def test_money_columns_are_numeric(db):
    rows = dict(db.execute(text(
        "SELECT table_name || '.' || column_name, data_type || ':' || numeric_precision || ',' || numeric_scale"
        " FROM information_schema.columns WHERE (table_name, column_name) IN"
        " (('assets', 'purchase_cost'), ('contracts', 'annual_cost'), ('software_requests', 'cost'))")).all())
    assert rows == {"assets.purchase_cost": "numeric:14,2", "contracts.annual_cost": "numeric:14,2",
                    "software_requests.cost": "numeric:14,2"}


def test_asset_form_stores_exact_amounts_and_refuses_extra_places(admin_client, db):
    form = {"csrf_token": admin_client.csrf_token, "name": "Cheap thing", "category": "hardware",
            "lifecycle_stage": "in_use", "currency": "GBP", "purchase_cost": "0.10"}
    response = admin_client.post("/assets/new", data=form)
    assert response.status_code == 303
    asset_id = int(response.headers["location"].rsplit("/", 1)[1])
    from app.models import Asset
    asset = db.get(Asset, asset_id)
    assert asset.purchase_cost == Decimal("0.10")
    refused = admin_client.post("/assets/new", data={**form, "purchase_cost": "0.105"})
    assert refused.status_code == 200 and "Purchase cost can have at most 2 decimal places." in refused.text


def test_renewal_subtotals_add_exactly(admin_client, db):
    today = utcnow().date()
    for cost in ("0.10", "0.20"):
        db.add(Contract(name=f"C {cost}", kind="subscription", status="upcoming", currency="GBP",
                        annual_cost=Decimal(cost), end_date=today + timedelta(days=10)))
    db.commit()
    page = admin_client.get("/renewals").text
    assert "£0.30" in page and "0.30000000000000004" not in page


def test_contract_and_request_forms_refuse_extra_places(admin_client):
    page = admin_client.post("/contracts/new", data={"csrf_token": admin_client.csrf_token, "name": "X",
                                                     "kind": "subscription", "status": "upcoming",
                                                     "currency": "GBP", "annual_cost": "1.999"}).text
    assert "Annual cost can have at most 2 decimal places." in page


# ------------------------------------------------------------------ dead runs
def _lock(conn, run_id):
    conn.execute(text("SELECT pg_advisory_lock(:c, :o)"), {"c": RUN_LOCK_CLASS, "o": run_id})


def _running(db, kind="intune"):
    integration = Integration(kind=kind, enabled=True, settings={}, last_status="running")
    db.add(integration)
    db.flush()
    run = IntegrationRun(integration_id=integration.id, status="running")
    db.add(run)
    db.commit()
    return integration, run


def _becomes_false(check, seconds: float) -> bool:
    """Poll ``check`` until it answers False or ``seconds`` have passed; True when it turned False."""
    deadline = time.monotonic() + seconds
    while True:
        if not check():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def test_run_is_alive_only_while_a_connection_holds_the_lock(app, db):
    _integration, run = _running(db)
    assert not run_is_alive(db, run.id)
    holder = app.state.engine.connect()
    _lock(holder, run.id)
    assert run_is_alive(db, run.id) and not run_is_alive(db, run.id + 1)
    holder.close()
    # A pooled connection keeps a session-level lock after close(): why _release_run_lock unlocks first
    # and throws the connection away when that fails.
    assert run_is_alive(db, run.id)
    holder = app.state.engine.connect()
    holder.invalidate()  # the pooled connection holding it is dropped, as the server would on a crash
    holder.close()
    app.state.engine.dispose()
    # PostgreSQL lets a session lock go only when that connection's server process has ended, a moment
    # after the client closed the socket; on a busy machine an immediate check can come too soon (#236).
    assert _becomes_false(lambda: run_is_alive(db, run.id), seconds=2.0)


def test_abandon_dead_runs_leaves_live_ones(app, db):
    dead_integration, dead = _running(db, "intune")
    live_integration, live = _running(db, "defender")
    done = IntegrationRun(integration_id=live_integration.id, status="ok")
    db.add(done)
    db.commit()
    with app.state.engine.connect() as holder:
        _lock(holder, live.id)
        assert abandon_dead_runs(db) == 1
        db.commit()
    for row in (dead, live, done, dead_integration, live_integration):
        db.refresh(row)
    assert (dead.status, dead.error, dead_integration.last_status) == ("error", ABANDONED, "error")
    assert dead.finished_at is not None
    assert (live.status, live_integration.last_status, done.status) == ("running", "running", "ok")


def test_start_up_abandons_dead_runs_but_not_a_live_one(app, db, settings):
    _i1, dead = _running(db, "intune")
    _i2, live = _running(db, "defender")
    with app.state.engine.connect() as holder:
        _lock(holder, live.id)
        other = create_app(settings)  # what every cron run of app.cli does
        other.state.engine.dispose()
        db.refresh(dead)
        db.refresh(live)
        assert dead.status == "error" and live.status == "running"


class _Watching(FakeConnector):
    """Checks from another session that the sync's run lock is held while it fetches."""

    def __init__(self, factory, **kw):
        super().__init__([dev()], **kw)
        self.factory, self.seen = factory, []

    def fetch_devices(self):
        with self.factory() as other:
            run_id = other.query(IntegrationRun.id).filter(IntegrationRun.status == "running").scalar()
            self.seen.append(run_is_alive(other, run_id))
        if self.error:
            raise self.error
        yield from self.devices


def test_execute_sync_holds_the_lock_while_running_and_releases_it(app, db):
    integration = Integration(kind="intune", enabled=True, settings={})
    db.add(integration)
    db.commit()
    connector = _Watching(app.state.session_factory)
    run = execute_sync(db, integration, connector, "admin@example.test")
    assert connector.seen == [True] and run.status == "ok" and not run_is_alive(db, run.id)
    failing = _Watching(app.state.session_factory, error=ConnectorError("boom"))
    run = execute_sync(db, integration, failing, "admin@example.test")
    assert failing.seen == [True] and run.status == "error" and not run_is_alive(db, run.id)


def test_a_dead_run_no_longer_blocks_the_next_sync(db):
    integration, dead = _running(db)
    run = execute_sync(db, integration, FakeConnector([]), "admin@example.test")
    db.refresh(dead)
    assert run.status == "ok" and dead.error == ABANDONED


def test_a_long_live_sync_is_never_cut_off(app, db):
    """The old two-hour rule ended a sync that ran for three hours; a held lock now always wins."""
    integration, run = _running(db)
    run.started_at = utcnow() - timedelta(hours=3)
    db.commit()
    with app.state.engine.connect() as holder:
        _lock(holder, run.id)
        with pytest.raises(ValueError, match="already running"):
            execute_sync(db, integration, FakeConnector([]), "admin@example.test")
    db.refresh(run)
    assert run.status == "running"


# ------------------------------------------------------------------ connect-time address check
@pytest.mark.parametrize("address,bad", [("127.0.0.1", True), ("::1", True), ("169.254.169.254", True),
                                         ("::ffff:127.0.0.1", True), ("0.0.0.0", True), ("224.0.0.1", True),
                                         ("fe80::1", True), ("10.0.0.5", False), ("192.168.1.10", False),
                                         ("172.16.0.1", False), ("8.8.8.8", False)])
def test_address_problem(address, bad):
    import ipaddress
    assert address_problem(ipaddress.ip_address(address)) is bad


@pytest.fixture
def connects(monkeypatch):
    calls = []

    def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        calls.append(host)
        raise httpcore.ConnectError("refused in test")

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fake_connect)
    return calls


@pytest.mark.parametrize("answers", [["169.254.169.254"], ["127.0.0.1"], ["10.0.0.5", "127.0.0.1"], ["::1"]])
def test_guarded_backend_refuses_any_disallowed_answer(monkeypatch, connects, answers):
    monkeypatch.setattr(base, "_resolve", lambda host, port: answers)
    with pytest.raises(httpcore.ConnectError, match=base.DISALLOWED_MARK):
        GuardedBackend().connect_tcp("vcenter.example.test", 443)
    assert connects == []  # nothing was opened


def test_guarded_backend_connects_to_the_checked_address(monkeypatch, connects):
    """DNS rebinding: the connection goes to the address that was checked, not to a fresh lookup."""
    monkeypatch.setattr(base, "_resolve", lambda host, port: ["10.0.0.5", "10.0.0.6"])
    with pytest.raises(httpcore.ConnectError, match="refused in test"):
        GuardedBackend().connect_tcp("vcenter.example.test", 443)
    assert connects == ["10.0.0.5", "10.0.0.6"]  # each checked address tried in turn, never the name


def test_guarded_client_names_the_refusal_and_does_not_retry(monkeypatch, connects):
    resolved = []
    monkeypatch.setattr(base, "_resolve", lambda host, port: resolved.append(host) or ["169.254.169.254"])
    client = HttpClient(max_retries=3, max_sleep=0).guard_addresses()
    with pytest.raises(ConnectorError) as exc:
        client.get("https://metadata.example.test/latest")
    assert "metadata.example.test resolves to a disallowed address (169.254.169.254)" in str(exc.value)
    assert resolved == ["metadata.example.test"] and connects == []


def test_unguarded_client_is_unchanged(monkeypatch, connects):
    monkeypatch.setattr(base, "_resolve", lambda host, port: ["127.0.0.1"])
    with pytest.raises(ConnectorError):
        HttpClient(max_retries=0).get("https://127.0.0.1:1/")
    assert connects == ["127.0.0.1"]  # the fixed-host connectors never go through the guard


def test_with_verify_keeps_the_guard():
    guarded = HttpClient().guard_addresses().with_verify(ssl.create_default_context())
    assert guarded.guarded and isinstance(guarded._client._transport._pool._network_backend, GuardedBackend)
    assert guarded._client._transport._pool._network_backend.public_only is False
    public = HttpClient().guard_addresses(public_only=True).with_verify(ssl.create_default_context())
    assert public.guarded and public._public_only is True
    assert public._client._transport._pool._network_backend.public_only is True
    assert not HttpClient().with_verify(ssl.create_default_context()).guarded


# ------------------------------------------------------------------ unlock
def _locked(db):
    user = User(email="locked@example.test", display_name="Locked", role="viewer", is_active=True,
                failed_logins=5, locked_until=utcnow() + timedelta(minutes=10))
    db.add(user)
    db.commit()
    return user


def test_admin_unlocks_without_changing_the_password(admin_client, db):
    user = _locked(db)
    user.password_hash = "unchanged-hash"
    db.commit()
    assert "/admin/users/%d/unlock" % user.id in admin_client.get("/admin/users").text
    response = admin_client.post(f"/admin/users/{user.id}/unlock", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    db.refresh(user)
    assert (user.failed_logins, user.locked_until, user.password_hash) == (0, None, "unchanged-hash")
    event = db.query(AuditEvent).filter_by(action="unlock", entity_id=user.id).one()
    assert event.changes["failed_logins"] == [5, 0]
    assert "/admin/users/%d/unlock" % user.id not in admin_client.get("/admin/users").text


def test_unlock_when_not_locked_says_so(admin_client, db):
    user = User(email="free@example.test", display_name="Free", role="viewer", is_active=True)
    db.add(user)
    db.commit()
    admin_client.post(f"/admin/users/{user.id}/unlock", data={"csrf_token": admin_client.csrf_token})
    assert "free@example.test is not locked." in admin_client.get("/admin/users").text
    assert db.query(AuditEvent).filter_by(action="unlock").count() == 0


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_only_admins_unlock(client, db, role):
    user = _locked(db)
    actor = User(email=f"{role}@example.test", display_name=role, role=role, is_active=True)
    db.add(actor)
    db.commit()
    token = client.post(f"/test/sign-in/{actor.id}").json()["csrf"]
    assert client.post(f"/admin/users/{user.id}/unlock", data={"csrf_token": token}).status_code == 403
    db.refresh(user)
    assert user.locked_until is not None


# ------------------------------------------------------------------ next_asset_tag
def test_next_asset_tag_takes_the_highest_number_from_sql(db, make_asset):
    from app.models import Asset

    for tag in ("HW-000041", "HW-LAB-999", "HW-9", "HWX-000500", "HW-12a"):
        db.add(Asset(asset_tag=tag, name=tag, category="hardware"))
    db.commit()
    assert next_asset_tag(db, "hardware") == "HW-000042"
    # A hand tag with a huge number no longer takes over the sequence (it overflowed the counter
    # column, so every later hardware tag failed): only numbers of up to nine digits count.
    db.add(Asset(asset_tag="HW-99999999999", name="big", category="hardware"))
    db.commit()
    assert next_asset_tag(db, "hardware") == "HW-000043"
