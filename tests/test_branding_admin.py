"""The admin Branding page (1.2.0, narrowed 3.5.0): organisation name, logos, favicon, accent colour, sign-in message.

Every assertion here goes through the real routes with a signed-in client, so what is
tested is the page an admin uses: who may reach it, what the form offers, what a
rejected submission shows and leaves untouched, and what a saved one leaves behind.
The service itself is covered by tests/test_branding_foundation.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from lxml.html import document_fromstring

from app.models import User
from app.platform.services import branding as brand
from tests.html_query import one, text

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
SVG = b'<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'
SVG_ENTITY = b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x "y">]><svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'
SVG_SCRIPT = b'<svg xmlns="http://www.w3.org/2000/svg"><script>document.title="pwned"</script></svg>'

PAGE = "/admin/branding"
EDIT = "/admin/branding/edit"


@pytest.fixture(autouse=True)
def _no_prune_grace(monkeypatch):
    """#139: replaced files are kept for brand.PRUNE_GRACE; these tests check what is deleted, so no grace here."""
    from datetime import timedelta

    monkeypatch.setattr(brand, "PRUNE_GRACE", timedelta(0))

# A palette that passes the contrast rules, so only the field under test can fail.
FORM = {
    "organisation_name": "Northwind Ltd",
    "login_message": "Use your Northwind account.",
    "primary": "#0e1426",
}


def _form(**overrides: str) -> dict[str, str]:
    return {**FORM, **overrides}


def _post(admin_client, path: str, data: dict[str, str] | None = None, files: dict | None = None):
    payload = dict(data or {})
    payload["csrf_token"] = admin_client.csrf_token
    return admin_client.post(path, data=payload, files=files)


def _save(admin_client, **overrides) -> None:
    """A valid submission through the route; raises if the page rejected it."""
    files = overrides.pop("files", None)
    response = _post(admin_client, PAGE, data=_form(**overrides), files=files)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == PAGE


def _other_role(db, client, role: str) -> str:
    """A user in `role`, signed in on `client`; returns their CSRF token."""
    user = User(email=f"{role}@example.test", display_name=role.title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    return client.post(f"/test/sign-in/{user.id}").json()["csrf"]


def _branding_link(html):
    doc = document_fromstring(html)
    link = one(doc.xpath("//nav[@aria-label='Settings']//a[@href=$url]", url=PAGE), "Branding link")
    assert "panel-item" in link.classes and "data-settings-item" in link.attrib
    assert text(link) == "Branding"
    return link


def _branding_form(doc):
    """The edit page's one save form (the summary's Reset form posts to /admin/branding/reset)."""
    return one(doc.xpath("//main//form[@method='post'][@action=$url]", url=PAGE), "branding form")


def _assert_rejected(html, needle):
    doc = document_fromstring(html)
    assert needle in html
    assert any(needle in text(alert) for alert in doc.xpath("//main//*[@role='alert']"))
    assert text(one(doc.xpath("//h1"), "heading")) == "Change branding", "a refusal re-renders the edit page"
    field = one(_branding_form(doc).xpath(".//input[@name='organisation_name']"), "organisation name")
    assert field.get("value") == "Half Saved Ltd"


# ------------------------------------------------------------------------- who gets in
def test_anonymous_is_sent_to_the_sign_in_page(client):
    response = client.get(PAGE)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_a_non_admin_is_refused_every_route(app, db, client, role):
    token = _other_role(db, client, role)
    assert client.get(PAGE).status_code == 403, "GET summary"
    assert client.get(EDIT).status_code == 403, "GET form"
    for path in (PAGE, f"{PAGE}/reset"):
        assert client.post(path, data={"csrf_token": token}).status_code == 403, path
    assert brand.load(db, app.state.settings) == brand.DEFAULTS


def test_an_admin_post_without_the_csrf_token_is_refused(admin_client, db, settings):
    for path in (PAGE, f"{PAGE}/reset"):
        assert admin_client.post(path, data=_form()).status_code == 403, path
    assert brand.load(db, settings) == brand.DEFAULTS


def test_the_nav_entry_is_for_admins_only(app, db, client, admin_client):
    _branding_link(admin_client.get("/admin/users").text)
    _other_role(db, client, "editor")
    html = client.get("/").text
    assert 'href="/admin/branding"' not in html
    assert not document_fromstring(html).xpath("//*[@href=$url]", url=PAGE)


def test_the_nav_entry_marks_the_branding_page_current(admin_client):
    html = admin_client.get(PAGE).text
    assert _branding_link(html).get("aria-current") == "page"


# ------------------------------------------------------------------------ what it renders
def test_the_form_offers_only_the_kept_fields_and_protects_every_post(admin_client):
    html = admin_client.get(EDIT).text
    doc = document_fromstring(html)
    heading = one(doc.xpath("//h1"), "page heading")
    assert text(heading) == "Change branding" and heading.xpath("ancestor::main")
    form = _branding_form(doc)
    for name in ("organisation_name", "login_message", "primary", "primary_picker", "logo_light", "logo_dark", "favicon"):
        field = one(form.xpath(".//input[@name=$name] | .//textarea[@name=$name]", name=name), name)
        assert field.get("id") and "disabled" not in field.attrib, name
        if name == "primary_picker":
            assert field.get("aria-label") == "Pick the primary colour"
        else:
            label = one(form.xpath(".//label[@for=$target]", target=field.get("id")), name)
            assert text(label), name
    for name in ("product_name", "footer_text", "secondary", "tertiary", "secondary_picker", "tertiary_picker",
                 "font_head", "font_body", "font_head_file", "font_body_file", "pack"):
        assert f'name="{name}"' not in html, name
        assert not doc.xpath("//*[@name=$name]", name=name), name
    assert "Save changes" in html and "Save branding" not in html
    assert "4.5:1" in html and "status colours" in html.lower()
    for gone in ("branding pack", "Branding pack", "/admin/branding/export", "/admin/branding/import",
                 "font licence", "Product name", "Footer text", "Secondary colour", "Tertiary", "Heading font"):
        assert gone not in html, gone
    for block in doc.iter("form"):
        if block.get("method") != "get":
            token = one(block.xpath(".//input[@type='hidden'][@name='csrf_token']"), block.get("action"))
            assert token.get("value") and "disabled" not in token.attrib
    assert form.get("enctype") == "multipart/form-data"
    assert len(doc.xpath("//main//form")) == 1, "one form on the edit page"
    cancel = one(form.xpath(".//a[contains(@class,'btn')]"), "cancel")
    assert text(cancel) == "Cancel" and cancel.get("href") == PAGE
    summary = admin_client.get(PAGE).text
    assert "Preview (saved branding)" in summary and "Uploaded logos and the favicon are deleted." in summary
    doc = document_fromstring(summary)
    assert len(doc.xpath("//main//form")) == 1, "only Reset is a form on the summary"
    reset = one(doc.xpath("//form[@method='post'][@action=$url]", url=f"{PAGE}/reset"), "reset form")
    button = one(reset.xpath(".//button[@type='submit']"), "reset button")
    assert {"btn", "danger"} <= set(button.classes) and text(button) == "Reset branding"


def test_the_pack_routes_are_gone(admin_client):
    assert admin_client.get(f"{PAGE}/export").status_code in (404, 405)
    assert _post(admin_client, f"{PAGE}/import").status_code in (404, 405)


def test_the_page_ships_the_colour_sync_as_an_external_script(admin_client):
    html = admin_client.get(EDIT).text
    scripts = [node for node in document_fromstring(html).iter("script")
               if re.fullmatch(r"/static/js/branding-form\.js\?v=[0-9a-f]{12}", node.get("src", ""))]
    script = one(scripts, "versioned branding script")
    assert "defer" in script.attrib and not text(script)
    assert "<script>" not in html
    source = (Path(__file__).resolve().parent.parent / "app" / "static" / "js" / "branding-form.js").read_text()
    assert "addEventListener" in source and "innerHTML" not in source


# ----------------------------------------------------------------------------- the happy path
def test_a_valid_save_redirects_flashes_and_reaches_the_stylesheet(admin_client, client, db, settings):
    response = _post(admin_client, PAGE, data=_form(), files={"logo_light": ("logo.png", PNG, "image/png")})
    assert response.status_code == 303
    assert response.headers["location"] == PAGE
    assert "Branding saved." in admin_client.get(PAGE).text
    assert "Branding saved." not in admin_client.get(PAGE).text  # shown once

    saved = brand.load(db, settings)
    assert saved.organisation_name == FORM["organisation_name"]
    assert saved.login_message == FORM["login_message"]
    assert saved.primary == "#0e1426"
    assert saved.logo_light and not saved.logo_dark and not saved.favicon

    css = admin_client.get("/branding.css").text
    assert "--brand: #0e1426;" in css

    sign_in = client.get("/login").text  # the sign-in panel is where the light logo belongs
    panel = one(document_fromstring(sign_in).find_class("login__brand"), "sign-in brand")
    logo = one(panel.xpath(".//img"), "sign-in logo")
    assert logo.get("src") == saved.logo_light_url and logo.get("alt") == FORM["organisation_name"]
    assert FORM["login_message"] in sign_in
    assert "Sign in to Assizio" in sign_in


def test_the_product_name_cannot_be_changed_by_posting_one(admin_client, client, db, settings):
    _save(admin_client, product_name="Northwind Register", footer_text="Northwind internal use only.",
          secondary="#64fffc", tertiary="#d3ff6b", font_head="bricolage-grotesque")
    assert brand.load(db, settings).product_name == "Assizio"
    for page in (client.get("/login").text, admin_client.get("/").text, admin_client.get(PAGE).text):
        assert "Northwind Register" not in page and "Northwind internal use only." not in page
    login = document_fromstring(client.get("/login").text)
    assert text(one(login.xpath("/html/head/title"), "sign-in title")) == "Assizio"
    assert "Sign in to Assizio" in client.get("/login").text
    css = admin_client.get("/branding.css").text
    assert "#64fffc" not in css and "--font" not in css


def test_a_saved_logo_is_shown_in_its_preview_box_and_the_colour_boxes_are_filled(admin_client, db, settings):
    _save(admin_client, files={"logo_light": ("light.png", PNG, "image/png"), "logo_dark": ("dark.svg", SVG, "image/svg+xml")})
    saved = brand.load(db, settings)
    html = admin_client.get(EDIT).text
    form = _branding_form(document_fromstring(html))
    for theme, url in (("light", saved.logo_light_url), ("dark", saved.logo_dark_url)):
        box = one([box for box in form.find_class("logo-box") if theme in box.classes], theme)
        image = one(box.xpath(".//img"), f"{theme} preview")
        assert image.get("src") == url and image.get("alt") == f"Current logo for {theme} backgrounds"
        name = f"remove_logo_{theme}"
        checkbox = one(form.xpath(".//input[@type='checkbox'][@name=$name]", name=name), name)
        assert checkbox.get("value") == "yes" and checkbox.get("id")
        assert text(one(form.xpath(".//label[@for=$target]", target=checkbox.get("id")), name)) == "Remove"


def test_the_colour_text_box_is_what_the_server_reads(admin_client, db, settings):
    """The picker is a convenience: the browser sends both, the service sees the text box."""
    _save(admin_client, primary="#0e1426", primary_picker="#123456")
    assert brand.load(db, settings).primary == "#0e1426"


def test_removing_a_logo_by_tick_alone_works(admin_client, db, settings):
    _save(admin_client, files={"favicon": ("icon.png", PNG, "image/png")})
    assert brand.load(db, settings).favicon
    _save(admin_client, remove_favicon="yes")
    saved = brand.load(db, settings)
    assert saved.favicon is None
    assert list(brand.branding_dir(settings).iterdir()) == []


# ------------------------------------------------------------------- rejected submissions
BAD_FORMS = [
    pytest.param({"primary": "#12345"}, None, "hex colour", id="five-digit-hex"),
    pytest.param({"primary": "red"}, None, "hex colour", id="colour-name"),
    pytest.param({"primary": "#777777"}, None, "4.47:1", id="primary-against-white"),
]


@pytest.mark.parametrize("overrides,files,needle", BAD_FORMS)
def test_a_rejected_colour_shows_the_message_and_the_typed_value(admin_client, db, settings, overrides, files, needle):
    _save(admin_client)
    before = brand.load(db, settings)
    response = _post(admin_client, PAGE, data=_form(organisation_name="Half Saved Ltd", **overrides), files=files)
    assert response.status_code == 200
    _assert_rejected(response.text, needle)
    assert brand.load(db, settings) == before


BAD_UPLOADS = [
    pytest.param({}, {"logo_light": ("bad.svg", SVG_ENTITY, "image/svg+xml")}, "DOCTYPE", id="svg-with-entity"),
    pytest.param({}, {"logo_light": ("big.png", PNG + b"0" * (512 * 1024), "image/png")}, "512 KB", id="logo-over-512-kb"),
    pytest.param({"remove_logo_light": "yes"}, {"logo_light": ("new.png", PNG, "image/png")}, "not both", id="new-file-and-remove"),
]


@pytest.mark.parametrize("overrides,files,needle", BAD_UPLOADS)
def test_a_rejected_upload_shows_the_message_and_changes_nothing(admin_client, db, settings, overrides, files, needle):
    _save(admin_client, files={"logo_light": ("keep.png", PNG, "image/png")})
    before = brand.load(db, settings)
    response = _post(admin_client, PAGE, data=_form(organisation_name="Half Saved Ltd", **overrides), files=files)
    assert response.status_code == 200
    _assert_rejected(response.text, needle)
    assert brand.load(db, settings) == before
    assert (brand.branding_dir(settings) / before.logo_light).is_file()


# ---------------------------------------------------------------------- the file name is a claim
def test_a_png_named_svg_is_stored_as_png_when_uploaded_through_the_form(admin_client, db, settings):
    _save(admin_client, files={"logo_light": ("logo.svg", PNG, "image/svg+xml")})
    saved = brand.load(db, settings)
    assert saved.logo_light.endswith(".png")
    response = admin_client.get(saved.logo_light_url)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content == PNG


def test_an_uploaded_svg_that_holds_script_is_served_sandboxed(admin_client, db, settings):
    _save(admin_client, files={"logo_dark": ("art.svg", SVG_SCRIPT, "image/svg+xml")})
    saved = brand.load(db, settings)
    assert saved.logo_dark.endswith(".svg")
    response = admin_client.get(saved.logo_dark_url)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"
    assert "sandbox" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"


def test_reset_goes_back_to_the_assizio_defaults_and_deletes_the_files(admin_client, db, settings):
    _save(admin_client, files={"logo_light": ("light.png", PNG, "image/png"), "favicon": ("icon.png", PNG, "image/png")})
    assert list(brand.branding_dir(settings).iterdir())

    response = _post(admin_client, f"{PAGE}/reset")
    assert response.status_code == 303
    assert response.headers["location"] == PAGE
    assert "Branding reset to the Assizio defaults." in admin_client.get(PAGE).text
    assert brand.load(db, settings) == brand.DEFAULTS
    assert list(brand.branding_dir(settings).iterdir()) == []
    assert f"--brand: {brand.NEUTRAL_PRIMARY};" in admin_client.get("/branding.css").text


# ------------------------------------------------------------------------- DDR-017: read first
def test_the_summary_shows_saved_values_and_not_set_for_blanks(admin_client):
    doc = document_fromstring(admin_client.get(PAGE).text)
    facts = {text(row.find("dt")): text(row.find("dd")) for row in doc.xpath("//div[contains(@class,'settings-row')]")}
    assert facts["Organisation name"] == "Not set" and facts["Sign-in page message"] == "Not set"
    assert facts["Logo for light backgrounds"] == "Not set" and facts["Favicon"] == "Not set"
    assert facts["Primary"] == brand.NEUTRAL_PRIMARY
    assert len(doc.xpath("//a[starts-with(@href, $url)]", url=EDIT + "#")) == 3  # one Change per panel, to its fields
    _save(admin_client, files={"logo_light": ("l.png", PNG, "image/png")})
    doc = document_fromstring(admin_client.get(PAGE).text)
    facts = {text(row.find("dt")): text(row.find("dd")) for row in doc.xpath("//div[contains(@class,'settings-row')]")}
    assert facts["Organisation name"] == FORM["organisation_name"] and facts["Primary"] == FORM["primary"]
    one(doc.xpath("//img[@alt='Current logo for light backgrounds']"), "saved logo")
