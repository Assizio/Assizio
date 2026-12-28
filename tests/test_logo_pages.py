"""The Assizio logo in the pages (2.49.0, Task X1; docs/ROADMAP-LOGO-SPEC.md design calls 11, 12 and 15).

Default branding: the favicon set and the lockup. The product cannot be renamed (3.5.0), so there is no mark-and-name case.
An organisation logo replaces the product logo everywhere and no Assizio logo file is served on its pages. An
organisation favicon replaces the favicon set alone. The print-only brand follows the same cases on app pages.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import models
from app.platform.services import branding as brand
from tests.html_query import one
from tests.test_invitations_foundation import _token, admin, mail_on  # noqa: F401
from tests.test_mail_foundation import fake_smtp, saved, smtp_form  # noqa: F401
from tests.test_neutral_branding import PNG
from tests.test_password_reset_pages import _link_for, outbox, ready  # noqa: F401

FAVICON_SET = [
    ("icon", "/static/icons/favicon.ico", "32x32", None),
    ("icon", "/static/icons/favicon.svg", None, "image/svg+xml"),
    ("apple-touch-icon", "/static/icons/apple-touch-icon.png", None, None),
    ("manifest", "/static/manifest.webmanifest", None, None),
]
LOCKUP_LIGHT = "/static/brand/assizio-lockup-light.svg"
LOCKUP_DARK = "/static/brand/assizio-lockup-dark.svg"
MARK_LIGHT = "/static/brand/assizio-mark-light.svg"
MARK_DARK = "/static/brand/assizio-mark-dark.svg"
STATIC_FILES = [
    "/static/brand/assizio-lockup-light.svg", "/static/brand/assizio-lockup-dark.svg",
    "/static/brand/assizio-mark-light.svg", "/static/brand/assizio-mark-dark.svg",
    "/static/icons/favicon.ico", "/static/icons/favicon.svg", "/static/icons/apple-touch-icon.png",
    "/static/manifest.webmanifest",
]
# (role, path): the page each role can open; the sign-in pages are public and take no role.
# 3.0.0: the full brand heads the contextual panel (the 76 px rail holds only the mark), so each page here has one; a
# Staff account's panel is Help's.
APP_PAGES = [("admin", "/"), ("viewer", "/"), ("staff", "/help")]
PUBLIC_PAGES = ["login", "invite", "reset"]


def _save(db, settings, *, name="Assizio", org="", uploads=None):
    form = {"product_name": name, "organisation_name": org, "footer_text": "", "login_message": "",
            "primary": brand.NEUTRAL_PRIMARY}
    errors = brand.apply_form(db, settings, form, uploads or {}, "admin@example.test")
    assert errors == []
    db.commit()
    return brand.load(db, settings)


def _icon_links(doc):
    links = []
    for node in doc.xpath("//*[@rel]"):
        if {"icon", "apple-touch-icon", "manifest"}.intersection(node.get("rel").lower().split()):
            assert node.tag == "link" and node.getparent().tag == "head"
            links.append((node.get("rel"), node.get("href"), node.get("sizes"), node.get("type")))
    return links


def _assert_lockup(doc, container):
    lockup = one(doc.find_class(container), container)
    for theme, src in (("light", LOCKUP_LIGHT), ("dark", LOCKUP_DARK)):
        image = one(lockup.find_class(f"brand__lockup--{theme}"), f"{theme} lockup")
        assert image.tag == "img" and "brand__lockup" in image.classes
        assert image.get("src") == src and image.get("alt") == "Assizio"


@pytest.fixture()
def viewer_client(app, db) -> TestClient:
    return _signed_in(app, db, "viewer", "logo-viewer@example.test")


@pytest.fixture()
def staff_client(app, db) -> TestClient:
    return _signed_in(app, db, "staff", "logo-staff@example.test")


def _signed_in(app, db, role, email) -> TestClient:
    user = models.User(email=email, display_name=f"{role.title()} Person", role=role, is_active=True)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.fixture()
def login_path() -> str:
    return "/login"


@pytest.fixture()
def invite_path(app, db, admin, mail_on):  # noqa: F811
    _user, token = _token(db, app, admin, mail_on)
    return f"/invite/{token}"


@pytest.fixture()
def reset_path(client, db, ready):  # noqa: F811
    return f"/password/reset/{_link_for(client, db, ready)}"


def _public(request, client, page):
    path = request.getfixturevalue(f"{page}_path")
    response = client.get(path)
    assert response.status_code == 200, path
    return response.text


# ------------------------------------------------------------------ default branding
@pytest.mark.parametrize("role, path", APP_PAGES)
def test_app_page_default_branding_shows_the_favicon_set_and_the_lockup(request, role, path):
    client = request.getfixturevalue(f"{role}_client")
    response = client.get(path)
    assert response.status_code == 200, (role, path)
    text = response.text
    doc = document_fromstring(text)
    assert _icon_links(doc) == FAVICON_SET
    _assert_lockup(doc, "shell-lockup")
    assert not doc.find_class("wordmark")  # the artwork holds the name
    assert '<div class="print-brand"><img src="%s" alt="Assizio"></div>' % LOCKUP_LIGHT in text


@pytest.mark.parametrize("page", PUBLIC_PAGES)
def test_sign_in_page_default_branding_shows_the_favicon_set_and_the_lockup(request, client, page):
    text = _public(request, client, page)
    doc = document_fromstring(text)
    assert _icon_links(doc) == FAVICON_SET
    _assert_lockup(doc, "login__lockup")
    assert not doc.find_class("login__wordmark")


# ------------------------------------------------------------------ a posted product name changes nothing
@pytest.mark.parametrize("role, path", APP_PAGES)
def test_app_page_posting_a_product_name_still_shows_the_lockup(request, db, settings, role, path):
    _save(db, settings, name="Northwind Register")
    client = request.getfixturevalue(f"{role}_client")
    text = client.get(path).text
    doc = document_fromstring(text)
    _assert_lockup(doc, "shell-lockup")
    assert "Northwind Register" not in text
    assert not doc.find_class("wordmark")


@pytest.mark.parametrize("page", PUBLIC_PAGES)
def test_sign_in_page_posting_a_product_name_still_shows_the_lockup(request, db, settings, client, page):
    _save(db, settings, name="Northwind Register")
    text = _public(request, client, page)
    doc = document_fromstring(text)
    _assert_lockup(doc, "login__lockup")
    assert "Northwind Register" not in text
    assert not doc.find_class("login__wordmark")


# ------------------------------------------------------------------ organisation logos win everywhere
ORG_UPLOADS = {"logo_light": PNG, "logo_dark": PNG, "favicon": PNG}


@pytest.mark.parametrize("role, path", APP_PAGES)
def test_app_page_organisation_logos_replace_the_product_logo(request, db, settings, role, path):
    saved_brand = _save(db, settings, org="Northwind Traders", uploads=dict(ORG_UPLOADS))
    client = request.getfixturevalue(f"{role}_client")
    text = client.get(path).text
    assert saved_brand.logo_light_url in text and saved_brand.logo_dark_url in text
    assert "/static/brand/" not in text
    assert 'class="print-brand"' in text and f'<img src="{saved_brand.logo_light_url}"' in text
    doc = document_fromstring(text)
    assert _icon_links(doc) == [("icon", saved_brand.favicon_url, None, "image/png")]


@pytest.mark.parametrize("page", PUBLIC_PAGES)
def test_sign_in_page_organisation_logos_replace_the_product_logo(request, db, settings, client, page):
    saved_brand = _save(db, settings, org="Northwind Traders", uploads=dict(ORG_UPLOADS))
    text = _public(request, client, page)
    doc = document_fromstring(text)
    panel = one(doc.find_class("login__brand"), "sign-in brand")
    image = one(panel.xpath(".//img"), "organisation logo")
    assert image.get("src") == saved_brand.logo_light_url and image.get("alt") == "Northwind Traders"
    assert "/static/brand/" not in text and not doc.find_class("login__lockup")
    assert _icon_links(doc) == [("icon", saved_brand.favicon_url, None, "image/png")]


# ------------------------------------------------------------------ an organisation favicon alone
def test_organisation_favicon_replaces_the_favicon_set_only(admin_client, db, settings):
    saved_brand = _save(db, settings, uploads={"favicon": PNG})
    text = admin_client.get("/").text
    doc = document_fromstring(text)
    assert _icon_links(doc) == [("icon", saved_brand.favicon_url, None, "image/png")]
    _assert_lockup(doc, "shell-lockup")


@pytest.mark.parametrize("page", ["login", "invite", "reset"])
def test_sign_in_page_organisation_favicon_replaces_the_favicon_set_only(request, db, settings, client, page):
    saved_brand = _save(db, settings, uploads={"favicon": PNG})
    text = _public(request, client, page)
    doc = document_fromstring(text)
    assert _icon_links(doc) == [("icon", saved_brand.favicon_url, None, "image/png")]
    assert "apple-touch-icon" not in text and "favicon.ico" not in text


# ------------------------------------------------------------------ the static files
@pytest.mark.parametrize("path", STATIC_FILES)
def test_the_logo_and_icon_files_are_served(client, path):
    assert client.get(path).status_code == 200, path


def test_the_dark_lockup_sizing_matches_its_file():
    """2.51.1: the dark lockup's viewBox holds its halo; the stylesheet sizes it from the same numbers, so the logo
    itself is as large as the light one and centred the same way."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    def box(name):
        text = (root / "app/static/brand" / name).read_text()
        return [float(v) for v in re.search(r'viewBox="([^"]+)"', text).group(1).split()]
    light, dark = box("assizio-lockup-light.svg"), box("assizio-lockup-dark.svg")
    assert light[3] == 39 and dark[3] == 59.5
    assert dark[1] + dark[3] - (light[1] + light[3]) == light[1] - dark[1] == 10.25  # halo above, below and left
    css = (root / "app/static/css/app.css").read_text()
    assert ".brand__lockup--dark { height: calc(var(--lockup-h) * 59.5 / 39);" in css
    assert css.count("calc(var(--lockup-h) * -10.25 / 39)") == 3
    assert ".brand__lockup { --lockup-h: 36px;" in css and ".login__lockup .brand__lockup { --lockup-h: 48px; }" in css
    # 3.0.0: the old sidebar's centred .brand row is gone; the lockup heads the panel (.shell-lockup).
    assert ".shell-lockup {" in css
