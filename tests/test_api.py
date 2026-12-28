"""Tests for the read-only /api/v1 JSON endpoints."""
from __future__ import annotations

import json
from datetime import date

from fastapi.testclient import TestClient

from app.models import User
from app.models import issue_token

FORBIDDEN_KEYS = {"notes", "payload", "password_hash", "token_sha256"}


def forbidden_keys_found(value, found: set) -> None:
    """Recursively collect any forbidden key names from a JSON tree."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_KEYS:
                found.add(key)
            forbidden_keys_found(item, found)
    elif isinstance(value, list):
        for item in value:
            forbidden_keys_found(item, found)


def test_anonymous_request_401_json(client, make_asset):
    make_asset()
    response = client.get("/api/v1/assets")
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")


def test_session_request_200_with_envelope(admin_client, make_asset):
    asset = make_asset(name="Laptop One")
    response = admin_client.get("/api/v1/assets")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"items", "page", "limit", "total"}
    assert body["total"] == 1
    assert body["page"] == 1
    assert body["limit"] == 100
    assert body["items"][0]["asset_tag"] == asset.asset_tag
    assert body["items"][0]["name"] == "Laptop One"
    found = set()
    forbidden_keys_found(body, found)
    assert found == set()


def test_bearer_token_200(app, db, make_asset):
    make_asset()
    admin = db.query(User).filter_by(email="admin@example.test").one()
    _, plaintext = issue_token(db, "Reporting", admin)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    response = client.get(
        "/api/v1/assets", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert response.status_code == 200
    assert response.json()["total"] == 1


def test_bearer_token_401_after_revoke(app, db, make_asset):
    make_asset()
    admin = db.query(User).filter_by(email="admin@example.test").one()
    row, plaintext = issue_token(db, "Short lived", admin)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    ok = client.get(
        "/api/v1/assets", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert ok.status_code == 200
    row.is_active = False
    db.commit()
    denied = client.get(
        "/api/v1/assets", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert denied.status_code == 401


def test_filters_and_paging(admin_client, db, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    make_asset(name="Owned box", owner_id=admin.id)
    make_asset(name="Unowned box")
    make_asset(name="Cloud thing", category="cloud_service")
    body = admin_client.get("/api/v1/assets").json()
    assert body["total"] == 3
    body = admin_client.get("/api/v1/assets", params={"q": "cloud"}).json()
    assert body["total"] == 1
    assert body["items"][0]["name"] == "Cloud thing"
    body = admin_client.get(
        "/api/v1/assets", params={"category": "cloud_service"}
    ).json()
    assert body["total"] == 1
    body = admin_client.get(
        "/api/v1/assets", params={"owner": str(admin.id)}
    ).json()
    assert body["total"] == 1
    body = admin_client.get("/api/v1/assets", params={"owner": "none"}).json()
    assert body["total"] == 2
    body = admin_client.get("/api/v1/assets", params={"filter": "no_owner"}).json()
    assert body["total"] == 2
    body = admin_client.get(
        "/api/v1/assets", params={"classification": "Internal"}
    ).json()
    assert body["total"] == 3
    # Paging envelope.
    for index in range(5):
        make_asset(name=f"Page fill {index}")
    body = admin_client.get(
        "/api/v1/assets", params={"page": 2, "limit": 3}
    ).json()
    assert body["page"] == 2
    assert body["limit"] == 3
    assert len(body["items"]) == 3
    assert body["total"] == 8


def test_limit_clamped_to_500(admin_client, make_asset):
    make_asset()
    body = admin_client.get("/api/v1/assets", params={"limit": 10000}).json()
    assert body["limit"] == 500


def test_unknown_filter_400_json(admin_client):
    response = admin_client.get("/api/v1/assets", params={"filter": "bogus"})
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")


def test_asset_detail_404_json(admin_client):
    response = admin_client.get("/api/v1/assets/9999")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert "Asset not found" in response.json()["detail"]


def test_asset_detail_fields(admin_client, db, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    asset = make_asset(
        name="Full asset",
        owner_id=admin.id,
        serial_number="SN-123",
        hostname="workstation01",
        manufacturer="Dell",
        model="XPS 13",
        os_name="Windows",
        os_version="11",
    )
    body = admin_client.get(f"/api/v1/assets/{asset.id}").json()
    assert body["owner"] == {
        "id": admin.id,
        "display_name": admin.display_name,
        "email": admin.email,
    }
    assert body["serial_number"] == "SN-123"
    assert body["hostname"] == "workstation01"
    assert body["manufacturer"] == "Dell"
    assert body["model"] == "XPS 13"
    assert body["os_name"] == "Windows"
    assert body["os_version"] == "11"
    assert body["tags"] == []
    assert body["owner_group"] is None
    found = set()
    forbidden_keys_found(body, found)
    assert found == set()
    # Dates are ISO strings, not datetime objects.
    raw = json.dumps(body)
    json.loads(raw)


def test_contracts_envelope(admin_client, db, make_contract, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    contract = make_contract(
        name="Office lease",
        kind="lease",
        start_date=date(2024, 1, 1),
        end_date=date(2026, 12, 1),
        notice_days=60,
        owner_id=admin.id,
        status="upcoming",
    )
    asset = make_asset(name="Leased desk")
    from app.models import ContractAsset

    db.add(ContractAsset(contract_id=contract.id, asset_id=asset.id))
    db.commit()
    body = admin_client.get("/api/v1/contracts").json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["name"] == "Office lease"
    assert item["kind"] == "lease"
    assert item["end_date"] == "2026-12-01"
    assert item["notice_by"] == "2026-10-02"
    assert item["owner"]["email"] == admin.email
    assert item["asset_ids"] == [asset.id]
    body = admin_client.get(
        "/api/v1/contracts", params={"kind": "lease", "status": "upcoming"}
    ).json()
    assert body["total"] == 1
    body = admin_client.get(
        "/api/v1/contracts", params={"kind": "lease", "page": 1, "limit": 1}
    ).json()
    assert body["page"] == 1
    assert body["limit"] == 1
    found = set()
    forbidden_keys_found(body, found)
    assert found == set()


def test_summary_has_total_and_json_safe_shapes(admin_client, make_asset, make_contract):
    make_asset(name="Summary asset")
    make_contract(name="Summary contract", end_date=date(2026, 12, 1))
    body = admin_client.get("/api/v1/summary").json()
    assert "total" in body
    assert body["total"] == 1
    assert isinstance(body["by_category"], list)
    assert isinstance(body["by_stage"], list)
    assert isinstance(body["by_classification"], list)
    assert isinstance(body["renewals_due"], int)
    # Tuples must have become lists (no tuples survive JSON encoding).
    json.dumps(body)


def test_full_response_never_leaks_forbidden_keys(admin_client, db, make_asset, make_contract):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    asset = make_asset(name="Leaky asset", owner_id=admin.id)
    make_contract(name="Leaky contract", end_date=date(2026, 12, 1))
    found = set()
    for url in (
        "/api/v1/assets",
        f"/api/v1/assets/{asset.id}",
        "/api/v1/contracts",
        "/api/v1/summary",
    ):
        body = admin_client.get(url).json()
        forbidden_keys_found(body, found)
    assert found == set()


def test_contracts_due_filter_matches_html_semantics(admin_client, make_contract):
    from datetime import date, timedelta

    today = date.today()
    make_contract(name="Open soon", status="upcoming", end_date=today + timedelta(days=10))
    make_contract(name="In review soon", status="in_review", end_date=today + timedelta(days=20))
    make_contract(name="Renewed soon", status="renewed", end_date=today + timedelta(days=5))
    make_contract(name="Open late", status="upcoming", end_date=today - timedelta(days=2))
    names = lambda due: {c["name"] for c in admin_client.get(f"/api/v1/contracts?due={due}").json()["items"]}  # noqa: E731
    assert names("30") == {"Open soon", "In review soon"}
    assert names("overdue") == {"Open late"}
