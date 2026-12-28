"""Branding foundation (1.2.0, narrowed 3.5.0): product identifiers, DATA_DIR, app settings, branding service, public routes."""

from __future__ import annotations

import io
import os
import random
import re
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import product
from app.config import Settings
from app.models import AppSetting, AuditEvent, User
from app.models import ApiToken, hash_token, issue_token, user_for_token
from app.platform.services import app_settings
from app.platform.services import branding as brand
from tests.html_query import one, text

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32
WOFF2 = b"wOF2" + b"\x00" * 64
SVG = b'<?xml version="1.0" encoding="UTF-8"?>\n<!-- logo -->\n<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'
SVG_SCRIPT = b'<svg xmlns="http://www.w3.org/2000/svg"><script>document.title="pwned"</script></svg>'


def _form(**overrides: str) -> dict[str, str]:
    base = {
        "organisation_name": "Acme Ltd",
        "login_message": "Use your Acme account.",
        "primary": "#0e1426",
    }
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def _no_prune_grace(monkeypatch, request):
    """#139: replaced files are kept for brand.PRUNE_GRACE; these tests check what is deleted, so no grace here
    (the grace itself is tested below, in the tests whose names say grace)."""
    if "grace" not in request.node.name:
        monkeypatch.setattr(brand, "PRUNE_GRACE", __import__("datetime").timedelta(0))


def _admin(db) -> User:
    return db.query(User).filter_by(email="admin@example.test").one()


def _save(db, settings, form=None, uploads=None) -> list[str]:
    errors = brand.apply_form(db, settings, form or _form(), uploads or {}, "admin@example.test")
    db.commit()
    brand.prune_files(db, settings)
    return errors


# ------------------------------------------------------------------ product identifiers
def test_product_constants_are_the_agreed_placeholders():
    assert product.DEFAULT_PRODUCT_NAME == "Assizio"
    assert product.SESSION_COOKIE == "assizio_session"
    assert product.SSO_FLOW_COOKIE == "assizio_sso"
    assert product.TOKEN_PREFIX == "asz_"
    assert product.LEGACY_TOKEN_PREFIXES == (
        "areg_",
    )


def test_session_cookie_uses_the_new_name_and_the_old_cookie_signs_nobody_in(app, admin_client, client):
    assert product.SESSION_COOKIE in admin_client.cookies
    assert "asset_register_session" not in admin_client.cookies
    value = admin_client.cookies[product.SESSION_COOKIE]
    assert admin_client.get("/").status_code == 200
    stale = TestClient(app, follow_redirects=False)
    stale.cookies.set("asset_register_session", value)  # a valid session under the previous name
    assert stale.get("/").status_code == 303


def test_new_tokens_use_the_new_prefix(db):
    _, plaintext = issue_token(db, "ci", _admin(db))
    db.commit()
    assert plaintext.startswith("asz_") and not plaintext.startswith(product.LEGACY_TOKEN_PREFIXES)
    assert user_for_token(db, plaintext).email == "admin@example.test"


@pytest.mark.parametrize("prefix", product.LEGACY_TOKEN_PREFIXES)
def test_tokens_issued_with_a_legacy_prefix_still_work(db, prefix):
    """Tokens issued with supported legacy prefixes keep working after the rename."""
    legacy = prefix + "A" * 43
    db.add(ApiToken(name="old", token_sha256=hash_token(legacy), created_by=_admin(db).id))
    db.commit()
    assert user_for_token(db, legacy).email == "admin@example.test"


def test_a_token_with_any_other_prefix_is_refused_even_if_its_hash_is_stored(db):
    other = "ghp_" + "B" * 43
    db.add(ApiToken(name="other", token_sha256=hash_token(other), created_by=_admin(db).id))
    db.commit()
    assert user_for_token(db, other) is None


def test_api_accepts_a_legacy_bearer_token(client, db):
    legacy = product.LEGACY_TOKEN_PREFIXES[-1] + "C" * 43
    db.add(ApiToken(name="old", token_sha256=hash_token(legacy), created_by=_admin(db).id))
    db.commit()
    assert client.get("/api/v1/summary", headers={"Authorization": f"Bearer {legacy}"}).status_code == 200


# ------------------------------------------------------------------ DATA_DIR
def test_data_dir_resolution(tmp_path, monkeypatch):
    monkeypatch.delenv("DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    assert Settings(database_url="postgresql://u@h/db", data_dir=str(tmp_path / "x")).resolved_data_dir() == tmp_path / "x"
    assert Settings(database_url="postgresql://u@h/db").resolved_data_dir() == tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "env"))
    assert Settings(database_url="postgresql://u@h/db").resolved_data_dir() == tmp_path / "env"


def test_branding_dir_is_created_private_and_refuses_unsafe_folders(settings, tmp_path):
    path = brand.branding_dir(settings, create=True)
    assert path == tmp_path / "data" / "branding"
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    path.chmod(0o755)
    with pytest.raises(brand.BrandingError):
        brand.branding_dir(settings)
    path.chmod(0o700)
    path.rmdir()
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    path.symlink_to(target)
    with pytest.raises(brand.BrandingError):
        brand.branding_dir(settings, create=True)


# ------------------------------------------------------------------ app settings
def test_app_settings_get_set_audits_and_skips_unchanged(db):
    assert app_settings.get(db, "demo", {"a": 1}) == {"a": 1}
    assert app_settings.set(db, "demo", {"a": 1, "b": "x"}, "admin@example.test") is True
    db.commit()
    row = db.get(AppSetting, "demo")
    assert row.updated_by == "admin@example.test" and row.updated_at is not None
    event = db.query(AuditEvent).filter_by(entity_type="settings").one()
    assert event.action == "update" and event.changes == {"a": [None, 1], "b": [None, "x"]}
    assert app_settings.set(db, "demo", {"a": 1, "b": "x"}, "admin@example.test") is False
    db.commit()
    assert db.query(AuditEvent).filter_by(entity_type="settings").count() == 1
    value = app_settings.get(db, "demo")
    value["a"] = 99  # a deep copy: mutating it changes nothing stored
    assert app_settings.get(db, "demo")["a"] == 1
    with pytest.raises(ValueError):
        app_settings.get(db, "")
    with pytest.raises(ValueError):
        app_settings.get(db, "k" * 101)


# ------------------------------------------------------------------ colours and contrast
@pytest.mark.parametrize("value", ["#1E293B", " #1e293b ", "#1e293b", "#1e293b\n"])
def test_colours_are_normalised(value):
    assert brand.normalise_colour(value) == "#1e293b"


@pytest.mark.parametrize("value", [
    "#fff", "red", "#12345g", "#1234567", "#123456;}", "#123456\n;}", "#123456 } body { x: url(//evil)",
    "rgb(0,0,0)", "var(--x)", "", "1e293b", "#12 345",
])
def test_anything_but_six_digit_hex_is_refused(value):
    with pytest.raises(brand.BrandingError):
        brand.normalise_colour(value)


def test_contrast_ratio_matches_wcag_reference_values():
    assert brand.contrast_ratio("#ffffff", "#000000") == pytest.approx(21.0)
    assert brand.contrast_ratio("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)
    assert brand.contrast_ratio("#767676", "#ffffff") >= 4.5


def test_contrast_problems_name_the_rule_and_the_ratio():
    problems = brand.contrast_problems("#777777")
    assert problems[0].startswith("White text on the primary colour has a contrast ratio of 4.47:1")
    assert len(problems) == 1


def test_the_default_and_a_dark_primary_pass_the_rule():
    assert brand.contrast_problems(brand.NEUTRAL_PRIMARY) == []
    assert brand.contrast_problems("#0e1426") == []


def _random_valid_palettes(n: int, seed: int = 7):
    rng = random.Random(seed)
    found = 0
    while found < n:
        p = "#%06x" % rng.randrange(0x1000000)
        if not brand.contrast_problems(p):
            found += 1
            yield p


def _solid(value: str) -> str | None:
    return value if re.fullmatch(r"#[0-9a-f]{6}", value) else None


# Fixed Aurora text colours the accent shades sit beside (app.css tokens, as hex).
INK_LIGHT = brand.oklch_to_hex(0.235, 0.045, 310)
INK_DARK = brand.oklch_to_hex(0.955, 0.012, 300)


def test_every_valid_palette_gives_readable_text_in_both_themes():
    """The derived colours, not the customer, decide readability: check the pairs over 1,500 palettes.

    2.24.0: the primary colour is the Aurora brand; every accent pair in both themes must reach 4.5:1
    (text) and the accent against the page 3:1 (the focus ring and current-place marker)."""
    for p in _random_valid_palettes(1500):
        tok = brand.tokens(brand.Branding(primary=p))
        light, dark = tok["light"], tok["dark"]
        pairs = [
            # light theme
            (light["--on-accent"], light["--accent"], 4.5),
            (light["--on-accent"], light["--accent-hover"], 4.5),
            (light["--accent-ink"], brand.LIGHT_SURFACE, 4.5),
            (light["--accent-ink"], brand.LIGHT_BG, 4.5),
            (light["--accent-ink"], light["--accent-tint"], 4.5),
            (light["--accent-ink"], light["--accent-tint-strong"], 4.5),
            (INK_LIGHT, light["--accent-tint"], 4.5),
            (light["--accent"], brand.LIGHT_BG, 3.0),
            # dark theme
            (dark["--on-accent"], dark["--accent"], 4.5),
            (dark["--on-accent"], dark["--accent-hover"], 4.5),
            (dark["--accent-ink"], brand.DARK_SURFACE, 4.5),
            (dark["--accent-ink"], brand.DARK_BG, 4.5),
            (dark["--accent-ink"], brand.DARK_RAIL, 4.5),
            (dark["--accent-ink"], dark["--accent-tint"], 4.5),
            (dark["--accent-ink"], dark["--accent-tint-strong"], 4.5),
            (INK_DARK, dark["--accent-tint"], 4.5),
            (dark["--accent"], brand.DARK_BG, 3.0),
        ]
        for fg, bg, target in pairs:
            assert _solid(fg) and _solid(bg), (fg, bg)
            assert brand.contrast_ratio(fg, bg) >= target - 1e-9, (p, fg, bg, target)


# Issue 880: the secondary text on a selection tint is --ink-2 (app.css), because --muted is too faint on a dark brand's.
INK_2 = (brand.oklch_to_hex(0.38, 0.04, 305), brand.oklch_to_hex(0.86, 0.02, 300))
MUTED = (brand.oklch_to_hex(0.50, 0.03, 300), brand.oklch_to_hex(0.76, 0.03, 300))


def _boundary_palettes():
    """The default, black, and colours just inside the white text rule: greys and the six full hues at every strength."""
    yield from (brand.NEUTRAL_PRIMARY, "#000000", "#0e1426")
    for hue in ((1, 1, 1), (1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0), (0, 1, 1), (1, 0, 1)):
        ramp = ["#" + "".join(f"{v * on:02x}" for on in hue) for v in range(256)]
        allowed = [c for c in ramp if not brand.contrast_problems(c)]
        yield from (allowed[1], allowed[len(allowed) // 2], allowed[-1])


def test_secondary_text_is_readable_on_the_selection_tints_of_every_valid_palette():
    for p in [*_boundary_palettes(), *_random_valid_palettes(1500, seed=880)]:
        assert brand.contrast_problems(p) == []
        tok = brand.tokens(brand.Branding(primary=p))
        for theme, ink_2 in zip(("light", "dark"), INK_2, strict=True):
            for tint in ("--accent-tint", "--accent-tint-strong"):
                assert brand.contrast_ratio(ink_2, tok[theme][tint]) >= 4.5, (p, theme, tint)
    # Why the pair changed: the ordinary muted text misses the target on a black brand's tint.
    assert brand.contrast_ratio(MUTED[0], brand.tokens(brand.Branding(primary="#000000"))["light"]["--accent-tint"]) < 4.5


def test_the_default_brand_gives_the_aurora_accent_from_the_design_spec():
    tok = brand.tokens(brand.DEFAULTS)
    assert tok["light"]["--brand"] == "#6a48b9" == brand.oklch_to_hex(0.50, 0.17, 293)
    assert tok["light"]["--accent"] == "#6a48b9" and tok["dark"]["--accent"] == "#c0b2fa"
    assert tok["light"]["--accent-ink"] == "#563b97" and tok["light"]["--accent-hover"] == "#5d40a3"
    assert tok["light"]["--accent-tint"] == "#edebf9"
    assert tok["light"]["--on-accent"] == "#ffffff" and tok["dark"]["--on-accent"] == "#1c1433"


def test_a_dark_primary_becomes_the_brand():
    tok = brand.tokens(brand.Branding(primary="#0e1426"))
    assert tok["light"]["--brand"] == "#0e1426"
    assert tok["light"]["--accent"] == "#0e1426"
    assert set(tok["light"]) == {"--brand", "--accent", "--accent-hover", "--accent-ink", "--accent-tint",
                                 "--accent-tint-strong", "--on-accent"}  # no font roles any more (3.5.0)


# ------------------------------------------------------------------ stylesheet
DECLARATION = re.compile(r"\s*--[a-z0-9-]+: [^;{}<>\\]+;")


def test_stylesheet_holds_only_custom_properties_in_one_root_block():
    css = brand.stylesheet(brand.Branding(primary="#0e1426"))
    selectors = [line.strip()[:-1].strip() for line in css.splitlines() if line.strip().endswith("{")]
    assert selectors == [":root"]  # light-dark() pairs follow color-scheme, set by app.css
    for line in css.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("/*") or stripped == "}" or stripped.endswith("{"):
            continue
        assert DECLARATION.fullmatch(line), line
    assert "--status" not in css and "--crit" not in css and "--warn" not in css
    assert "--brand: #0e1426;" in css and "--accent: light-dark(#0e1426, " in css
    assert "@font-face" not in css and "--font" not in css  # fonts are fixed by the design system (3.5.0)
    assert "--art-glow" not in css  # the illustration glow stays Aurora violet whatever the brand


def test_stylesheet_never_contains_a_bad_colour_even_if_one_is_stored(db, settings):
    db.add(AppSetting(key="branding", value={"primary": "#000000;} body{background:url(//evil)}", "secondary": "red"}))
    db.commit()
    css = brand.stylesheet(brand.load(db, settings))
    assert "evil" not in css and "red;" not in css
    assert f"--brand: {brand.NEUTRAL_PRIMARY};" in css


def test_stored_fonts_never_reach_the_stylesheet(db, settings):
    db.add(AppSetting(key="branding", value={"primary": "#0e1426", "font_head": "0" * 32 + ".woff2",
                                             "font_body": "comic-sans"}))
    db.commit()
    css = brand.stylesheet(brand.load(db, settings))
    assert "@font-face" not in css and "--font-head" not in css and "--font-body" not in css


# ------------------------------------------------------------------ load
def test_load_defaults_then_saved_value_and_the_product_name_never_changes(db, settings):
    assert brand.load(db, settings) == brand.DEFAULTS
    assert brand.load(db, settings).product_name == "Assizio"
    _save(db, settings)
    loaded = brand.load(db, settings)
    assert loaded.organisation_name == "Acme Ltd" and loaded.product_name == "Assizio"


def test_the_product_name_is_not_a_setting():
    assert "product_name" not in brand.field_names()
    with pytest.raises(AttributeError):
        brand.DEFAULTS.product_name = "Other"  # a read-only property on a frozen dataclass
    assert brand.Branding().product_name == product.DEFAULT_PRODUCT_NAME


def test_app_name_in_the_environment_does_not_rename_the_product(monkeypatch):
    monkeypatch.setenv("APP_NAME", "Contoso Assets")
    assert Settings(database_url="postgresql://u@h/db").app_name == "Assizio"


def test_the_branding_fields_are_only_the_kept_ones():
    assert brand.field_names() == ("organisation_name", "login_message", "primary", "logo_light", "logo_dark", "favicon")


def test_stored_values_for_removed_fields_are_ignored(db, settings):
    db.add(AppSetting(key="branding", value={
        "product_name": "Contoso Assets", "footer_text": "Internal only", "secondary": "#64fffc",
        "tertiary": "#d3ff6b", "font_head": "0" * 32 + ".woff2", "font_body": "bricolage-grotesque",
        "organisation_name": "Org", "primary": "#0e1426", "something_else": {"x": 1},
    }))
    db.commit()
    loaded = brand.load(db, settings)
    assert loaded == brand.Branding(organisation_name="Org", primary="#0e1426")
    assert loaded.product_name == "Assizio"
    assert not hasattr(loaded, "footer_text") and not hasattr(loaded, "font_head")
    # the stylesheet and the pages still render, and saving drops the old keys from the stored JSON
    assert "--brand: #0e1426;" in brand.stylesheet(loaded)
    assert _save(db, settings) == []
    assert set(db.get(AppSetting, "branding").value) == set(brand.field_names())


def test_a_full_pre_3_5_0_stored_value_loads_without_crashing(db, settings):
    db.add(AppSetting(key="branding", value={
        "product_name": "Northwind Register", "organisation_name": "Northwind", "footer_text": "Northwind IT",
        "login_message": "Hi", "primary": "#6a48b9", "secondary": "#ede9fb", "tertiary": "#ddf3f0",
        "font_head": "system", "font_body": "plus-jakarta-sans", "logo_light": None, "logo_dark": None, "favicon": None,
    }))
    db.commit()
    loaded = brand.load(db, settings)
    assert loaded.organisation_name == "Northwind" and loaded.login_message == "Hi"
    assert loaded.product_name == "Assizio"


def test_load_falls_back_per_field_for_bad_stored_values(db, settings):
    db.add(AppSetting(key="branding", value={
        "organisation_name": "Org", "primary": "#0E1426",
        "logo_light": "../../etc/passwd", "logo_dark": "0" * 32 + ".svg", "login_message": 5,
        "favicon": ["not", "a", "name"],
    }))
    db.commit()
    loaded = brand.load(db, settings)
    assert loaded.organisation_name == "Org"
    assert loaded.primary == "#0e1426"
    assert loaded.logo_light is None
    assert loaded.logo_dark is None  # well formed, but no such file
    assert loaded.login_message == "" and loaded.favicon is None


# ------------------------------------------------------------------ uploads
def test_sniffing_goes_by_content_not_name():
    assert brand.sniff(PNG, "logo_light") == "png"
    assert brand.sniff(WEBP, "logo_dark") == "webp"
    assert brand.sniff(SVG, "favicon") == "svg"
    assert brand.sniff(b"\xef\xbb\xbf" + SVG, "logo_light") == "svg"


@pytest.mark.parametrize("data", [
    b"",
    b"GIF89a" + b"\x00" * 20,
    b"<html><body>hi</body></html>",
    b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "x"><svg xmlns="http://www.w3.org/2000/svg"/>',
    b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><!ENTITY a "b"></svg>',
    b'<svg width="1"/>',  # no SVG namespace: browsers will not draw it as an image
    b'<?xml-stylesheet href="//evil/x.css"?><svg xmlns="http://www.w3.org/2000/svg"/>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><unclosed></svg>',
    b"\xff\xfe<\x00s\x00v\x00g\x00",
    WOFF2,  # fonts are no longer accepted anywhere
])
def test_images_that_are_not_png_webp_or_safe_svg_are_refused(data):
    with pytest.raises(brand.BrandingError):
        brand.sniff(data, "logo_light")


def test_size_caps():
    with pytest.raises(brand.BrandingError, match="512 KB"):
        brand.sniff(PNG + b"\x00" * (512 * 1024), "logo_light")
    with pytest.raises(brand.BrandingError, match="128 KB"):
        brand.sniff(PNG + b"\x00" * (128 * 1024), "favicon")
    assert "font_head" not in brand.SIZE_CAPS and "font_head" not in brand.FILE_LABELS


# ------------------------------------------------------------------ apply_form
def test_apply_form_saves_files_privately_and_audits(db, settings):
    errors = _save(db, settings, uploads={"logo_light": PNG, "logo_dark": SVG, "favicon": WEBP})
    assert errors == []
    current = brand.load(db, settings)
    assert current.organisation_name == "Acme Ltd" and current.primary == "#0e1426"
    assert current.logo_light.endswith(".png") and current.logo_dark.endswith(".svg") and current.favicon.endswith(".webp")
    folder = brand.branding_dir(settings)
    for name in current.stored_files():
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
    assert current.favicon_type == "image/webp"
    event = db.query(AuditEvent).filter_by(entity_type="settings").one()
    assert event.summary == "Branding changed" and event.changes["organisation_name"] == [None, "Acme Ltd"]


def test_replacing_and_removing_files_deletes_the_old_ones(db, settings):
    _save(db, settings, uploads={"logo_light": PNG})
    first = brand.load(db, settings).logo_light
    _save(db, settings, uploads={"logo_light": SVG})
    second = brand.load(db, settings).logo_light
    assert second != first and second.endswith(".svg")
    folder = brand.branding_dir(settings)
    assert sorted(p.name for p in folder.iterdir()) == [second]
    _save(db, settings, _form(remove_logo_light="on"))
    assert brand.load(db, settings).logo_light is None
    assert list(folder.iterdir()) == []


def test_unchanged_file_is_kept_when_no_new_file_is_chosen(db, settings):
    _save(db, settings, uploads={"logo_dark": SVG})
    name = brand.load(db, settings).logo_dark
    _save(db, settings, _form(organisation_name="changed"))
    assert brand.load(db, settings).logo_dark == name


def test_errors_write_nothing(db, settings):
    errors = _save(db, settings, _form(primary="#777777", organisation_name="x" * 101),
                   {"logo_light": PNG, "favicon": b"<html>"})
    assert any("contrast ratio of 4.47:1" in e for e in errors)
    assert any("Organisation name must be at most 100" in e for e in errors)
    assert any(e.startswith("Favicon:") for e in errors)
    assert db.get(AppSetting, "branding") is None
    assert not brand.branding_dir(settings).exists()


def test_new_file_and_remove_tick_together_is_refused(db, settings):
    errors = _save(db, settings, _form(remove_logo_dark="on"), {"logo_dark": SVG})
    assert errors == ["Logo for dark backgrounds: choose a new file or tick Remove, not both."]


def test_posted_product_name_fonts_footer_and_colours_are_ignored(db, settings):
    errors = _save(db, settings, _form(product_name="Acme Register", footer_text="Acme internal", secondary="red",
                                       tertiary="nope", font_head="bricolage-grotesque", font_body="uploaded"),
                   {"font_head": WOFF2, "font_body": WOFF2})
    assert errors == []
    loaded = brand.load(db, settings)
    assert loaded.product_name == "Assizio"
    assert set(db.get(AppSetting, "branding").value) == set(brand.field_names())
    assert not brand.branding_dir(settings).exists() or list(brand.branding_dir(settings).iterdir()) == []


def test_font_files_stored_before_3_5_0_are_deleted_on_the_next_prune(db, settings):
    folder = brand.branding_dir(settings, create=True)
    old = "a" * 32 + ".woff2"
    (folder / old).write_bytes(WOFF2)
    assert _save(db, settings) == []
    assert not (folder / old).exists()


@pytest.mark.parametrize("field,value", [
    ("organisation_name", "x" * 101), ("login_message", "x" * 501), ("organisation_name", "bad\nname"),
    ("login_message", "nul\x00"),
])
def test_text_limits(db, settings, field, value):
    assert _save(db, settings, _form(**{field: value})) != []


def test_login_message_keeps_line_breaks(db, settings):
    assert _save(db, settings, _form(login_message="Line one\r\nLine two")) == []
    assert brand.load(db, settings).login_message == "Line one\nLine two"


def test_reset_returns_to_the_assizio_defaults_and_prunes(db, settings):
    _save(db, settings, uploads={"logo_light": PNG})
    brand.reset(db, "admin@example.test")
    db.commit()
    brand.prune_files(db, settings)
    assert brand.load(db, settings) == brand.DEFAULTS
    assert list(brand.branding_dir(settings).iterdir()) == []


# ------------------------------------------------------------------ branding packs are gone
def test_the_branding_pack_code_and_folder_are_gone():
    for name in ("export_pack", "import_pack", "PACK_MAX_BYTES", "PACK_FORMAT", "BUNDLED_FONTS", "FONT_FIELDS"):
        assert not hasattr(brand, name), name
    assert not (Path(__file__).resolve().parent.parent / "branding-packs").exists()


# ------------------------------------------------------------------ routes and render
def test_branding_css_is_public_and_cached_by_version(client, db, settings):
    response = client.get("/branding.css")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert brand.NEUTRAL_PRIMARY in response.text
    _save(db, settings)
    version = brand.load(db, settings).version
    cached = client.get(f"/branding.css?v={version}")
    assert cached.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert "#0e1426" in cached.text


def _assert_sign_in_head(html, css_url):
    doc = document_fromstring(html)
    assert doc.xpath("/html/head/link[@rel='stylesheet'][@href=$url]", url=css_url)
    assert text(one(doc.xpath("/html/head/title"), "sign-in title")) == "Assizio"


def test_sign_in_page_links_the_versioned_stylesheet_and_always_says_assizio(client, db, settings):
    page = client.get("/login")
    _assert_sign_in_head(page.text, f"/branding.css?v={brand.DEFAULTS.version}")
    _save(db, settings)
    page = client.get("/login")
    _assert_sign_in_head(page.text, brand.load(db, settings).css_url)
    assert "Sign in to Assizio" in page.text
    assert "Use your Acme account." in page.text


def test_error_pages_render_with_branding(admin_client):
    response = admin_client.get("/no-such-page")
    assert response.status_code == 404
    assert "/branding.css?v=" in response.text


def test_branding_files_are_served_with_safe_headers(client, db, settings):
    _save(db, settings, uploads={"logo_light": PNG, "logo_dark": SVG_SCRIPT})
    current = brand.load(db, settings)
    png = client.get(current.logo_light_url)
    assert png.status_code == 200 and png.content == PNG
    assert png.headers["content-type"] == "image/png"
    assert png.headers["x-content-type-options"] == "nosniff"
    assert png.headers["cache-control"] == "public, max-age=31536000, immutable"
    svg = client.get(current.logo_dark_url)
    assert svg.headers["content-type"].startswith("image/svg+xml")
    assert svg.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"


def test_branding_file_route_refuses_unknown_unreferenced_and_malformed_names(client, db, settings):
    _save(db, settings, uploads={"logo_light": PNG})
    folder = brand.branding_dir(settings)
    orphan = "f" * 32 + ".png"
    (folder / orphan).write_bytes(PNG)  # a valid-looking file the branding does not use
    secret = folder.parent / "secret.txt"
    secret.write_text("x")
    for path in (
        f"/branding/files/{orphan}", "/branding/files/" + "0" * 32 + ".png", "/branding/files/x.png",
        "/branding/files/..%2Fsecret.txt", "/branding/files/%2e%2e%2fsecret.txt", "/branding/files/" + "A" * 32 + ".png",
    ):
        assert client.get(path).status_code == 404, path


def test_symlinked_file_in_the_branding_folder_is_not_served(client, db, settings, tmp_path):
    _save(db, settings, uploads={"logo_light": PNG})
    name = brand.load(db, settings).logo_light
    path = brand.branding_dir(settings) / name
    path.unlink()
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    os.symlink(outside, path)
    assert client.get(f"/branding/files/{name}").status_code == 404


# ------------------------------------------------------------------ deps.form_files
class _FakeRequest:
    def __init__(self, data):
        self._data = data

    async def form(self):
        return self._data


def test_form_files_reads_uploads_capped_and_drops_text_and_empty_inputs():
    import asyncio

    from starlette.datastructures import FormData, UploadFile

    from app.deps import MAX_FORM_FILE_BYTES, form_files

    big = b"x" * (MAX_FORM_FILE_BYTES + 100)
    data = FormData([
        ("organisation_name", "text"),
        ("logo_light", UploadFile(file=io.BytesIO(PNG), filename="a.svg")),
        ("logo_light", UploadFile(file=io.BytesIO(SVG), filename="second.svg")),
        ("favicon", UploadFile(file=io.BytesIO(b""), filename="")),
        ("pack", UploadFile(file=io.BytesIO(big), filename="big.zip")),
    ])
    files = asyncio.run(form_files(_FakeRequest(data)))
    assert set(files) == {"logo_light", "pack"}
    assert files["logo_light"] == PNG  # first file kept
    assert len(files["pack"]) == MAX_FORM_FILE_BYTES + 1  # enough to know it is over the limit


# ------------------------------------------------------------------ old stored values never reach the product surface (3.5.0, #417)
OLD_STORED = {
    "product_name": "Northwind Register", "organisation_name": "Northwind", "footer_text": "Northwind IT only",
    "login_message": "Hello", "primary": "#0e1426", "secondary": "#64fffc", "tertiary": "#d3ff6b",
    "font_head": "bricolage-grotesque", "font_body": "system",
}


def test_old_stored_names_and_footers_do_not_reach_sign_in_app_pages_or_the_stylesheet(client, admin_client, db):
    db.add(AppSetting(key="branding", value=dict(OLD_STORED)))
    db.commit()
    for page in (client.get("/login").text, admin_client.get("/").text, admin_client.get("/admin/branding").text):
        assert "Northwind Register" not in page and "Northwind IT only" not in page
    login = client.get("/login").text
    assert text(one(document_fromstring(login).xpath("/html/head/title"), "sign-in title")) == "Assizio"
    assert "Sign in to Assizio" in login and "Hello" in login
    css = client.get("/branding.css").text
    assert "#64fffc" not in css and "#d3ff6b" not in css and "--font" not in css and "--brand: #0e1426;" in css


def test_old_stored_values_do_not_reach_the_pdf_and_html_report_or_the_emails(db, settings, make_asset):
    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("Report PDF/HTML export requires Assizio Intelligence")
    from datetime import datetime

    from app.platform.services import mail
    from ee.intelligence.reporting.services.report_engine import run, viewer_for
    from app.reporting.services.report_export import logo_data_url, to_html
    from app.templating import build_templates

    db.add(AppSetting(key="branding", value=dict(OLD_STORED)))
    db.commit()
    loaded = brand.load(db, settings)
    make_asset(name="Laptop")
    result = run(db, viewer_for(db, _admin(db)), "assets", {"columns": ["name"], "sort": {"path": "name"}})
    html = to_html(build_templates("Assizio"), result=result, title="Assets", branding=loaded,
                   logo=logo_data_url(settings, loaded), generated=datetime(2026, 12, 7, 12, 0), viewer_name="Ann",
                   for_pdf=True)
    assert "Assets &middot; Assizio" in html and "Northwind IT only" not in html and "Northwind Register" not in html
    assert 'alt="Assizio"' in html and "data:image/png;base64," in html  # the lockup, since no logo is uploaded
    message = mail.build_message(db, "test", "ann@example.org", {}, loaded)
    assert "Northwind Register" not in message.html and "Northwind IT only" not in message.html
    assert "Test email from Assizio" == message.subject and message.product_logo
    assert 'alt="Assizio"' in message.html and "Northwind" in message.html  # the organisation's name heads the email


def test_the_command_line_and_installer_say_assizio():
    from app import cli

    root = Path(__file__).resolve().parent.parent
    assert cli.build_parser().description == "Assizio command line."
    assert "Assizio installer" in (root / "install.sh").read_text(encoding="utf-8")
    assert "Assizio" in (root / "docs" / "DEPLOY.md").read_text(encoding="utf-8").splitlines()[0]


# ------------------------------------------------------------------ #139: a grace period for replaced files
def test_a_replaced_file_is_kept_for_the_grace_period_then_deleted(db, settings):
    from datetime import datetime, timedelta, timezone

    _save(db, settings, uploads={"logo_light": PNG})
    first = brand.load(db, settings).logo_light
    _save(db, settings, uploads={"logo_light": SVG})
    second = brand.load(db, settings).logo_light
    folder = brand.branding_dir(settings)
    assert (folder / first).is_file() and (folder / second).is_file()  # a page opened before the save still loads it
    assert first in brand._read_retired(folder)
    now = datetime.now(timezone.utc)
    assert brand.prune_files(db, settings, now=now + brand.PRUNE_GRACE - timedelta(minutes=1)) == 0
    assert (folder / first).is_file()
    assert brand.prune_files(db, settings, now=now + brand.PRUNE_GRACE + timedelta(minutes=1)) == 1
    assert sorted(p.name for p in folder.iterdir()) == [second]  # and the record of retired files is gone with it
    assert brand.PRUNE_GRACE == timedelta(hours=1)


def test_a_damaged_record_of_retired_files_only_restarts_the_grace(db, settings):
    _save(db, settings, uploads={"logo_light": PNG})
    first = brand.load(db, settings).logo_light
    folder = brand.branding_dir(settings)
    _save(db, settings, _form(remove_logo_light="on"))
    (folder / brand.RETIRED_FILE).write_text("not json", encoding="utf-8")
    assert brand.prune_files(db, settings) == 0 and (folder / first).is_file()
    assert first in brand._read_retired(folder)
