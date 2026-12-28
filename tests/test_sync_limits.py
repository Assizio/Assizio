"""Per-sync deadlines, response size caps, batched warranty commits and worker database timeouts (3.7.0, issue #491
"Add per-sync deadlines, response size caps, batched warranty commits, and worker DB timeouts"; review CONN-008 and
CORE-009; docs/CONNECTORS.md "Limits", docs/HOSTING-READINESS-SPEC.md).

Pins: the HTTP client stops a sync at its wall-clock deadline (before each call, each retry and between the pieces of one
answer) and refuses an answer over the size cap before anything parses it; both end the sync as a failed one with a plain
message and nothing written; the limits are settings; warranty lookups commit per batch and hold no transaction open
while the maker answers; the Microsoft 365 directory import reads every tenant first and applies each in a short
transaction; the worker's database sessions carry a lock timeout and an idle-in-transaction timeout and the web app's
do not, and a job those end fails with a readable reason and its ledger row.

Core's tests. Those that need ee/ are in ee/tests/test_sync_limits.py.
"""

from __future__ import annotations

import ssl
import threading
import time
from argparse import Namespace
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import create_engine, text

from app import cli, config, db as dbmod, worker
from app.connectors import base, entra
from app.connectors.base import Connector, ConnectorError, DiscoveredDevice, HttpClient, SyncLimitError
from app.connectors.reconcile import execute_sync
from app.main import create_app
from app.models import Asset, Integration, Job, JobRun, WarrantyLookup
from app.platform.services import job_handlers, job_runs, jobs
from app.register.services import warranty
from tests.test_warranty_foundation import ACTOR, NOW, _asset, _found, Lenovo, configured  # noqa: F401


MB = 1024 * 1024


class Clock:
    """A clock the test moves by hand; ``sleep`` moves it too, so no test sleeps."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(base, "_clock", fake)
    monkeypatch.setattr(base.time, "sleep", fake.sleep)
    return fake


def client(handler, **options) -> HttpClient:
    http = HttpClient(**{"max_retries": 4, "max_sleep": 60.0, **options})
    http._client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    return http


# ------------------------------------------------------------------ the deadline
def test_the_deadline_is_checked_before_each_retry(clock):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503)

    with client(handler, deadline_seconds=5) as http, pytest.raises(SyncLimitError) as caught:
        http.get("https://vendor.example.test/api/devices")
    # attempt 1 answers 503 and waits 2 s, attempt 2 answers 503 and waits only the 3 s left, the deadline then ends it
    assert len(calls) == 2
    assert "vendor.example.test" in str(caught.value) and "CONNECTOR_SYNC_DEADLINE_SECONDS" in str(caught.value)
    assert isinstance(caught.value, ConnectorError)


def test_a_retry_never_sleeps_past_the_deadline(clock):
    slept = []
    real = clock.sleep
    base.time.sleep = lambda seconds: (slept.append(seconds), real(seconds))  # monkeypatch restores base.time.sleep
    with client(lambda request: httpx.Response(503), deadline_seconds=3, max_sleep=60) as http, \
            pytest.raises(SyncLimitError):
        http.get("https://vendor.example.test/x")
    assert sum(slept) <= 3


def test_the_deadline_is_checked_before_the_next_page(clock):
    pages = []

    def handler(request):
        pages.append(str(request.url))
        clock.now += 4_000  # the first page took long
        return httpx.Response(200, json={"value": [{"id": 1}], "@odata.nextLink": "https://vendor.example.test/p2"})

    with client(handler, deadline_seconds=3_600) as http, pytest.raises(SyncLimitError):
        list(entra.follow_next_links(http, "https://vendor.example.test/p1", {}, "vendor.example.test"))
    assert pages == ["https://vendor.example.test/p1"]  # the second page was never asked for


def test_the_deadline_is_checked_between_the_pieces_of_one_answer(clock):
    class Dripping(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(100):
                clock.now += 60  # a hostile endpoint sending a byte a minute never trips a read timeout
                yield b"x"

    with client(lambda request: httpx.Response(200, stream=Dripping()), deadline_seconds=600) as http, \
            pytest.raises(SyncLimitError):
        http.get("https://vendor.example.test/slow")


def test_a_passed_limit_fails_every_later_call_of_the_sync_too(clock):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    with client(handler, deadline_seconds=10) as http:
        http.get("https://vendor.example.test/a")
        clock.now += 11
        with pytest.raises(SyncLimitError):
            http.get("https://vendor.example.test/b")
        clock.now = 1_000  # even a clock that went back cannot revive a sync that was stopped
        with pytest.raises(SyncLimitError):
            http.post("https://vendor.example.test/c", json={})
    assert len(seen) == 1


def test_a_sync_inside_its_deadline_is_untouched(clock):
    with client(lambda request: httpx.Response(200, json={"ok": [1, 2]}), deadline_seconds=100) as http:
        clock.now += 99
        resp = http.get("https://vendor.example.test/a")
    assert resp.json() == {"ok": [1, 2]} and resp.status_code == 200 and resp.text


# ------------------------------------------------------------------ the size cap
def test_an_answer_over_the_cap_is_refused_before_json_is_read(monkeypatch):
    parsed = []
    real_json = httpx.Response.json
    monkeypatch.setattr(httpx.Response, "json", lambda self, **kw: (parsed.append(1), real_json(self, **kw))[1])
    body = b'{"value": "' + b"x" * (2 * MB) + b'"}'
    with client(lambda request: httpx.Response(200, content=body), max_body_bytes=MB) as http, \
            pytest.raises(SyncLimitError) as caught:
        base.json_body(http.get("https://vendor.example.test/big"), "Device list")
    assert parsed == []
    assert "vendor.example.test" in str(caught.value) and "CONNECTOR_MAX_RESPONSE_MB" in str(caught.value)
    assert "1 MB" in str(caught.value)


def test_a_body_with_no_declared_length_is_cut_off_as_it_arrives():
    sent = []

    class Endless(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(10_000):
                sent.append(1)
                yield b"x" * 65_536

    with client(lambda request: httpx.Response(200, stream=Endless()), max_body_bytes=MB) as http, \
            pytest.raises(SyncLimitError):
        http.get("https://vendor.example.test/endless")
    assert len(sent) <= 20  # a 1 MB cap in 64 KB pieces: stopped after about sixteen, never read to the end


def test_an_answer_that_is_declared_too_large_is_refused_without_reading_it():
    sent = []

    class Declared(httpx.SyncByteStream):
        def __iter__(self):
            sent.append(1)
            yield b"x"

    with client(lambda request: httpx.Response(200, headers={"content-length": str(5 * MB)}, stream=Declared()),
                max_body_bytes=MB) as http, pytest.raises(SyncLimitError):
        http.get("https://vendor.example.test/declared")
    assert sent == []


def test_an_answer_just_inside_the_cap_is_returned_whole():
    body = b"y" * MB
    with client(lambda request: httpx.Response(200, content=body), max_body_bytes=MB) as http:
        assert http.get("https://vendor.example.test/exact").content == body


def test_the_limits_are_settings_with_safe_defaults(monkeypatch):
    for name in ("CONNECTOR_SYNC_DEADLINE_SECONDS", "CONNECTOR_MAX_RESPONSE_MB"):
        monkeypatch.delenv(name, raising=False)
    plain = HttpClient()
    assert plain.deadline_seconds == 10_800 and plain.max_body_bytes == 256 * MB
    monkeypatch.setenv("CONNECTOR_SYNC_DEADLINE_SECONDS", "7200")
    monkeypatch.setenv("CONNECTOR_MAX_RESPONSE_MB", "64")
    tuned = HttpClient()
    assert tuned.deadline_seconds == 7_200 and tuned.max_body_bytes == 64 * MB
    assert config.get_settings().connector_sync_deadline_seconds == 7_200
    monkeypatch.setenv("CONNECTOR_SYNC_DEADLINE_SECONDS", "soon")
    monkeypatch.setenv("CONNECTOR_MAX_RESPONSE_MB", "0")
    assert HttpClient().deadline_seconds == 10_800 and HttpClient().max_body_bytes == MB  # bad value, floor
    for item in (plain, tuned):
        item.close()


def test_a_client_with_its_own_trust_keeps_the_sync_clock(clock):
    with client(lambda request: httpx.Response(200, json={}), deadline_seconds=10, max_retries=0) as http:
        http.get("https://vendor.example.test/a")
        clock.now += 11
        replacement = http.with_verify(ssl.create_default_context())
    with replacement, pytest.raises(SyncLimitError):
        replacement.get("https://vendor.example.test/b")


# ------------------------------------------------------------------ a sync that passes a limit
class Paged(Connector):
    """A connector paging a listing through the shared client, as the real ones do."""

    kind = "intune"

    def __init__(self, http: HttpClient):
        super().__init__({}, {"client_secret": "s3cr3t-value"}, client=http)

    def test(self) -> str:
        return "ok"

    def fetch_devices(self):
        url = "https://vendor.example.test/devices?page=1"
        for page in range(1, 6):
            body = base.json_body(self.http.get(url), "Device list")
            for item in body["value"]:
                yield DiscoveredDevice(source="intune", external_id=item["id"], hostname=item["id"])
            url = f"https://vendor.example.test/devices?page={page + 1}"


@pytest.mark.parametrize("limit", ["deadline", "size"])
def test_a_sync_that_passes_a_limit_fails_with_a_plain_message_and_writes_nothing(db, clock, limit):
    integration = Integration(kind="intune", enabled=True, settings={})
    db.add(integration)
    db.commit()
    before = db.query(Asset).count()

    def handler(request):
        page = int(request.url.params["page"])
        if page == 3 and limit == "deadline":
            clock.now += 9_999_999
        if page == 3 and limit == "size":
            return httpx.Response(200, content=b"x" * (2 * MB))
        return httpx.Response(200, json={"value": [{"id": f"dev-{page}-{n}"} for n in range(3)]})

    http = client(handler, deadline_seconds=3_600, max_body_bytes=MB)
    with Paged(http) as connector:
        run = execute_sync(db, integration, connector, "admin@example.test")
    assert run.status == "error"
    assert "vendor.example.test" in run.error and ("CONNECTOR_SYNC_DEADLINE_SECONDS" in run.error if limit == "deadline"
                                                    else "CONNECTOR_MAX_RESPONSE_MB" in run.error)
    db.expire_all()
    assert db.query(Asset).count() == before  # the two pages read before the limit never reached the register


# ------------------------------------------------------------------ warranty: a commit per batch
def idle_in_transaction(app) -> int:
    """Sessions of this test's database that sit idle inside a transaction right now (asked on a connection of its own)."""
    with app.state.engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                 "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'")).scalar()


def test_warranty_commits_each_batch_and_holds_no_transaction_while_the_maker_answers(app, db, settings, configured):
    for i in range(45):
        _asset(db, f"PF{i:06d}")
    during, committed = [], []

    class Fails(Lenovo):
        def handler(self, request):
            during.append(idle_in_transaction(app))
            with app.state.session_factory() as other:  # what an outside reader sees at this moment
                committed.append(other.query(WarrantyLookup).filter_by(status="found").count())
            if len(self.requests) >= 1:  # the second batch's request is answered with an error
                self.requests.append(request)
                return httpx.Response(500, text="down")
            return super().handler(request)

    fake = Fails(known={f"PF{i:06d}": _found() for i in range(45)})
    result = warranty.run_lookups(db, settings.encryption_key, ACTOR, client_factory=fake.client, now=NOW)
    db.rollback()  # what the caller never committed is gone; only what run_lookups committed itself stays
    assert not result.ok and "Lookups already answered were kept" in result.message
    assert result.counts["sent"] == 20 and result.counts["found"] == 20
    assert during == [0, 0]  # nothing open while either batch was asked for
    assert committed == [0, 20]  # batch one was committed before batch two was asked for
    with app.state.session_factory() as other:
        assert other.query(WarrantyLookup).filter_by(status="found").count() == 20


def test_a_second_lookup_started_meanwhile_still_finds_the_run_lock_taken(app, db, settings, configured):
    _asset(db, "PF000001")
    outcomes = []

    class Probe(Lenovo):
        def handler(self, request):
            with app.state.session_factory() as other:
                outcomes.append(warranty.run_lookups(other, settings.encryption_key, ACTOR, now=NOW).message)
            return super().handler(request)

    result = warranty.run_lookups(db, settings.encryption_key, ACTOR,
                                  client_factory=Probe(known={"PF000001": _found()}).client, now=NOW)
    assert result.ok and outcomes == ["Another warranty lookup is running; nothing done."]


# ------------------------------------------------------------------ the worker's database timeouts
def show(app, name: str) -> str:
    with app.state.session_factory() as session:
        return session.execute(text(f"SHOW {name}")).scalar()


def worker_args() -> Namespace:
    return Namespace(once=True, concurrency=1, no_schedule=True)


def test_the_worker_sessions_carry_both_timeouts_and_the_web_sessions_do_not(app, settings):
    web = create_app(settings)
    try:
        assert (show(web, "lock_timeout"), show(web, "idle_in_transaction_session_timeout")) == ("0", "0")
        assert show(app, "lock_timeout") == "0"
        assert cli.run_worker(app, worker_args()) == 0  # what `python -m app.cli worker` does before it starts
        assert show(app, "lock_timeout") == "30min"
        assert show(app, "idle_in_transaction_session_timeout") == "4h"
        assert show(web, "lock_timeout") == "0"  # the web app's engine is a different one, and stays as it was
    finally:
        web.state.engine.dispose()


def test_the_idle_limit_is_never_below_the_connector_deadline_plus_a_margin(app, settings):
    long_sync = replace(settings, connector_sync_deadline_seconds=20_000)
    lock, idle = dbmod.worker_timeouts(long_sync)
    assert lock == 1_800 and idle == 20_000 + config.WORKER_IDLE_MARGIN_SECONDS
    assert dbmod.worker_timeouts(settings) == (1_800, 14_400)
    tight = replace(settings, worker_db_idle_in_transaction_timeout=60, connector_sync_deadline_seconds=60)
    assert dbmod.worker_timeouts(tight)[1] == 60 + config.WORKER_IDLE_MARGIN_SECONDS


def test_the_timeouts_are_settings(monkeypatch):
    for name in ("WORKER_DB_LOCK_TIMEOUT", "WORKER_DB_IDLE_IN_TRANSACTION_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    plain = config.Settings(database_url="x")
    assert (plain.worker_db_lock_timeout, plain.worker_db_idle_in_transaction_timeout) == (1_800, 14_400)
    monkeypatch.setenv("WORKER_DB_LOCK_TIMEOUT", "120")
    monkeypatch.setenv("WORKER_DB_IDLE_IN_TRANSACTION_TIMEOUT", "7200")
    tuned = config.Settings(database_url="x")
    assert (tuned.worker_db_lock_timeout, tuned.worker_db_idle_in_transaction_timeout) == (120, 7_200)


@pytest.fixture()
def short_timeouts(app, settings, monkeypatch):
    """The worker's engine with a one-second lock timeout and a one-second idle-in-transaction timeout."""
    monkeypatch.setattr(dbmod, "worker_timeouts", lambda _settings: (1, 1))
    cli.run_worker(app, worker_args())
    assert show(app, "lock_timeout") == "1s"
    return app


def run_queued(app, kind: str, handler=None) -> Job:
    if handler is not None:
        job_handlers.HANDLERS[kind] = job_handlers._plain_stops(handler)
    with app.state.session_factory() as session:
        job = jobs.enqueue(session, kind, {}, actor="admin@example.test")
        session.commit()
        job_id = job.id
    with app.state.session_factory() as session:
        jobs.claim(session, "test-worker")
    worker.process(app, job_id)
    with app.state.session_factory() as session:
        return session.get(Job, job_id)


def test_a_job_whose_transaction_sits_idle_too_long_fails_with_a_reason_and_still_writes_its_ledger_row(
        short_timeouts, monkeypatch):
    app = short_timeouts
    monkeypatch.setitem(job_handlers.HANDLERS, "test.idle", None)

    def sleepy(app_, job):
        def body() -> int:
            with app_.state.session_factory() as session:
                session.execute(text("SELECT 1"))  # a transaction is now open
                time.sleep(2.5)  # waiting on a vendor with it open, as the warranty lookup used to
                session.execute(text("SELECT 1"))  # the database ended this session; this raises
            return 0
        job_runs.run(app_.state.session_factory, "directory-import", body, app_.state.settings,
                     alert_clean_failure=False)
        return job_handlers.Outcome(False, job_runs.last_failure())

    job = run_queued(app, "test.idle", sleepy)
    assert job.state == "failed" and job.attempts == 1  # a clean failure: not queued again into the same wait
    assert "idle inside a transaction" in job.message
    with app.state.session_factory() as session:  # the ledger row is written on a fresh connection
        row = session.query(JobRun).filter_by(job="directory-import").one()
    assert not row.ok and "idle inside a transaction" in row.message


def test_a_handler_whose_session_the_database_ended_is_failed_with_the_reason_not_retried(short_timeouts, monkeypatch):
    app = short_timeouts
    monkeypatch.setitem(job_handlers.HANDLERS, "test.idle2", None)

    def sleepy(app_, job):
        session = app_.state.session_factory()
        try:
            session.execute(text("SELECT 1"))
            time.sleep(2.5)
            session.execute(text("SELECT 1"))
        finally:
            session.close()
        return job_handlers.Outcome(True, "unreachable")

    job = run_queued(app, "test.idle2", sleepy)
    assert job.state == "failed" and job.attempts == 1
    assert "idle inside a transaction" in job.message


def test_a_job_that_waits_too_long_for_a_lock_fails_with_the_reason(short_timeouts, monkeypatch):
    app = short_timeouts
    monkeypatch.setitem(job_handlers.HANDLERS, "test.lock", None)
    holder = app.state.engine.connect()
    holder.execute(text("SELECT pg_advisory_lock(424242)"))
    holder.commit()  # held at session level on an idle connection, so the idle timeout does not touch it

    def waits(app_, job):
        with app_.state.session_factory() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(424242)"))
        return job_handlers.Outcome(True, "unreachable")

    try:
        job = run_queued(app, "test.lock", waits)
    finally:
        holder.execute(text("SELECT pg_advisory_unlock(424242)"))
        holder.commit()
        holder.close()
    assert job.state == "failed" and "database lock that another job held" in job.message


def test_the_ledger_row_of_a_session_the_database_ended_names_the_reason(short_timeouts):
    app = short_timeouts

    def body() -> int:
        with app.state.session_factory() as session:
            session.execute(text("SELECT 1"))
            time.sleep(2.5)
            session.execute(text("SELECT 1"))
        return 0

    assert job_runs.run(app.state.session_factory, "sharepoint-import", body, app.state.settings) == 1
    with app.state.session_factory() as session:
        row = session.query(JobRun).filter_by(job="sharepoint-import").one()
    assert "idle inside a transaction" in row.message and "OperationalError" not in row.message
    assert job_runs.last_failure().startswith("The database ended this job's connection")


def test_timeout_reason_reads_both_sqlstates_and_ignores_other_errors():
    class Orig(Exception):
        def __init__(self, state, message):
            super().__init__(message)
            self.sqlstate = state

    class Wrapped(Exception):
        def __init__(self, orig):
            super().__init__(str(orig))
            self.orig = orig

    assert "idle inside a transaction" in dbmod.timeout_reason(Wrapped(Orig("25P03", "terminating connection")))
    assert "database lock" in dbmod.timeout_reason(Wrapped(Orig("55P03", "canceling statement")))
    assert dbmod.timeout_reason(Wrapped(Orig("23505", "duplicate key"))) is None
    assert dbmod.timeout_reason(ValueError("boom")) is None


def test_every_shipped_job_handler_turns_a_database_timeout_into_a_clean_failure():
    """Every handler in the table goes through the wrapper, so none can hand the queue a timeout to retry."""
    kinds = job_handlers.all_handler_kinds()
    assert kinds
    for kind in kinds:
        fn = job_handlers.get_handler(kind)
        assert fn is not None and getattr(fn, "__wrapped__", None) is not None, kind


def test_two_workers_can_still_take_turns_on_the_reconcile_lock_inside_the_limit(short_timeouts):
    """A sync waiting a moment for another connector's reconcile is not failed: lock_timeout counts the wait, and a
    wait shorter than the timeout succeeds."""
    app = short_timeouts
    got = []
    holder = app.state.session_factory()
    holder.execute(text("SELECT pg_advisory_xact_lock(31337)"))

    def second():
        with app.state.session_factory() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(31337)"))
            got.append(True)

    thread = threading.Thread(target=second)
    thread.start()
    time.sleep(0.3)
    holder.commit()  # the first lets go well inside the one-second limit
    thread.join(5)
    holder.close()
    assert got == [True]


def test_the_worker_does_not_touch_the_engine_for_a_plain_command(app, settings):
    """Only run_worker applies the timeouts; building the app and running other commands leaves the engine alone."""
    engine = create_engine(settings.database_url)
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SHOW idle_in_transaction_session_timeout")).scalar() == "0"
    finally:
        engine.dispose()


def test_a_scheduled_command_whose_session_the_database_ended_fails_with_the_reason(short_timeouts, monkeypatch):
    app = short_timeouts

    def sleepy(_app) -> int:
        with _app.state.session_factory() as session:
            session.execute(text("SELECT 1"))
            time.sleep(2.5)
            session.execute(text("SELECT 1"))
        return 0

    monkeypatch.setattr(cli, "run_telemetry_housekeeping", sleepy)
    with app.state.session_factory() as session:
        job = jobs.enqueue(session, "cli", {"argv": ["telemetry-housekeeping"]}, actor="admin@example.test")
        session.commit()
        job_id = job.id
        jobs.claim(session, "test-worker")
    worker.process(app, job_id)
    with app.state.session_factory() as session:
        job = session.get(Job, job_id)
    assert job.state == "failed" and "idle inside a transaction" in job.message and "exit code" not in job.message


def test_skipped_assets_are_kept_even_when_the_run_cannot_start(app, db, settings, configured):
    from cryptography.fernet import Fernet

    _asset(db, "bad serial!!")  # not a form Lenovo can look up: recorded as skipped
    result = warranty.run_lookups(db, Fernet.generate_key().decode(), ACTOR, client_factory=Lenovo().client, now=NOW)
    db.rollback()  # the caller commits nothing
    assert not result.ok
    with app.state.session_factory() as other:
        assert other.query(WarrantyLookup).filter_by(status="error").count() == 1


# ------------------------------------------------------------------ dropped connections (after 3.19.1)
DROPS = [httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError]


def _dropping(error, times, calls):
    def handler(request):
        calls.append(request.method)
        if len(calls) <= times:
            raise error("the connection dropped", request=request)
        return httpx.Response(200, json={})

    return handler


@pytest.mark.parametrize("error", DROPS)
def test_a_dropped_connection_is_retried_for_a_get(clock, error):
    calls = []
    with client(_dropping(error, 2, calls)) as http:
        assert http.get("https://vendor.example.test/x").status_code == 200
    assert len(calls) == 3


@pytest.mark.parametrize("error", DROPS)
def test_a_dropped_connection_is_never_retried_for_a_post(clock, error):
    calls = []
    with client(_dropping(error, 1, calls)) as http, pytest.raises(ConnectorError) as caught:
        http.post("https://vendor.example.test/x", json={})
    assert len(calls) == 1 and error.__name__ in str(caught.value)


def test_dropped_connections_stop_at_the_retry_cap(clock):
    calls = []
    with client(_dropping(httpx.ReadError, 99, calls), max_retries=2) as http, pytest.raises(ConnectorError):
        http.get("https://vendor.example.test/x")
    assert len(calls) == 3


def test_our_own_protocol_error_is_not_retried(clock):
    calls = []
    with client(_dropping(httpx.LocalProtocolError, 99, calls)) as http, pytest.raises(ConnectorError):
        http.get("https://vendor.example.test/x")
    assert len(calls) == 1
