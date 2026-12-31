"""Task A1 (phase 2 step A): neutral styling and templates.

Guards that no legacy brand wording survives in the product surface (templates,
CSS, JS, help text, user-visible strings), that app.css is a neutral contract
over the branding custom properties, and that pages render from the runtime
branding object, both with the default identity and with a saved one. From 3.5.0
(#417) the product is always Assizio and a saved branding changes only the
organisation name, logos, favicon, accent colour and sign-in message.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from lxml.html import document_fromstring

from app.platform.services import branding as brand
from tests import css_checks
from tests.html_query import one, text as node_text
from tests.template_files import TemplateTree

ROOT = Path(__file__).resolve().parent.parent / "app"
TESTS = Path(__file__).resolve().parent

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

# --------------------------------------------------------------------- hygiene

# Directories never scanned (allow-list): a branding pack, the changelog, docs
# and the tests themselves legitimately mention the old brand.
def _scanned_files() -> list[Path]:
    files = [
        *sorted(TemplateTree().glob("*.html")),
        *sorted((ROOT / "static" / "css").glob("*.css")),
        *sorted((ROOT / "static" / "js").glob("*.js")),
        ROOT / "help_text.py",
        ROOT / "constants.py",
        ROOT / "cli.py",
    ]
    # Guard against a glob that matches nothing: templates alone are ~35 files.
    assert len(files) >= 40, f"only {len(files)} files scanned; a glob matched nothing"
    return files


BYTES_WORD = re.compile(r"\bBytes\b")
BYTES_HEX = re.compile(r"#(?:0e1426|64fffc|ff5964|d3ff6b|eceff1)\b", re.IGNORECASE)


def test_no_bytes_wording_in_the_product_surface():
    offenders: list[str] = []
    for path in _scanned_files():
        text = path.read_text(encoding="utf-8")
        for label, regex in (
            ("\\bBytes\\b", BYTES_WORD),
            ("bytes hex colour", BYTES_HEX),
        ):
            match = regex.search(text)
            if match:
                offenders.append(f"{path.relative_to(ROOT.parent)}: {label} -> {match.group(0)!r}")
    assert not offenders


def test_app_css_replaced_legacy_css_and_the_branding_packs_are_gone():
    assert (ROOT / "static" / "css" / "app.css").is_file()
    assert not (ROOT.parent / "branding-packs").exists()  # 3.5.0 (#417): no packs, so no Bytes pack either


def test_theme_choice_uses_the_same_key_before_and_after_first_paint():
    theme = (ROOT / "static" / "js" / "theme.js").read_text(encoding="utf-8")
    app_js = (ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
    assert 'getItem("theme-choice")' in theme
    assert "try" in theme and "catch" in theme
    # app.js reads and writes only the new key.
    assert 'getItem("theme-choice")' in app_js
    assert 'setItem("theme-choice", choice)' in app_js
    assert 'removeItem("theme-choice")' in app_js
    # No XSS-friendly primitives.
    for src in (theme, app_js):
        for forbidden in ("innerHTML", "eval(", "document.write"):
            assert forbidden not in src


# ------------------------------------------------------------------ CSS contract (Aurora, 2.24.0)


def _css() -> str:
    return (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")


def _declarations(body: str) -> dict[str, str]:
    return {name: value.strip() for name, value in re.findall(r"(--[a-z0-9-]+):\s*([^;]+);", body)}


def _token_block(css: str) -> str:
    """The Aurora token block (the first top-level :root rule, copied from aurora-tokens.css)."""
    match = re.search(r"^:root \{\n  color-scheme: light dark;(.*?)\n\}", css, re.M | re.DOTALL)
    assert match, "the Aurora token block is missing from app.css"
    return match.group(0)


STATUS_TOKENS = {"--crit", "--crit-bg", "--warn", "--warn-bg", "--ok", "--ok-bg", "--info", "--info-bg", "--idle-bg"}
ACCENT_TOKENS = {"--brand", "--accent", "--accent-hover", "--accent-ink", "--accent-tint", "--accent-tint-strong", "--on-accent"}


def test_the_token_block_holds_every_aurora_token():
    declared = _declarations(_token_block(_css()))
    for name in STATUS_TOKENS | ACCENT_TOKENS | {"--bg", "--surface", "--surface-2", "--rail", "--ink", "--ink-2",
                                                 "--muted", "--line", "--line-strong", "--font", "--mono"}:
        assert name in declared, name
    assert declared["--font"].startswith('"Host Grotesk"') and declared["--mono"].startswith('"Reddit Mono"')


def test_the_fallback_brand_is_the_branding_default():
    """app.css's own --brand (used until /branding.css loads) is the service's default primary."""
    brand_value = _declarations(_token_block(_css()))["--brand"]
    numbers = [float(x) for x in re.fullmatch(r"oklch\(([\d.]+) ([\d.]+) ([\d.]+)\)", brand_value).groups()]
    assert brand.oklch_to_hex(*numbers) == brand.NEUTRAL_PRIMARY
    light, dark = brand.accent_tokens(brand.NEUTRAL_PRIMARY)["--accent"]
    assert light == brand.NEUTRAL_PRIMARY
    assert dark == brand.oklch_to_hex(0.80, numbers[1] * 0.6, numbers[2])  # oklch(from brand 0.80 c*0.6 h)


def test_the_generated_stylesheet_only_replaces_the_accent_tokens():
    names = set(brand.tokens(brand.DEFAULTS)["light"]) | set(brand.tokens(brand.DEFAULTS)["dark"])
    assert names == ACCENT_TOKENS
    assert not names & STATUS_TOKENS


def test_every_custom_property_used_is_defined_in_app_css():
    """Defined, or used with a fallback that is (#751). The rules are tested in tests/test_design_guardrails.py."""
    assert css_checks.unresolved_variables(_css()) == []


LITERAL_COLOUR = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\([^)]*\)")


def _is_pure_white_or_black(token: str) -> bool:
    low = token.lower().replace(" ", "")
    if low.startswith("#"):
        digits = low[1:]
        if len(digits) == 3:
            digits = "".join(c * 2 for c in digits)
        return digits in {"ffffff", "000000"}
    channels = re.findall(r"\d+", token)
    return len(channels) >= 3 and (channels[:3] == ["255", "255", "255"] or channels[:3] == ["0", "0", "0"])


def test_no_literal_colours_outside_the_token_block():
    css = _css()
    masked = css.replace(_token_block(css), "\n", 1)
    offenders = [m.group(0) for m in LITERAL_COLOUR.finditer(masked) if not _is_pure_white_or_black(m.group(0))]
    assert offenders == []


def test_the_aurora_fonts_are_self_hosted_with_their_licences():
    css = _css()
    assert css.count('font-family: "Host Grotesk"') == 2
    assert css.count('font-family: "Reddit Mono"') == 2
    fonts = ROOT / "static" / "fonts"
    for name in ("host-grotesk-latin.woff2", "host-grotesk-latin-ext.woff2", "reddit-mono-latin.woff2",
                 "reddit-mono-latin-ext.woff2", "HostGrotesk-OFL.txt", "RedditMono-OFL.txt"):
        assert (fonts / name).is_file(), name
        if name.endswith(".woff2"):
            assert (fonts / name).read_bytes()[:4] == b"wOF2"
    assert not list(fonts.glob("bricolage*")) and not list(fonts.glob("plus-jakarta*"))
    assert "Bricolage" not in css and "Jakarta" not in css
    assert "fonts.g" not in css  # no font CDN


# ------------------------------------------------------------------- rendering


# The pages of the app navigation that Assizio Core serves. The exported Core tree has no scripts/smoke.sh.
CORE_PAGES = """/ /account /assets /contracts /renewals /people /suppliers /locations /integrations /audit /export/register
    /admin/users /admin/tokens /admin/branding /admin/classification /admin/categories /admin/fields /admin/sign-in
    /help/signing-in /admin/email /admin/email/templates /admin/email/templates/test /admin/email/log /help/email
    /software /software/decisions/new /help /help/getting-started /help/iso27001 /assets/new?category=cloud_service
    /suppliers/new""".split()


def _smoke_pages() -> list[str]:
    """The nav page list used by scripts/smoke.sh, which also covers the commercial pages; CORE_PAGES where it is absent."""
    smoke = TESTS.parent / "scripts" / "smoke.sh"
    if not smoke.is_file():
        return CORE_PAGES
    match = re.search(r"for p in ([^;]+); do", smoke.read_text(encoding="utf-8"), re.DOTALL)
    assert match, "could not find the page list in scripts/smoke.sh"
    pages = match.group(1).replace("\\\n", " ").split()
    assert set(CORE_PAGES) <= set(pages), set(CORE_PAGES) - set(pages)
    return pages


PAGES = _smoke_pages() + ["/help/lifecycle", "/login"]


@pytest.mark.parametrize(
    "page",
    [pytest.param(p, id=p.lstrip("/").replace("?", "_").replace("=", "-")) for p in PAGES],
)
def test_pages_render_neutral_branding_with_default_branding(admin_client, client, page):
    response = (client if page == "/login" else admin_client).get(page)
    assert response.status_code == 200, page
    text = response.text
    assert "Assizio" in text, page
    # 3.0.0: the lockup heads the contextual panel and prints on every page; a page with no panel shows the mark in
    # the rail.
    assert "/static/brand/assizio-lockup-light.svg" in text, page
    assert "/static/brand/assizio-lockup-dark.svg" in text or "/static/brand/assizio-mark-dark.svg" in text, page
    doc = document_fromstring(text)
    assert not doc.find_class("wordmark"), page
    styles = doc.xpath("/html/head/link[@rel='stylesheet']/@href")
    assert any(re.fullmatch(r"/static/css/app\.css\?v=[0-9a-f]{12}", url) for url in styles), page
    assert f"/branding.css?v={brand.DEFAULTS.version}" in styles, page
    # No logo uploaded: the Assizio lockup stands in, and no old asset paths.
    assert "/branding/files/" not in text, page
    assert "Bytes" not in text, page


CUSTOM_FORM = {
    "organisation_name": "Northwind Traders",
    "login_message": "Use your work account.\nAccess is logged.",
    "primary": "#0e1426",
}


def _save_custom(db, settings) -> brand.Branding:
    uploads = {"logo_light": PNG, "logo_dark": PNG, "favicon": PNG}
    errors = brand.apply_form(db, settings, dict(CUSTOM_FORM), uploads, "admin@example.test")
    assert errors == []
    db.commit()
    return brand.load(db, settings)


def test_pages_render_saved_branding(admin_client, client, db, settings):
    saved = _save_custom(db, settings)
    assert saved.logo_dark_url and saved.logo_light_url and saved.favicon_url
    for page in PAGES:
        response = (client if page == "/login" else admin_client).get(page)
        assert response.status_code == 200, page
        text = response.text
        doc = document_fromstring(text)
        assert "Assizio" in node_text(one(doc.xpath("/html/head/title"), page)), page
        assert saved.logo_dark_url in text or page == "/login", page
        assert saved.logo_light_url in text or page != "/login", page
        if page == "/login":
            images = one(doc.find_class("login__brand"), page).xpath(".//img")
            expected = saved.logo_light_url
        else:
            images = doc.find_class("brand__logo--dark")
            expected = saved.logo_dark_url
        assert images and all(img.tag == "img" and img.get("src") == expected
                              and img.get("alt") == "Northwind Traders" for img in images), page
        assert doc.xpath("/html/head/link[@rel='icon'][@href=$url][@type='image/png']", url=saved.favicon_url), page
        assert not doc.find_class("wordmark"), page


def test_sign_in_page_shows_the_branding_message_with_line_breaks(client, db, settings):
    _save_custom(db, settings)
    page = client.get("/login").text
    doc = document_fromstring(page)
    assert node_text(one(doc.xpath("//h1"), "sign-in heading")) == "Sign in to Assizio"
    message = one(doc.find_class("login-message"), "sign-in message")
    assert message.tag == "p" and message.text_content() == CUSTOM_FORM["login_message"]
    assert "Use your work account.\nAccess is logged." in page  # line break kept intact


def test_sign_in_message_is_escaped(client, db, settings):
    form = dict(CUSTOM_FORM, login_message="<script>alert(1)</script>")
    errors = brand.apply_form(db, settings, form, {}, "admin@example.test")
    assert errors == []
    db.commit()
    page = client.get("/login").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)" not in page


def test_print_is_light_whatever_the_theme():
    """/branding.css loads after app.css and the dark theme sets color-scheme with a more specific
    selector, so print must force the light scheme with !important or a dark printout is unreadable."""
    css = _css()
    match = re.search(r"@media print \{(.*?)\n\}", css, re.DOTALL)
    assert match, "no print block"
    assert re.search(r":root \{ color-scheme: light !important; \}", match.group(1))
