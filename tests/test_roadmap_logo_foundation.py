"""Roadmap in the register and the Assizio logo (2.49.0, docs/ROADMAP-LOGO-SPEC.md): the foundation's promises.

Design calls 4 to 10: the renamed cookies sign everyone out once and change nothing else, old token prefixes keep
working, the logo files are plain static files under the CSP, the product logo stands in only where no organisation
logo is set and only while the product name is Assizio, the report header uses the PNG, and the email footer carries
the lockup inside the message.

Core's tests. Those that need ee/ are in ee/tests/test_roadmap_logo_foundation.py.
"""

from __future__ import annotations

import email.policy
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import product
from app.models import User
from app.platform.services import mail
from app.platform.services.branding import Branding
from app.reporting.services import report_export


ROOT = Path(__file__).resolve().parents[1]


STATIC = ROOT / "app" / "static"


LOGO_FILES = ["brand/assizio-lockup-light.svg", "brand/assizio-lockup-dark.svg", "brand/assizio-mark-light.svg",
              "brand/assizio-mark-dark.svg", "icons/favicon.svg"]


# ------------------------------------------------------------------ design call 4: cookies renamed, nothing else
def test_the_identifiers_carry_the_product_name():
    assert product.SESSION_COOKIE == "assizio_session" and product.SSO_FLOW_COOKIE == "assizio_sso"
    assert product.TOKEN_PREFIX == "asz_" and "areg_" in product.LEGACY_TOKEN_PREFIXES


def test_a_session_under_the_old_cookie_name_signs_nobody_in(app, db):
    signed = TestClient(app, follow_redirects=False)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    assert signed.post(f"/test/sign-in/{admin.id}").status_code == 200
    value = signed.cookies[product.SESSION_COOKIE]
    assert "asset_register_session" not in signed.cookies
    stale = TestClient(app, follow_redirects=False)
    stale.cookies.set("asset_register_session", value)  # a session issued before the upgrade
    assert stale.get("/").status_code == 303
    assert stale.get("/").headers["location"].startswith("/login")


def test_csrf_still_works_under_the_new_cookie(admin_client):
    assert admin_client.post("/logout").status_code == 403
    assert admin_client.post("/logout", data={"csrf_token": admin_client.csrf_token}).status_code == 303


# ------------------------------------------------------------------ design call 5: logo files are static files
@pytest.mark.parametrize("name", LOGO_FILES)
def test_logo_svgs_hold_outlines_only(name):
    text = (STATIC / name).read_text()
    assert text.lstrip().startswith("<svg")
    for banned in ("<script", "javascript:", "<foreignObject", "<image", "xlink:href=\"http", "href=\"http", "@import",
                   "url(http", "<iframe", "on" + "load="):
        assert banned not in text, (name, banned)
    assert not re.search(r"\son[a-z]+=", text), name  # no event handlers


@pytest.mark.parametrize("path, media", [
    ("/static/icons/favicon.svg", "image/svg+xml"), ("/static/icons/favicon.ico", "image/vnd.microsoft.icon"),
    ("/static/icons/apple-touch-icon.png", "image/png"), ("/static/icons/icon-192.png", "image/png"),
    ("/static/icons/icon-512.png", "image/png"), ("/static/brand/assizio-lockup-light.svg", "image/svg+xml"),
    ("/static/brand/assizio-lockup-dark.svg", "image/svg+xml"), ("/static/manifest.webmanifest", "application/manifest+json"),
])
def test_logo_files_are_served_as_static_files_with_the_security_headers(client, path, media):
    r = client.get(path)
    assert r.status_code == 200, path
    assert r.headers["content-type"].split(";")[0] == media
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "script-src 'self'" in r.headers["content-security-policy"]


def test_the_manifest_names_only_the_apps_own_icons():
    import json

    data = json.loads((STATIC / "manifest.webmanifest").read_text())
    assert data["name"] == "Assizio"
    srcs = [i["src"] for i in data["icons"]]
    assert srcs == ["/static/icons/icon-192.png", "/static/icons/icon-512.png"]
    for src in srcs:
        assert (STATIC / src.removeprefix("/static/")).is_file()
    assert {i["sizes"] for i in data["icons"]} == {"192x192", "512x512"}


def test_the_favicon_switches_with_the_colour_scheme_without_script():
    text = (STATIC / "icons" / "favicon.svg").read_text()
    assert "prefers-color-scheme:dark" in text.replace(" ", "") and "<script" not in text


# ------------------------------------------------------------------ design call 8: the product logo (3.5.0: always the lockup)
def test_the_product_is_always_assizio_and_the_lockup_always_stands_in():
    assert Branding().product_name == "Assizio"
    assert not hasattr(Branding(), "product_logo")  # no "mark" fallback: the product cannot be renamed any more
    with pytest.raises(TypeError):
        Branding(product_name="Northwind Register")


# ------------------------------------------------------------------ design call 9: report headers use the PNG
def test_a_report_header_takes_the_lockup_png_when_no_organisation_logo_is_set(settings):
    url = report_export.logo_data_url(settings, Branding())
    assert url and url.startswith("data:image/png;base64,")
    assert report_export.PRODUCT_LOGO_PNG.name == "assizio-lockup-light@2x.png"


def test_a_report_header_without_an_organisation_logo_always_has_the_lockup(settings):
    assert report_export.logo_data_url(settings, Branding(organisation_name="Northwind")).startswith("data:image/png;base64,")


# ------------------------------------------------------------------ design call 10: the email footer
def _message(db, branding):
    return mail.build_message(db, "test", "ann@example.org", {}, branding)


def test_an_email_carries_the_lockup_inside_the_message(db):
    message = _message(db, Branding(organisation_name="Example Org"))
    assert message.product_logo
    assert f'src="cid:{mail.PRODUCT_LOGO_CID}"' in message.html and 'alt="Assizio"' in message.html
    built = mail.mime_message(mail.MailConfig(from_address="register@example.org", from_name="Register"), message)
    parsed = email.message_from_bytes(built.as_bytes(), policy=email.policy.default)
    parts = [(p.get_content_type(), p.get("Content-ID")) for p in parsed.walk()]
    assert ("image/png", f"<{mail.PRODUCT_LOGO_CID}>") in parts
    assert ("multipart/related", None) in parts and ("text/plain", None) in parts
    image = next(p for p in parsed.walk() if p.get_content_type() == "image/png")
    assert image.get_content() == mail.PRODUCT_LOGO_PNG.read_bytes()
    assert "http" not in message.html.split("cid:")[1][:40]  # nothing fetched from anywhere


def test_an_email_names_the_organisation_in_the_header_and_always_shows_assizio_in_the_footer(db):
    message = _message(db, Branding(organisation_name="Northwind <Ltd>"))
    assert "Northwind &lt;Ltd&gt;" in message.html and "<Ltd>" not in message.html
    footer = message.html.rsplit("border-top:1px solid", 1)[1]
    assert f'src="cid:{mail.PRODUCT_LOGO_CID}"' in footer and 'alt="Assizio"' in footer
    plain = _message(db, Branding())
    assert plain.product_logo and "Assizio" in plain.html.split("padding:16px 24px;font-weight:600")[1][:30]
