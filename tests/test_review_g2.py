"""Regression tests for review G2 (reconciliation and connectors), items 1-17.

Every test here pins behaviour that was wrong before the G2 fixes; the docstring of
each names the old behaviour it fails against. HTTP is mocked with pytest-httpx;
nothing in this module touches the network, and databases are per-test.

Core's tests. Those that need ee/ are in ee/tests/test_review_g2.py.
"""

from __future__ import annotations

import inspect
import itertools
import re

import httpx
import pytest
from sqlalchemy import event

from app.connectors import entra, reconcile
from app.connectors.base import Connector, ConnectorError, DiscoveredSoftware, HttpClient, check_base_url, json_body
from app.connectors.reconcile import aggregate_software, execute_sync, run_sync
from app.models import Asset, AuditEvent, Integration, IntegrationRun
from tests.helpers_connectors_microsoft import TENANT  # noqa: F401
from tests.test_reconcile import FakeConnector, dev, sync  # noqa: F401


# ------------------------------------------------- item 2: software vendor
@pytest.fixture()
def integration(db):
    def _make(kind: str = "intune") -> Integration:
        row = Integration(kind=kind, enabled=True, settings={})
        db.add(row)
        db.commit()
        return row
    return _make


def test_software_vendor_normalisation_merges_titles(db, integration) -> None:
    """Old code keyed software titles on the raw vendor string, so " Microsoft " and
    "Microsoft" made two assets and a blank vendor was stored as-is."""
    row = integration("vcenter")
    sync(db, row, software=[DiscoveredSoftware("vcenter", " Microsoft ", "Teams", "6.0", "d1")])
    sync(db, row, software=[DiscoveredSoftware("vcenter", "Microsoft", "Teams", "6.1", "d2")])
    software_assets = db.query(Asset).filter_by(category="software").all()
    assert [a.name for a in software_assets] == ["Teams"]
    assert software_assets[0].manufacturer == "Microsoft"
    sync(db, row, software=[DiscoveredSoftware("vcenter", "  ", "Odd App", "1.0", "d3")])
    odd = db.query(Asset).filter_by(category="software", name="Odd App").one()
    assert odd.manufacturer is None


# --------------------------------------------- item 3: no N+1 software query
class _StubIndex:
    def __init__(self, db, company_id=None):  # 2.47.0: the index takes the connection's company
        pass

    def __getattr__(self, name):
        raise AssertionError("no device matching should happen in this test")


class _StubTags:
    _n = itertools.count(1)

    def __init__(self, db):
        pass

    def allocate(self, category: str) -> str:
        return f"SW-T{next(self._n)}"


def test_software_sync_loads_existing_titles_with_one_query(db, integration, monkeypatch) -> None:
    """Old code ran one SELECT per software title (N+1); the new code loads every
    existing software asset once into a dict."""
    monkeypatch.setattr(reconcile, "_Index", _StubIndex)
    monkeypatch.setattr(reconcile, "_TagAllocator", _StubTags)
    row = integration("vcenter")
    titles = [DiscoveredSoftware("vcenter", "Vendor", f"App {i}", "1.0", f"d{i}") for i in range(3)]
    sync(db, row, software=titles)

    statements: list[str] = []

    def _record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", _record)
    try:
        sync(db, row, software=titles)  # second pass: all three titles already exist
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    # vCenter also reads asset_links when reconciling hosts. Count reads of the assets table.
    asset_reads = [s for s in statements if s.strip().upper().startswith("SELECT") and re.search(r"\bassets\b", s, re.I)]
    assert len(asset_reads) == 1, f"expected one bulk asset SELECT, got {len(asset_reads)}: {asset_reads}"


# ----------------------------------------- item 4: aggregate_software split
def test_aggregate_software_is_a_public_streaming_step() -> None:
    """Old reconcile had no aggregate_software step (aggregation lived inside the DB
    write loop over a materialised list)."""
    seen = []

    def items():
        for i in range(4):
            seen.append(i)
            yield DiscoveredSoftware("vcenter", "Adobe", "Reader", "24.1", f"d{i}")

    titles = aggregate_software(items())          # must accept an iterator, not a list
    assert list(titles) == [("adobe", "reader")]
    entry = titles[("adobe", "reader")]
    assert entry["devices"] == {"d0", "d1", "d2", "d3"}
    assert entry["versions"] == {"24.1": {"d0", "d1", "d2", "d3"}}
    assert entry["vendor"] == "Adobe" and entry["name"] == "Reader"


def test_software_truncation_note_survives_the_split(db, integration, monkeypatch) -> None:
    """MAX_SOFTWARE_TITLES ranking kept its truncation note after the split."""
    monkeypatch.setattr(reconcile, "MAX_SOFTWARE_TITLES", 2)
    row = integration("vcenter")
    titles = [DiscoveredSoftware("vcenter", "V", f"App {i}", "1.0", f"d{i}") for i in range(3)]
    result = sync(db, row, software=titles)
    assert any("truncated" in n for n in result.notes)
    assert db.query(Asset).filter_by(category="software").count() == 2


# ------------------------------------------- item 5: lookups built after fetch
class LateAssetConnector(FakeConnector):
    """Creates one manual asset after the first device is paged, as a human clicking
    "Add asset" during a slow sync would."""

    def __init__(self, db, devices, late_hostname: str):
        super().__init__(devices=devices)
        self._db, self._late, self._made = db, late_hostname, False

    def fetch_devices(self):
        for device in self.devices:
            yield device
            if not self._made:
                self._made = True
                self._db.add(Asset(asset_tag="HW-999999", name="Late manual entry",
                                   category="hardware", classification="Internal",
                                   hostname=self._late))
                self._db.commit()


def test_assets_created_during_the_fetch_are_matched_not_duplicated(db, integration) -> None:
    """Old code built the match index before fetching, so an asset added while the
    connector was paging was missed and the sync created a duplicate."""
    row = integration("intune")
    connector = LateAssetConnector(db, [dev(ext="late1", hostname="ws-late.example.local",
                                            serial_number="SN-LATE")], "ws-late")
    result = run_sync(db, row, connector, "connector:intune")
    db.commit()
    assert result.created == 0
    assert result.updated + result.unchanged == 1
    assert db.query(Asset).filter_by(hostname="ws-late").count() == 1
    assert db.query(Asset).filter_by(hostname="ws-late").one().name == "Late manual entry"


# ------------------------------------------ item 6: deleted run / audit slice
class BoomConnector(FakeConnector):
    def __init__(self, error: Exception):
        super().__init__(devices=[])
        self._error = error

    def fetch_devices(self):
        raise self._error


def test_execute_sync_after_run_row_deleted_returns_none(db, integration) -> None:
    """Old code carried on and hit AttributeError (run.status = ...) when the run or
    the integration row was deleted while the sync was running."""
    row = integration("snow")

    class DeletesMidSync(Connector):
        kind = "snow"

        def __init__(self, dbsession):
            super().__init__({}, {}, client=object())
            self._db = dbsession

        def test(self) -> str:
            return "ok"

        def fetch_devices(self):
            self._db.query(IntegrationRun).delete()
            self._db.query(Integration).delete()
            self._db.commit()
            raise ConnectorError("upstream died")

    assert execute_sync(db, row, DeletesMidSync(db), "connector:snow") is None
    assert db.query(IntegrationRun).count() == 0
    assert db.query(Integration).count() == 0


def test_failed_sync_audit_summary_is_capped(db, integration) -> None:
    """Old failure audit wrote the whole error into the summary; the success branch
    already sliced to 500 and the failure branch did not."""
    row = integration("snow")
    run = execute_sync(db, row, BoomConnector(ConnectorError("x" * 900)), "connector:snow")
    assert run is not None and run.status == "error"
    summary = db.query(AuditEvent).filter_by(action="sync", entity_type="integration").one().summary
    assert len(summary) <= 500
    assert len(run.error) > 500  # the run itself keeps the long message


# ------------------------------------------------------------- item 7: WAL
# The SQLite WAL tests were removed in 2.0.0 with SQLite itself.


# -------------------------------------------------------- item 8: json_body
def test_json_body_names_the_call() -> None:
    """Old code raised a bare ValueError (or silently treated the page as empty) when
    an appliance answered 200 with HTML."""
    resp = httpx.Response(200, text="<html>login</html>", request=httpx.Request("GET", "https://x.test"))
    with pytest.raises(ConnectorError, match="Computer list returned a response that is not JSON"):
        json_body(resp, "Computer list")
    ok = httpx.Response(200, json={"a": 1}, request=httpx.Request("GET", "https://x.test"))
    assert json_body(ok, "Computer list") == {"a": 1}


# -------------------------------------------------- item 9: nextLink guards
PAGE = {"value": [{"softwareName": "X", "deviceId": "d1"}]}


def _follow(client, monkeypatch, first_page: dict, max_pages: int | None = 50):
    if max_pages is not None:
        monkeypatch.setattr(entra, "MAX_PAGES", max_pages)
    http = HttpClient(max_retries=0)

    def _run():
        return list(entra.follow_next_links(http, "https://api.example.com/v1/x", {}, "api.example.com"))

    return http, _run


def test_nextlink_same_page_forever_hits_the_page_cap(httpx_mock, monkeypatch) -> None:
    """Old follow_next_links looped until the mock ran dry instead of stopping with a clear message.

    From 2.12.0 a next link pointing back at a page already read stops at once, before the cap."""
    httpx_mock.add_response(method="GET", url="https://api.example.com/v1/x",
                            json={**PAGE, "@odata.nextLink": "https://api.example.com/v1/x"})
    _, run = _follow(None, monkeypatch, PAGE, max_pages=3)
    with pytest.raises(ConnectorError, match="already sent"):
        run()
    assert len(httpx_mock.get_requests()) == 1


def test_nextlink_new_pages_forever_hit_the_page_cap(httpx_mock, monkeypatch) -> None:
    """Every page names a new next page: the cap still stops it with a clear message."""
    for n in range(3):
        url = "https://api.example.com/v1/x" + (f"?page={n}" if n else "")
        httpx_mock.add_response(method="GET", url=url,
                                json={**PAGE, "@odata.nextLink": f"https://api.example.com/v1/x?page={n + 1}"})
    _, run = _follow(None, monkeypatch, PAGE, max_pages=3)
    with pytest.raises(ConnectorError, match="Too many pages"):
        run()


def test_nextlink_with_a_port_is_refused(httpx_mock, monkeypatch) -> None:
    """Old code followed any nextLink the host sent, including one to another port."""
    httpx_mock.add_response(method="GET", url="https://api.example.com/v1/x",
                            json={**PAGE, "@odata.nextLink": "https://api.example.com:8443/v1/x"})
    _, run = _follow(None, monkeypatch, PAGE)
    with pytest.raises(ConnectorError, match="unexpected port"):
        run()
    assert len(httpx_mock.get_requests()) == 1


def test_nextlink_with_embedded_credentials_is_refused(httpx_mock, monkeypatch) -> None:
    httpx_mock.add_response(method="GET", url="https://api.example.com/v1/x",
                            json={**PAGE, "@odata.nextLink": "https://user:pw@api.example.com/v1/x"})
    _, run = _follow(None, monkeypatch, PAGE)
    with pytest.raises(ConnectorError, match="embedded credentials"):
        run()
    assert len(httpx_mock.get_requests()) == 1


# ---------------------------------------------------------- item 10: TENANT_RE
@pytest.mark.parametrize("bad", ["", ".", "..", ".contoso.com", "contoso.com.", "a..b", "evil.com/x"])
def test_tenant_rejects_degenerate_host_names(bad: str) -> None:
    """Old pattern was ^(GUID|[A-Za-z0-9.-]+)$: it accepted ".", ".." and dotted
    edges, which then went into the token URL."""
    assert entra.TENANT_RE.match(bad) is None


@pytest.mark.parametrize("good", [TENANT, "contoso.onmicrosoft.com", "sub.domain.co"])
def test_tenant_accepts_guids_and_domains(good: str) -> None:
    assert entra.TENANT_RE.match(good) is not None


# ------------------------------------------------- item 11: token lifetime
def test_short_lived_token_is_refreshed_midway(monkeypatch) -> None:
    """Old cache stored max(60, expires_in - 300): a 200-second token (lifetime under
    the margin) was cached for 60 s past half its life and could serve an expired one."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(entra.time, "monotonic", lambda: clock["t"])
    calls: list[int] = []

    def fetch():
        calls.append(len(calls))
        return ("tok", 200)

    cache = entra.TokenCache(fetch)
    assert cache() == "tok"
    clock["t"] += 95
    assert cache() == "tok"
    assert len(calls) == 1          # old: refreshed already (lifetime 60)
    clock["t"] += 10
    assert cache() == "tok"
    assert len(calls) == 2


def test_long_lived_token_keeps_the_margin_rule(monkeypatch) -> None:
    clock = {"t": 0.0}
    monkeypatch.setattr(entra.time, "monotonic", lambda: clock["t"])
    calls: list[int] = []
    cache = entra.TokenCache(lambda: (calls.append(len(calls)) or ("tok", 3600)))
    cache()
    clock["t"] += 3290
    cache()
    assert len(calls) == 1
    clock["t"] += 20
    cache()
    assert len(calls) == 2


def test_test_integration_route_is_not_a_coroutine() -> None:
    """Old test_integration was `async def`: the blocking vendor call froze the whole
    event loop for the app's duration."""
    from app.connectors.routes import integrations as integrations_routes
    fn = integrations_routes.test_integration
    assert not inspect.iscoroutinefunction(fn)
    # 2.47.0: the per-kind and per-connection test routes share _test, which makes the call.
    assert not inspect.iscoroutinefunction(integrations_routes._test)
    source = inspect.getsource(fn) + inspect.getsource(integrations_routes._test)
    assert "build_connector" in source and "client=HttpClient(timeout=20" in source


# ---------------------------------------------------- item 14: base URL SSRF
@pytest.mark.parametrize("url", [
    "https://slm.test/?redirect=evil",       # query string
    "https://slm.test#frag",                 # fragment
    "https://localhost/slm",                 # loopback by name
    "https://api.localhost./",               # *.localhost hiding a trailing dot
    "https://api.localhost/",                # *.localhost
    "http://localhost:8080/",                # loopback even with allow_http
    "https://169.254.169.254/",              # link-local metadata IP
    "https://0/",                            # "this host"
    "https://[::ffff:127.0.0.1]/",           # IPv4-mapped loopback
])
def test_check_base_url_refuses_ssrf_targets(url: str) -> None:
    """Old check_base_url checked scheme/host/credentials only."""
    with pytest.raises(ConnectorError):
        check_base_url(url, allow_http=True)


def test_check_base_url_still_allows_the_on_prem_server() -> None:
    assert check_base_url("https://10.0.0.5") == "https://10.0.0.5"
    assert check_base_url("https://slm.example.local/") == "https://slm.example.local"


# ------------------------------------------ item 16: network retry policy
def test_get_retries_and_post_does_not(httpx_mock) -> None:
    """Old code retried nothing on transport errors; POST must still never retry."""
    url = "https://api.test/x"
    http = HttpClient(max_retries=2, max_sleep=0.0)
    for _ in range(3):
        httpx_mock.add_exception(httpx.ConnectError("refused"), method="GET", url=url)
    with pytest.raises(ConnectorError, match="ConnectError calling api.test"):
        http.get(url)
    assert len(httpx_mock.get_requests()) == 3

    httpx_mock.add_exception(httpx.ConnectError("refused"), method="POST", url=url)
    with pytest.raises(ConnectorError, match="ConnectError calling api.test"):
        http.post(url, secrets_to_scrub=("s3cr3t",))
    assert len(httpx_mock.get_requests()) == 4  # exactly one POST attempt


def test_scrubbing_covers_network_errors(httpx_mock) -> None:
    """Old scrubbing applied to HTTP status errors only; the message of a transport
    error could leak whatever a proxy echoed back of the Basic-auth URL."""
    http = HttpClient(max_retries=0, max_sleep=0.0)
    httpx_mock.add_exception(httpx.ConnectError("connection refused"), method="GET", url="https://api.test/x")
    with pytest.raises(ConnectorError) as exc_info:
        http.get("https://api.test/x", secrets_to_scrub=("api",))
    assert "api" not in str(exc_info.value)


def test_reconcile_caps_and_dedupes_connector_ips_like_manual_entries(db, integration, make_asset) -> None:
    """Old _apply_device wrote the connector's ip_addresses list verbatim: no
    de-duplication and none of the 64-entry cap manual entries get."""
    make_asset(name="Matched", serial_number="SN-CAP")
    row = integration("intune")
    ips = [f"10.9.{i % 251}.{i // 251}" for i in range(200)] + ["10.9.0.0"]
    sync(db, row, dev(ext="cap1", serial_number="sn-cap", ip_addresses=ips))
    stored = db.query(Asset).filter_by(serial_number="SN-CAP").one().ip_addresses
    assert len(stored) == 64
    assert len(set(stored)) == 64
    assert stored == list(dict.fromkeys(ips))[:64]


def test_software_sync_updates_the_oldest_of_existing_duplicates(db):
    """Review fix: duplicates left by the old whitespace bug; the sync must keep updating the first row."""
    from app.connectors.base import DiscoveredSoftware
    from app.models import Asset
    from app.connectors.reconcile import SyncResult, _sync_software, _TagAllocator, aggregate_software

    first = Asset(asset_tag="SW-000901", name="Edge", category="software", manufacturer=" Microsoft ",
                  classification="Internal")
    db.add(first)
    db.flush()
    second = Asset(asset_tag="SW-000902", name="Edge", category="software", manufacturer="Microsoft",
                   classification="Internal")
    db.add(second)
    db.commit()
    titles = aggregate_software([DiscoveredSoftware(source="defender", vendor="Microsoft", name="Edge",
                                                    version="1", device_external_id="d1", last_seen=None)])
    _sync_software(db, "defender", titles, _TagAllocator(db), "t", SyncResult())
    db.commit()
    assert db.query(Asset).filter(Asset.name == "Edge").count() == 2
    assert "defender" in (db.get(Asset, first.id).attributes or {}).get("discovery", {})
    assert "defender" not in ((db.get(Asset, second.id).attributes or {}).get("discovery") or {})
