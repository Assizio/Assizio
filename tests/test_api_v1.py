"""Executable examples for authorised v1 integrators."""
from typing import TypedDict

import pytest
from fastapi import Response

from app.platform.services.api_v1 import Error, Page, bounds, page_response


class Product(TypedDict):
    id: int
    name: str


@pytest.mark.parametrize("number,total,count,next_page", [
    (1, 0, 0, None), (1, 3, 2, "2"), (2, 3, 1, None), (2, 4, 2, None), (3, 4, 0, None),
])
def test_catalogue_fixture(number, total, count, next_page):
    visible: list[Product] = [{"id": i, "name": "Reader"} for i in range(total)]
    page, limit = bounds(number, 2)
    rows = visible[(page - 1) * limit:page * limit]
    response = Response()
    result: Page[Product] = page_response(response, rows, page=page, limit=limit, total=total)
    assert result == {"items": rows, "page": number, "limit": 2, "total": total}
    assert len(result["items"]) == count
    assert response.headers.get("X-Next-Page") == next_page


def test_bounds():
    assert bounds() == (1, 100)
    assert bounds(-1, 0) == (1, 1)
    assert bounds(2, 999) == (2, 500)


def test_error_examples(admin_client):
    missing: Error = {"detail": "Asset not found"}
    response = admin_client.get("/api/v1/assets/999999")
    assert response.status_code == 404 and response.json() == missing
    response = admin_client.get("/api/v1/assets?page=two")
    invalid: Error = response.json()
    assert response.status_code == 422
    assert invalid["detail"][0]["loc"] == ["query", "page"]


@pytest.mark.parametrize("resource", ["assets", "contracts"])
def test_http_pages(resource, admin_client, make_asset, make_contract):
    url = f"/api/v1/{resource}"
    empty = admin_client.get(url)
    assert empty.json() == {"items": [], "page": 1, "limit": 100, "total": 0}
    assert "X-Next-Page" not in empty.headers
    make = make_asset if resource == "assets" else make_contract
    ids = [make(name="Same").id for _ in range(3)]
    for number, expected, continuation in [(1, ids[:2], "2"), (2, ids[2:], None), (3, [], None)]:
        response = admin_client.get(url, params={"page": number, "limit": 2})
        assert response.headers.get("X-Next-Page") == continuation
        assert [row["id"] for row in response.json()["items"]] == expected
        assert response.json()["total"] == 3
    for arg in ("page", "limit"):
        assert admin_client.get(url, params={arg: "bad"}).status_code == 422
    clamped = admin_client.get(url + "?page=-2&limit=0")
    assert clamped.json()["page"] == clamped.json()["limit"] == 1
    assert clamped.headers["X-Next-Page"] == "2"
    assert admin_client.get(url + "?limit=999").json()["limit"] == 500


def test_merged_record_keeps_its_identity(admin_client, make_asset):
    target = make_asset()
    old = make_asset(merged_into_asset_id=target.id, lifecycle_stage="retired")
    detail = admin_client.get(f"/api/v1/assets/{old.id}").json()
    assert detail["id"] == old.id and detail["merged_into"] == target.id
    assert admin_client.get("/api/v1/assets?stage=retired").json()["items"] == [detail]


def test_asset_read_revision_guards_patch(client, db):
    from app.models import Asset
    from app.register.services.register_conflicts import asset_etag
    from tests.test_write_tokens_foundation import ASSET
    from tests.test_write_tokens_pages import _token

    token = _token(db, "read", "assets:create", "assets:update")
    headers = {"Authorization": "Bearer " + token}
    created = client.post("/api/v1/assets", headers=headers, json=ASSET)
    assert created.status_code == 201
    url = created.headers["Location"]
    response = client.get(url, headers=headers)
    assert response.status_code == 200
    asset = db.get(Asset, created.json()["id"])
    assert response.headers["ETag"] == created.headers["ETag"] == asset_etag(asset)
    headers["If-Match"] = response.headers["ETag"]
    saved = client.patch(url, headers=headers, json={"name": "Updated"})
    assert saved.status_code == 200 and saved.headers["ETag"] != headers["If-Match"]
    assert client.get(url, headers=headers).headers["ETag"] == saved.headers["ETag"]
    assert client.patch(url, headers=headers, json={"name": "Stale"}).status_code == 412
    missing = client.get("/api/v1/assets/999999", headers=headers)
    assert missing.status_code == 404 and "ETag" not in missing.headers
