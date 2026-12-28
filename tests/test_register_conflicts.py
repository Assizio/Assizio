from app.models import Asset, Suggestion, User
from app.register.services.register_conflicts import asset_etag
from tests.asset_edit import asset_revision  # noqa: F401
from tests.helpers_collector_foundation import _company  # noqa: F401
from tests.test_write_tokens_pages import _token  # noqa: F401


def test_form_and_api_cannot_save_the_same_revision(admin_client, make_asset, db):
    asset = make_asset()
    url = f"/assets/{asset.id}/edit"
    api = f"/api/v1/assets/{asset.id}"
    page = admin_client.get(url)
    token = asset_revision(page.text, url)
    assert token
    assert asset_etag(asset) == f'"{token}"'
    headers = {"Authorization": "Bearer " + _token(db, "assets:update")}
    assert admin_client.patch(api, headers=headers, json={"name": "No revision"}).status_code == 428
    headers["If-Match"] = asset_etag(asset)
    saved = admin_client.patch(api, headers=headers, json={"name": "Newer name"})
    assert saved.status_code == 200 and saved.headers["ETag"] != headers["If-Match"]
    assert admin_client.patch(api, headers=headers, json={"name": "Earlier"}).status_code == 412
    conflict = admin_client.post(url, data={"revision": token, "csrf_token": admin_client.csrf_token,
                                           "name": "Earlier name"})
    assert conflict.status_code == 409
    assert "Newer name" in conflict.text and "Earlier name" in conflict.text
    db.refresh(asset)
    assert asset.name == "Newer name"


def test_related_change_and_cross_company_owner(admin_client, make_asset, db):
    asset = make_asset()
    url = f"/assets/{asset.id}/edit"
    form = dict(name="Current", category="hardware", lifecycle_stage="in_use", classification="Internal",
                currency="GBP", revision=asset_etag(asset).strip('"'), csrf_token=admin_client.csrf_token)
    db.add(Suggestion(rule_key="owner", fingerprint="owner:asset:1", entity_type="asset", entity_id=asset.id))
    db.commit()
    assert admin_client.post(url, data=form).status_code == 409
    other = User(display_name="Elsewhere", email="elsewhere@example.test", company_id=_company(db, "Other").id)
    db.add(other)
    db.commit()
    form.update(revision=asset_etag(asset).strip('"'), owner_id=str(other.id))
    assert "Owner must belong" in admin_client.post(url, data=form).text
    db.expire_all()
    assert db.get(Asset, asset.id).owner_id is None


def test_simultaneous_form_and_api_have_one_winner(admin_client, client, make_asset, db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    asset = make_asset()
    revision = asset_etag(asset)
    token = _token(db, "assets:update")
    gate = Barrier(2, timeout=10)

    def form():
        gate.wait()
        return admin_client.post(f"/assets/{asset.id}/edit", data={
            "revision": revision.strip('"'), "csrf_token": admin_client.csrf_token,
            "name": "Browser", "category": "hardware", "classification": "Internal",
            "currency": "GBP", "lifecycle_stage": "in_use"})

    def patch():
        gate.wait()
        return client.patch(f"/api/v1/assets/{asset.id}", json={"name": "API"},
                            headers={"Authorization": "Bearer " + token, "If-Match": revision})

    with ThreadPoolExecutor(max_workers=2) as pool:
        browser, api = pool.submit(form), pool.submit(patch)
        statuses = browser.result().status_code, api.result().status_code
    assert statuses in {(303, 412), (409, 200)}
    db.refresh(asset)
    assert asset.name == ("Browser" if statuses[0] == 303 else "API")
