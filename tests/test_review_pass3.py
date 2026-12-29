"""Regression tests for the findings of code review pass 3 (connectors, integrations UI, CSV import).

Core's tests. Those that need ee/ are in ee/tests/test_review_pass3.py.
"""

from __future__ import annotations

import io
import time
from datetime import datetime

import httpx
import pytest

from app.connectors import entra
from app.connectors.base import BearerHeaders, ConnectorError, HttpClient, check_base_url, parse_ts
from app.models import User
from tests.helpers_connectors_microsoft import TENANT, TOKEN_URL


# ------------------------------------------------ high: SSRF through numeric host forms
@pytest.mark.parametrize("url", [
    "https://2130706433", "https://0x7f.0.0.1", "https://127.1", "https://0",
    "https://2852039168",  # 169.254.169.254, cloud metadata
    "https://0251.0376.0251.0376",  # octal 169.254.169.254
])
def test_numeric_host_forms_of_loopback_and_link_local_are_refused(url):
    with pytest.raises(ConnectorError, match="disallowed address"):
        check_base_url(url)


@pytest.mark.parametrize("url", ["https://snow.example.local", "https://10.20.30.40", "https://slm01"])
def test_ordinary_internal_addresses_are_still_allowed(url):
    assert check_base_url(url) == url


# ------------------------------------------------ medium: token expiry during a long sync
def test_token_cache_refreshes_before_expiry(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(entra.time, "monotonic", lambda: now[0])
    issued = []
    cache = entra.TokenCache(lambda: (issued.append(1) or f"tok-{len(issued)}", 3600))
    assert cache() == "tok-1"
    now[0] += 3000          # 50 minutes: still inside the 55-minute window
    assert cache() == "tok-1"
    now[0] += 400           # past expiry minus five minutes
    assert cache() == "tok-2"


def test_bearer_headers_take_one_token_per_request():
    calls = iter(["a", "b"])
    headers = BearerHeaders(lambda: next(calls), {"Accept": "application/json"})
    assert dict(httpx.Headers(headers)) == {"accept": "application/json", "authorization": "Bearer a"}
    assert dict(httpx.Headers(headers))["authorization"] == "Bearer b"


def test_token_lifetime_is_read_from_the_response(httpx_mock):
    httpx_mock.add_response(method="POST", url=TOKEN_URL, json={"access_token": "t", "expires_in": "1799"})
    assert entra.get_token_info(HttpClient(max_retries=0), TENANT, "cid", "sec", "scope") == ("t", 1799)


# ------------------------------------------------ medium: POST is not retried on 5xx
def test_post_is_not_retried_after_a_server_error(httpx_mock):
    httpx_mock.add_response(method="POST", url="https://cloud.tenable.com/assets/v2/export", status_code=504)
    resp = HttpClient(max_retries=4, max_sleep=0).post("https://cloud.tenable.com/assets/v2/export", json={})
    assert resp.status_code == 504
    assert len(httpx_mock.get_requests()) == 1


def test_post_is_retried_after_429_and_get_after_5xx(httpx_mock):
    url = "https://example.test/x"
    httpx_mock.add_response(method="POST", url=url, status_code=429, headers={"Retry-After": "0"})
    httpx_mock.add_response(method="POST", url=url, status_code=200)
    httpx_mock.add_response(method="GET", url=url, status_code=503, headers={"Retry-After": "0"})
    httpx_mock.add_response(method="GET", url=url, status_code=200)
    client = HttpClient(max_retries=2, max_sleep=0)
    assert client.post(url).status_code == 200
    assert client.get(url).status_code == 200


# ------------------------------------------------ low: negative Retry-After
@pytest.mark.parametrize("value", ["-5", "nan"])
def test_odd_retry_after_values_do_not_crash(httpx_mock, value):
    url = "https://example.test/y"
    httpx_mock.add_response(method="GET", url=url, status_code=503, headers={"Retry-After": value})
    httpx_mock.add_response(method="GET", url=url, status_code=200)
    started = time.monotonic()
    assert HttpClient(max_retries=1, max_sleep=0.01).get(url).status_code == 200
    assert time.monotonic() - started < 5


# ------------------------------------------------ question: Tenable integer timestamps
def test_parse_ts_accepts_unix_seconds_and_milliseconds():
    assert parse_ts(1763600000) == datetime(2025, 11, 20, 0, 53, 20)
    assert parse_ts(1763600000000) == datetime(2025, 11, 20, 0, 53, 20)
    assert parse_ts("1763600000") == datetime(2025, 11, 20, 0, 53, 20)
    assert parse_ts("2026-11-19T08:00:00Z") == datetime(2026, 11, 19, 8, 0)
    assert parse_ts(True) is None and parse_ts("\u00b2") is None and parse_ts(10**30) is None


def test_parse_ts_rejects_pre_epoch_sentinels():
    """#536: Intune/.NET DateTime.MinValue (0001-01-01T00:00:00Z) and other pre-1970 sentinels become None."""
    for sentinel in ("0001-01-01T00:00:00Z", "0001-01-01T00:00:00+00:00", "1601-01-01T00:00:00Z", "1900-01-01T00:00:00Z", -86400):
        assert parse_ts(sentinel) is None
    assert parse_ts("1970-01-01T00:00:00Z") == datetime(1970, 1, 1, 0, 0)


# ------------------------------------------------ low: import and deactivated owners
def _import(client, csv_text: str):
    return client.post("/import/assets", data={"csrf_token": client.csrf_token},
                       files={"file": ("assets.csv", io.BytesIO(csv_text.encode()), "text/csv")})


def test_import_refuses_a_new_deactivated_owner_but_keeps_an_existing_one(admin_client, db, make_asset):
    leaver = User(email="leaver@example.test", display_name="Leaver", role="viewer", is_active=False)
    db.add(leaver)
    db.commit()
    kept = make_asset(name="Already owned", owner_id=leaver.id)
    other = make_asset(name="Unowned")
    header = "asset_tag,name,category,lifecycle_stage,owner_email\n"
    r = _import(admin_client, header + f"{other.asset_tag},Unowned,hardware,in_use,leaver@example.test\n")
    assert "belongs to a deactivated user" in r.text
    r = _import(admin_client, header + f"{kept.asset_tag},Already owned,hardware,in_use,leaver@example.test\n")
    assert "belongs to a deactivated user" not in r.text and r.status_code == 200
