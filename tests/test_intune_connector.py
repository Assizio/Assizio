"""The Microsoft Intune connector with mocked HTTP. The Defender tests are in ee/tests/test_connectors_microsoft.py."""
from __future__ import annotations

from datetime import datetime
from urllib import parse as urlparse

import pytest

from app.connectors import intune
from app.connectors.base import ConnectorError
from app.connectors.reconcile import execute_sync
from app.models import Asset, Integration
from tests.helpers_connectors_microsoft import CLIENT_ID, TENANT, add_token, intune_device, make_intune


def test_intune_token_scope_is_graph(httpx_mock):
    add_token(httpx_mock)
    httpx_mock.add_response(method="GET", url=intune.MANAGED_DEVICES_URL, match_params={"$top": "1"}, json={"value": []})
    assert make_intune().test() == "Connected: Microsoft Graph (Intune) reachable"
    (token_request,) = [r for r in httpx_mock.get_requests() if r.method == "POST"]
    form = dict(urlparse.parse_qsl(token_request.content.decode("utf-8")))
    assert form["grant_type"] == "client_credentials"
    assert form["scope"] == intune.TOKEN_SCOPE


def test_intune_follows_next_link(httpx_mock):
    add_token(httpx_mock)
    httpx_mock.add_response(
        method="GET",
        url=intune.MANAGED_DEVICES_URL,
        json={
            "value": [intune_device(id="md-1")],
            "@odata.nextLink": "https://graph.microsoft.com/v1.0/deviceManagement/managedDevices?$skiptoken=abc",
        },
    )
    httpx_mock.add_response(
        method="GET",
        url="https://graph.microsoft.com/v1.0/deviceManagement/managedDevices?$skiptoken=abc",
        json={"value": [intune_device(id="md-2")]},
    )
    ids = [d.external_id for d in make_intune().fetch_devices()]
    assert ids == ["md-1", "md-2"]


def test_intune_device_mapping(httpx_mock):
    add_token(httpx_mock)
    httpx_mock.add_response(
        method="GET",
        url=intune.MANAGED_DEVICES_URL,
        json={
            "value": [
                intune_device(
                    id="md-1",
                    serialNumber="To be filled by O.E.M.",
                    operatingSystem="iOS",
                    model="iPhone 15",
                    osVersion="18.2",
                ),
                intune_device(id="md-2", serialNumber="SN-99", model="Virtual Machine"),
            ]
        },
    )
    devices = {d.external_id: d for d in make_intune().fetch_devices()}
    d1 = devices["md-1"]
    assert d1.source == "intune"
    assert d1.serial_number is None  # placeholder serial
    assert d1.entra_device_id == "aaaa1111-bbbb-cccc-dddd-eeeeffff0000"
    assert d1.mac_addresses == ["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:22"]
    assert d1.os_name == "iOS" and d1.os_version == "18.2"
    assert d1.extra["form"] == "mobile"
    assert d1.is_virtual is False
    assert d1.assigned_user_email == "alice@example.test"
    assert d1.last_seen == datetime(2026, 11, 19, 8, 0)
    assert d1.extra["compliance_state"] == "Compliant"
    assert d1.extra["owner_type"] == "company"
    d2 = devices["md-2"]
    assert d2.is_virtual is True
    assert d2.extra.get("form") is None
    assert d2.serial_number == "SN-99"


def test_intune_pending_enrollment_sentinels_become_none(httpx_mock):
    """#536: Pending Windows Intune enrolments emit 0001-01-01, 0.0.0.0, all-zero GUID and empty strings."""
    add_token(httpx_mock)
    httpx_mock.add_response(
        method="GET",
        url=intune.MANAGED_DEVICES_URL,
        json={
            "value": [
                intune_device(
                    id="md-pending",
                    deviceName="ross_Windows_12/29/2026_10:37 AM",
                    serialNumber="",
                    azureADDeviceId="00000000-0000-0000-0000-000000000000",
                    operatingSystem="",
                    osVersion="0.0.0.0",
                    manufacturer="",
                    model="",
                    wiFiMacAddress="",
                    ethernetMacAddress=None,
                    lastSyncDateTime="0001-01-01T00:00:00Z",
                )
            ]
        },
    )
    (device,) = list(make_intune().fetch_devices())
    assert device.external_id == "md-pending"
    assert device.hostname == "ross_Windows_12/29/2026_10:37 AM"
    assert device.serial_number is None
    assert device.entra_device_id is None
    assert device.os_name is None
    assert device.os_version is None
    assert device.manufacturer is None
    assert device.model is None
    assert device.mac_addresses == []
    assert device.last_seen is None


def test_end_to_end_intune_sync_creates_asset(db, httpx_mock):
    row = Integration(kind="intune", enabled=True, settings={"tenant_id": TENANT, "client_id": CLIENT_ID})
    db.add(row)
    db.commit()
    add_token(httpx_mock)
    httpx_mock.add_response(
        method="GET",
        url=intune.MANAGED_DEVICES_URL,
        json={
            "value": [
                intune_device(
                    deviceName="LT-E2E.example.local",
                    serialNumber="SN-E2E",
                    userPrincipalName="admin@example.test",
                )
            ]
        },
    )
    run = execute_sync(db, row, make_intune(), "admin@example.test")
    assert run.status == "ok"
    assert (run.fetched, run.created) == (1, 1)
    asset = db.query(Asset).one()
    assert asset.source == "intune" and asset.discovered is True
    assert asset.serial_number == "SN-E2E"
    assert asset.assigned_user_id is not None
    assert row.last_status == "ok"


@pytest.mark.parametrize("payload", [[], "not-an-object", {"value": None}, {"value": {}}, {}])
def test_follow_next_links_raises_connector_error_when_value_is_not_a_list(httpx_mock, payload):
    """#471: non-dict bodies or non-list 'value' must raise ConnectorError instead of returning []."""
    add_token(httpx_mock)
    httpx_mock.add_response(method="GET", url=intune.MANAGED_DEVICES_URL, json=payload)
    with pytest.raises(ConnectorError, match="no list"):
        list(make_intune().fetch_devices())
