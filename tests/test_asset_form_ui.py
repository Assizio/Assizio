"""The category-aware asset form: hidden fields, detail inputs, quick-add buttons."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from lxml.html import HtmlElement

from app.models import Asset, User
from tests.asset_edit import asset_form
from tests.html_query import one

STATIC_JS = Path(__file__).parent.parent / "app" / "static" / "js"


def _field(form: HtmlElement, name: str) -> HtmlElement:
    wrapper = one(form.xpath(".//*[@data-field=$name]", name=name), f"field wrapper for {name}")
    one(wrapper.xpath(".//input[@name=$name]", name=name), name)
    return wrapper


def _detail_group(form: HtmlElement, category: str, *, hidden: bool) -> HtmlElement:
    group = one(form.xpath(".//*[@data-detail-category=$key]", key=category), f"{category} details")
    assert ("field-hidden" in group.classes) is hidden, category
    controls = group.xpath(".//input | .//select | .//textarea")
    assert controls, category
    if hidden:
        for control in controls:
            assert "disabled" in control.attrib, (category, control.get("name"))
    else:
        assert not group.xpath("descendant-or-self::*[@disabled]"), category
    return group


def _sign_in(app, db, email: str, role: str) -> TestClient:
    """Create a user and return a signed-in TestClient for them."""
    user = User(email=email, display_name=email, role=role)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]  # type: ignore[attr-defined]
    return client


# ------------------------------------------------------------- form rendering


def test_cloud_service_form_hides_hardware_fields(admin_client):
    html = admin_client.get("/assets/new", params={"category": "cloud_service"}).text
    form = asset_form(html)
    assert "field-hidden" in _field(form, "warranty_end").classes
    assert "field-hidden" not in _field(form, "purchase_cost").classes
    _detail_group(form, "cloud_service", hidden=False)
    _detail_group(form, "hardware", hidden=True)
    # the form carries the server-side state for the client-side switching
    assert "data-hidden-fields=" in html
    assert "data-field-labels=" in html


def test_hardware_form_default_shows_warranty(admin_client):
    html = admin_client.get("/assets/new").text
    form = asset_form(html)
    assert "field-hidden" not in _field(form, "warranty_end").classes
    _detail_group(form, "hardware", hidden=False)
    _detail_group(form, "cloud_service", hidden=True)


# --------------------------------------------------------------- create/edit


def test_create_cloud_asset_stores_details_and_drops_hidden_fields(admin_client, db):
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "category": "cloud_service",
            "name": "Contoso Cloud",
            "lifecycle_stage": "in_use",
            "currency": "GBP",
            "detail_service_url": "https://example.com",
            "detail_sso": "yes",
            "warranty_end": "2027-01-01",  # hidden for cloud_service: must be dropped
        },
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/assets/")
    asset = db.query(Asset).filter_by(name="Contoso Cloud").one()
    assert asset.attributes["details"] == {"service_url": "https://example.com", "sso": "yes"}
    assert asset.warranty_end is None


def test_edit_page_prefills_detail_fields(admin_client, db):
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "category": "cloud_service",
            "name": "Prefill Cloud",
            "lifecycle_stage": "in_use",
            "currency": "GBP",
            "detail_service_url": "https://example.com",
            "detail_sso": "yes",
        },
    )
    assert response.status_code == 303
    asset = db.query(Asset).filter_by(name="Prefill Cloud").one()
    html = admin_client.get(f"/assets/{asset.id}/edit").text
    group = _detail_group(asset_form(html), "cloud_service", hidden=False)
    url = one(group.xpath(".//input[@name='detail_service_url' and @type='url']"), "service URL")
    assert url.get("value") == "https://example.com"
    sso = one(group.xpath(".//select[@name='detail_sso']"), "single sign-on")
    assert one(sso.xpath(".//option[@selected]"), "selected SSO option").get("value") == "yes"


def test_detail_page_hides_category_fields_and_shows_details(admin_client, db):
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "category": "cloud_service",
            "name": "Detail Cloud",
            "lifecycle_stage": "in_use",
            "currency": "GBP",
            "detail_service_url": "https://example.com",
        },
    )
    assert response.status_code == 303
    asset = db.query(Asset).filter_by(name="Detail Cloud").one()
    html = admin_client.get(f"/assets/{asset.id}").text
    assert "Service URL" in html
    assert "Warranty end" not in html


# ---------------------------------------------------------- quick-add buttons


def test_quick_add_buttons_visible_to_editor_and_admin(app, db, admin_client):
    html = admin_client.get("/assets/new").text
    for kind in ("supplier", "location", "person"):
        assert f'data-quick-add="{kind}"' in html
    editor = _sign_in(app, db, "editor@example.test", "editor")
    html = editor.get("/assets/new").text
    for kind in ("supplier", "location", "person"):
        assert f'data-quick-add="{kind}"' in html


def test_quick_add_buttons_not_shown_to_viewer(app, db):
    viewer = _sign_in(app, db, "viewer-form@example.test", "viewer")
    response = viewer.get("/assets/new")
    # the form is editor-only, so a viewer never sees it (or its buttons)
    assert response.status_code == 403
    assert "data-quick-add=" not in response.text


# ----------------------------------------------------------------- static JS


def test_asset_form_js_files_exist_and_build_dom_safely():
    for name in ("asset-form.js", "quick-add.js"):
        path = STATIC_JS / name
        assert path.exists(), f"missing {name}"
        text = path.read_text(encoding="utf-8")
        assert "innerHTML" not in text
        assert "outerHTML" not in text
        assert "insertAdjacentHTML" not in text
        assert "eval(" not in text
