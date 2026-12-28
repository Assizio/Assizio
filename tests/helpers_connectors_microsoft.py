"""Core helpers for tests, shared with ee/tests/test_connectors_microsoft.py."""

from __future__ import annotations

from app.connectors.base import HttpClient
from app.connectors.intune import IntuneConnector


TENANT = "11111111-2222-3333-4444-555555555555"


CLIENT_ID = "app-client-id"


SECRET = "fake-secret-value"


TOKEN_URL = f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"


def make_intune(settings=None, secrets=None) -> IntuneConnector:
    return IntuneConnector(
        settings if settings is not None else {"tenant_id": TENANT, "client_id": CLIENT_ID},
        secrets if secrets is not None else {"client_secret": SECRET},
        client=HttpClient(max_retries=0),
    )


def add_token(httpx_mock, token: str = "tok-abc") -> None:
    httpx_mock.add_response(method="POST", url=TOKEN_URL, json={"access_token": token, "expires_in": 3600})


def intune_device(**over) -> dict:
    row = {
        "id": "md-1",
        "deviceName": "LT-01.example.local",
        "serialNumber": "SN-001",
        "azureADDeviceId": "AAAA1111-BBBB-CCCC-DDDD-EEEEFFFF0000",
        "wiFiMacAddress": "AA:BB:CC:DD:EE:11",
        "ethernetMacAddress": "aa-bb-cc-dd-ee-22",
        "operatingSystem": "Windows",
        "osVersion": "11",
        "lastSyncDateTime": "2026-11-19T08:00:00Z",
        "userPrincipalName": "alice@example.test",
        "model": "ThinkPad X1",
        "manufacturer": "Lenovo",
        "complianceState": "Compliant",
        "isEncrypted": True,
        "managementAgent": "MDM",
        "managedDeviceOwnerType": "company",
        "enrolledDateTime": "2026-01-01T00:00:00Z",
    }
    row.update(over)
    return row
