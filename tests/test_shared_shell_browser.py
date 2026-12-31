"""Keyboard, print and no-script checks of the shared shell in a real browser (3.19.1).

The phone and tablet drawers (#858, #883), one Escape per layer (#872), the command palette's Tab and Close (#887),
Share and export without script (#873), scrolling tables (#862, #863, #882), import errors (#865), the printed ISO 27001
register (#870) and the edges of password and telephone fields (#871).
"""
from __future__ import annotations

import datetime as dt
from itertools import product

import pytest

from app.models import Integration, IntegrationRun, SourceRecord, utcnow
from tests.test_branding_admin import _form
from tests.test_bulk_bar_browser import _route_client, browser  # noqa: F401

BASE = "http://testserver"
THEMES = ("light", "dark")
DENSITIES = ("comfortable", "compact")
LOOKS = list(product(THEMES, DENSITIES))

FOCUS = """() => {
  const el = document.activeElement, box = el.getBoundingClientRect();
  return {
    tag: el.tagName.toLowerCase(),
    inNav: !!el.closest('#sidebar'),
    onScreen: box.right > 0 && box.left < innerWidth && box.width > 0,
    inPalette: !!el.closest('#palette'),
    name: (el.getAttribute('aria-label') || el.textContent || el.id || '').replace(/\\s+/g, ' ').trim().slice(0, 60),
  };
}"""

# Every colour goes through a canvas, so oklch() and color-mix() come back as plain RGB.
CONTRAST = """(selector) => {
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 1;
  const ctx = canvas.getContext('2d', {willReadFrequently: true});
  const rgb = colour => {
    ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = colour; ctx.fillRect(0, 0, 1, 1);
    return Array.from(ctx.getImageData(0, 0, 1, 1).data);
  };
  const light = ([r, g, b]) => {
    const [x, y, z] = [r, g, b].map(v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * x + 0.7152 * y + 0.0722 * z;
  };
  const ratio = (a, b) => { const [hi, lo] = [light(rgb(a)), light(rgb(b))].sort((p, q) => q - p); return (hi + 0.05) / (lo + 0.05); };
  const behind = el => {
    for (let node = el.parentElement; node; node = node.parentElement) {
      const colour = getComputedStyle(node).backgroundColor;
      if (rgb(colour)[3] === 255) return colour;
    }
    return 'white';
  };
  const el = document.querySelector(selector), cs = getComputedStyle(el), page = behind(el);
  return {
    edgeInside: ratio(cs.borderTopColor, cs.backgroundColor), edgeOutside: ratio(cs.borderTopColor, page),
    ring: ratio(cs.outlineColor, page), ringStyle: cs.outlineStyle, ringWidth: parseFloat(cs.outlineWidth),
    ringOffset: parseFloat(cs.outlineOffset), height: el.getBoundingClientRect().height, border: cs.borderTopColor,
  };
}"""


@pytest.fixture
def open_page(browser, admin_client):  # noqa: F811
    """Open a path at a width, theme and density, signed in as the bootstrap admin. Fails on a script error."""
    contexts, errors = [], []

    def _open(path, width=1440, height=900, theme="light", density="comfortable", script=True, client=admin_client,
              motion="reduce"):
        context = browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme,
                                      reduced_motion=motion, java_script_enabled=script)
        contexts.append(context)
        if density == "compact" and script:
            context.add_init_script("try { localStorage.setItem('density-choice', 'compact'); } catch (e) {}")
        _route_client(context, client)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(BASE + path, wait_until="load")
        return page

    yield _open
    for context in contexts:
        context.close()
    assert not errors, errors


def _focus(page):
    return page.evaluate(FOCUS)


def _palette_open(page):
    return page.evaluate("document.getElementById('palette').open")


def _no_page_overflow(page):
    return page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")


# ------------------------------------------------------------------ #858 the drawers
@pytest.mark.parametrize("density", DENSITIES)
@pytest.mark.parametrize("path", ["/assets", "/admin/users"])
def test_a_closed_phone_drawer_never_takes_focus_and_an_open_one_keeps_it(open_page, path, density):
    page = open_page(path, width=390, height=844, density=density)
    assert page.evaluate("document.getElementById('sidebar').inert")
    for key in ("Tab", "Shift+Tab"):
        page.evaluate("document.activeElement.blur()")
        for _ in range(25):
            page.keyboard.press(key)
            assert not _focus(page)["inNav"], _focus(page)

    more = page.locator(".phonebar [data-nav-toggle]")
    for _ in range(2):  # it opens again after it was closed
        more.focus()
        page.keyboard.press("Enter")
        assert page.evaluate("document.body.getAttribute('data-nav')") == "open"
        assert more.get_attribute("aria-expanded") == "true"
        assert page.evaluate("['.main-col', '.phonebar', '.skip-link'].every(s => document.querySelector(s).inert)")
        seen = set()
        for key in ["Tab"] * 45 + ["Shift+Tab"] * 45:
            page.keyboard.press(key)
            here = _focus(page)
            assert here["inNav"] and here["onScreen"], here
            seen.add(here["name"])
        assert len(seen) > 5
        page.keyboard.press("Escape")
        assert page.evaluate("!document.body.hasAttribute('data-nav')")
        assert page.evaluate("document.activeElement.matches('.phonebar [data-nav-toggle]')")
        assert page.evaluate("!document.querySelector('.main-col').inert && !document.querySelector('.phonebar').inert")


@pytest.mark.parametrize("path", ["/assets", "/admin/users"])
def test_the_tablet_panel_is_inert_until_it_opens_and_widening_the_window_frees_everything(open_page, path):
    page = open_page(path, width=768)
    panel = page.locator(".panel-nav, .settings-nav")
    assert panel.evaluate("el => el.inert") and not page.evaluate("document.getElementById('sidebar').inert")
    page.locator(".menu-btn").focus()
    page.keyboard.press("Enter")
    assert not panel.evaluate("el => el.inert") and _focus(page)["inNav"]
    for _ in range(45):
        page.keyboard.press("Tab")
        assert _focus(page)["inNav"]
    page.keyboard.press("Escape")
    assert page.evaluate("document.activeElement.matches('.menu-btn')")

    page.keyboard.press("Enter")
    page.set_viewport_size({"width": 1440, "height": 900})
    page.wait_for_timeout(100)
    assert page.evaluate("!document.body.hasAttribute('data-nav') && !document.querySelector('[inert]')")
    assert panel.is_visible()
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(100)
    assert page.evaluate("document.getElementById('sidebar').inert")


def test_focus_returns_to_the_control_in_view_when_the_width_changed(open_page):
    page = open_page("/assets", width=390, height=844)
    page.locator(".phonebar [data-nav-toggle]").click()
    page.set_viewport_size({"width": 768, "height": 900})
    page.wait_for_timeout(100)
    page.keyboard.press("Escape")
    assert page.evaluate("document.activeElement.matches('.menu-btn')")


def test_without_script_the_navigation_is_in_the_page(open_page):
    page = open_page("/assets", width=390, height=844, script=False)
    assert page.locator(".panel-nav").is_visible() and page.locator("[inert]").count() == 0


# ------------------------------------------------------------------ #883 the brand
BRANDS = """() => ['.rail > .shell-brand', '.panel-nav .shell-lockup'].filter(s => {
  const el = document.querySelector(s);
  return el && el.checkVisibility({visibilityProperty: true, opacityProperty: true}) && el.getBoundingClientRect().width > 0;
})"""


@pytest.mark.parametrize("theme,density", LOOKS)
def test_a_tablet_shows_one_brand_with_the_panel_closed_or_open(open_page, theme, density):
    page = open_page("/assets", width=768, theme=theme, density=density)
    mark, lockup = ".rail > .shell-brand", ".panel-nav .shell-lockup"
    assert page.evaluate(BRANDS) == [mark]
    page.locator(".menu-btn").click()
    page.wait_for_timeout(400)
    assert page.evaluate(BRANDS) == [lockup]
    page.keyboard.press("Escape")
    page.wait_for_timeout(400)
    assert page.evaluate(BRANDS) == [mark]
    page.set_viewport_size({"width": 1440, "height": 900})
    page.wait_for_timeout(400)
    assert page.evaluate(BRANDS) == [lockup]
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(400)
    assert page.evaluate(BRANDS) == []


def test_a_tablet_shows_the_organisation_logo_once(open_page, admin_client):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="160" height="40" viewBox="0 0 160 40"><path d="M0 0h160v40H0z"/></svg>'
    saved = admin_client.post("/admin/branding", data=_form(csrf_token=admin_client.csrf_token),
                              files={"logo_light": ("logo.svg", svg, "image/svg+xml")})
    assert saved.status_code == 303, saved.text[-600:]
    page = open_page("/assets", width=768)
    logos = """() => Array.from(document.querySelectorAll('#sidebar .brand__logo')).filter(
      e => e.checkVisibility({visibilityProperty: true, opacityProperty: true})).map(e => [
        e.closest('.rail') ? 'rail' : 'panel', e.getBoundingClientRect().left >= 0 &&
        e.getBoundingClientRect().right <= e.closest('nav').getBoundingClientRect().right])"""
    assert page.evaluate(logos) == [["rail", True]]
    page.locator(".menu-btn").click()
    page.wait_for_timeout(400)
    assert page.evaluate(logos) == [["panel", True]]


# ------------------------------------------------------------------ #872 one Escape, one layer
def test_escape_closes_the_palette_and_then_notifications(open_page):
    page = open_page("/assets")
    page.locator("[data-notif-toggle]").focus()
    page.keyboard.press("Enter")
    panel = page.locator("[data-notif-panel]")
    assert panel.is_visible()
    page.keyboard.press("Control+k")
    assert _palette_open(page)
    page.keyboard.press("Escape")
    assert not _palette_open(page) and panel.is_visible()
    assert page.evaluate("document.activeElement.matches('[data-notif-toggle]')")
    # A click on the palette's backdrop closes the palette alone as well.
    page.keyboard.press("Control+k")
    page.mouse.click(5, 5)
    assert not _palette_open(page) and panel.is_visible()
    page.keyboard.press("Escape")
    assert not panel.is_visible()
    assert page.evaluate("document.activeElement.matches('[data-notif-toggle]')")


def test_escape_closes_the_palette_and_then_the_drawer_or_the_menu(open_page):
    page = open_page("/assets", width=390, height=844)
    page.locator(".phonebar [data-nav-toggle]").click()
    page.keyboard.press("Control+k")
    page.keyboard.press("Escape")
    assert not _palette_open(page) and page.evaluate("document.body.getAttribute('data-nav')") == "open"
    assert _focus(page)["inNav"]
    # A menu inside the drawer is a layer of its own.
    page.locator("#sidebar .account-menu > summary").focus()
    page.keyboard.press("Enter")
    page.keyboard.press("Escape")
    assert page.evaluate("!document.querySelector('#sidebar .account-menu').open && document.body.dataset.nav === 'open'")
    page.keyboard.press("Escape")
    assert page.evaluate("!document.body.hasAttribute('data-nav')")


# ------------------------------------------------------------------ #887 the command palette
@pytest.mark.parametrize("theme,density", LOOKS)
def test_the_phone_palette_has_a_close_button_and_keeps_tab(open_page, theme, density):
    page = open_page("/assets", width=390, height=844, theme=theme, density=density)
    opener = page.locator("[data-palette-open]")
    opener.focus()
    page.keyboard.press("Enter")
    close = page.get_by_role("button", name="Close", exact=True)
    assert close.is_visible()
    box = close.bounding_box()
    assert box["width"] >= 44 and box["height"] >= 44 and box["x"] + box["width"] <= 390
    for text in ("", "zzzz nothing has this name"):
        page.locator("[data-palette-input]").fill(text)
        for key in ("Tab", "Shift+Tab"):
            for expected in ("button", "input", "button", "input"):
                page.keyboard.press(key)
                here = _focus(page)
                assert here["inPalette"] and here["tag"] == expected, (key, here)
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    assert not _palette_open(page) and page.evaluate("document.activeElement.matches('[data-palette-open]')")
    page.keyboard.press("Enter")
    page.mouse.click(195, 840)
    assert not _palette_open(page) and page.evaluate("document.activeElement.matches('[data-palette-open]')")


def test_the_wide_palette_keeps_tab_in_its_field_and_arrows_still_choose(open_page):
    page = open_page("/assets")
    page.locator("[data-palette-open]").focus()
    page.keyboard.press("Enter")
    assert not page.locator("[data-palette-close]").is_visible()
    for key in ("Tab", "Shift+Tab"):
        page.keyboard.press(key)
        assert page.evaluate("document.activeElement.matches('[data-palette-input]')")
    before = page.locator("[data-palette-input]").get_attribute("aria-activedescendant")
    page.keyboard.press("ArrowDown")
    assert page.locator("[data-palette-input]").get_attribute("aria-activedescendant") != before


def test_the_palette_gives_focus_back_to_the_button_of_a_popover_it_closed(open_page, make_asset):
    make_asset(name="Laptop")
    page = open_page("/assets")
    trigger = page.locator("[data-filter-popover] .control-trigger")
    trigger.click()
    page.keyboard.press("Tab")
    page.keyboard.press("Control+k")
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)  # the dialog's close event, which puts this focus back, arrives in a task of its own
    assert page.evaluate("document.activeElement.matches('[data-filter-popover] .control-trigger')")


# ------------------------------------------------------------------ #873 Share and export
def test_share_and_export_needs_a_working_action_without_script(open_page, make_asset, modules_on):
    make_asset(name="Laptop")
    share = ".qry-share"
    for path, exports in (("/moves?q=x", False), ("/assets", True)):
        plain = open_page(path, script=False)
        assert plain.locator(share).count() == 1
        assert plain.locator(share).is_visible() is exports, path
        if exports:
            plain.locator(f"{share} > summary").click()
            assert plain.locator(f"{share} .menu__list a").first.is_visible()
        page = open_page(path)
        assert page.locator(share).is_visible(), path
        page.locator(f"{share} > summary").click()
        assert page.get_by_role("button", name="Copy link to this view").is_visible()


# ------------------------------------------------------------------ #882 tables that scroll
TABLES = """() => {
  const main = document.querySelector('main .content');
  const build = (kind, wide, title) => {
    const card = document.createElement('section'); card.className = 'card';
    const h = document.createElement('h2'); h.textContent = title; card.append(h);
    const wrap = document.createElement('div'); wrap.className = 'table-wrap'; wrap.id = title;
    const table = document.createElement('table'); if (kind) table.className = kind;
    const head = table.createTHead().insertRow(), row = table.createTBody().insertRow();
    for (let i = 0; i < (wide ? 14 : 2); i++) {
      const th = document.createElement('th'); th.scope = 'col'; th.textContent = 'Heading' + i; head.append(th);
      row.insertCell().textContent = wide ? 'LongUnbrokenValue' + i : 'ok';
    }
    wrap.append(table); card.append(wrap); main.prepend(card);
  };
  build('', true, 'plain-wide'); build('', false, 'plain-fits');
  build('list', true, 'list-wide'); build('list', false, 'list-fits');
}"""


@pytest.mark.parametrize("width", [768, 1440])
def test_a_plain_table_that_overflows_is_one_named_keyboard_stop(browser, admin_client, width):  # noqa: F811
    context = browser.new_context(viewport={"width": width, "height": 900}, reduced_motion="reduce")
    try:
        _route_client(context, admin_client)
        page = context.new_page()
        # The tables join the page while it is parsed, before the deferred script reads them.
        page.add_init_script(f"document.addEventListener('readystatechange', () => {{"
                             f" if (document.readyState === 'interactive') ({TABLES})(); }});")
        page.goto(BASE + "/account", wait_until="load")
        page.wait_for_timeout(200)
        state = "id => { const w = document.getElementById(id); return [w.getAttribute('tabindex'), w.getAttribute('role'), w.getAttribute('aria-label')]; }"
        for name in ("plain-wide", "list-wide"):
            assert page.evaluate(state, name) == ["0", "region", name]
        for name in ("plain-fits", "list-fits"):
            assert page.evaluate(state, name) == [None, None, None]
        assert page.evaluate("!document.querySelector('#plain-wide .is-pinned') && !!document.querySelector('#list-wide .is-pinned')")
        page.locator("#plain-wide").focus()
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(200)
        assert page.evaluate("document.getElementById('plain-wide').scrollLeft") > 0
        assert _no_page_overflow(page)
        # A longer value after loading makes the box a stop, and taking it away ends that.
        page.evaluate("document.querySelector('#plain-fits td').textContent = 'x'.repeat(600)")
        page.wait_for_timeout(200)
        assert page.evaluate(state, "plain-fits")[0] == "0"
        page.evaluate("document.querySelector('#plain-fits td').textContent = 'ok'")
        page.wait_for_timeout(200)
        assert page.evaluate(state, "plain-fits") == [None, None, None]
    finally:
        context.close()


# ------------------------------------------------------------------ #862 and #863 phone labels
LABELS = """() => Array.from(document.querySelector('[data-checked]').rows).slice(1, 2).flatMap(r => Array.from(r.cells).map(c => [
  c.getAttribute('data-label'), getComputedStyle(c, '::before').content]))"""


@pytest.fixture
def missing_devices(db, make_asset):
    now = utcnow()
    for kind in ("vcenter", "configmgr", "azure"):
        integration = Integration(kind=kind, enabled=True, settings={})
        db.add(integration)
        db.flush()
        db.add(IntegrationRun(integration_id=integration.id, status="ok", started_at=now - dt.timedelta(hours=1),
                              finished_at=now - dt.timedelta(minutes=50)))
        asset = make_asset(name=f"{kind} machine with-a-long-unbroken-name-" + "x" * 60, category="virtual",
                           lifecycle_stage="in_use")
        seen = now - dt.timedelta(days=40)
        db.add(SourceRecord(source=kind, external_id=f"{kind}:1", asset_id=asset.id, last_seen=seen, synced_at=seen))
    db.commit()
    return asset


def test_seen_by_labels_every_value_on_a_phone(open_page, missing_devices, db):
    missing_devices.name = "Print server"
    db.commit()
    page = open_page(f"/assets/{missing_devices.id}?tab=discovery", width=390, height=844)
    page.evaluate("""() => { const h = Array.from(document.querySelectorAll('main h2')).find(h => h.textContent.trim() === 'Seen by');
      h.closest('.card').querySelector('.table-wrap > table').setAttribute('data-checked', ''); }""")
    cells = page.evaluate(LABELS)
    assert [label for label, _ in cells] == ["Tool", "Status", "Last listed by a sync", "Last activity the tool reported",
                                             "Counts as seen for"]
    assert all(shown == f'"{label}"' for label, shown in cells[1:])
    assert _no_page_overflow(page)


# ------------------------------------------------------------------ #865 import errors
@pytest.mark.parametrize("content", [b"name,name\n1,2\n", b"asset_tag,name,category\nZZ-999999,One,hardware\n,,nowhere\n"])
def test_import_errors_take_focus_once(open_page, content):
    page = open_page("/import/assets")
    page.set_input_files("#file", {"name": "assets.csv", "mimeType": "text/csv", "buffer": content})
    page.get_by_role("button", name="Check file").click()
    page.wait_for_load_state("load")
    assert page.locator("#form-errors").count() == 1
    assert page.evaluate("document.activeElement.id") == "form-errors"
    assert page.locator("#form-errors").get_attribute("role") == "alert"


# ------------------------------------------------------------------ #870 the printed register
def test_the_register_prints_without_its_list_controls(open_page, make_asset):
    make_asset(name="Payroll laptop")
    make_asset(name="Finance laptop")
    for path, filtered in (("/export/register", False), ("/export/register?q=Payroll", True)):
        page = open_page(path)
        controls = ".register-controls :is(.qry-views, .qry-search, .qry-share, .qry-ribbon)"
        shown = "s => Array.from(document.querySelectorAll(s)).filter(e => e.getClientRects().length).length"
        assert page.evaluate(shown, controls) == 4
        assert page.evaluate(shown, ".register-filtered") == 0
        page.emulate_media(media="print")
        assert page.evaluate(shown, controls) == 0
        assert page.evaluate(shown, "h1") == 1
        assert page.evaluate(shown, ".register-filtered") == int(filtered)
        body = page.locator("main").inner_text()
        assert "Generated " in body and "listed." in body and "Payroll laptop" in body
        assert ("Finance laptop" in body) is not filtered
        if filtered:
            assert "Filtered to items matching the search “Payroll”." in body
        page.emulate_media(media="screen")
        assert page.evaluate(shown, controls) == 4


# ------------------------------------------------------------------ #871 password and telephone fields
@pytest.mark.parametrize("theme,density", LOOKS)
def test_password_and_telephone_fields_meet_three_to_one(open_page, theme, density):
    page = open_page("/admin/users/new", theme=theme, density=density)
    page.evaluate("""() => { const form = document.querySelector('main form');
      for (const type of ['text', 'password', 'tel']) { const i = document.createElement('input'); i.type = type; i.id = 'probe-' + type;
        i.setAttribute('autocomplete', 'off'); form.prepend(i); } }""")
    plain = page.evaluate(CONTRAST, "#probe-text")
    for kind in ("password", "tel"):
        rest = page.evaluate(CONTRAST, f"#probe-{kind}")
        assert rest["edgeInside"] >= 3 and rest["edgeOutside"] >= 3, (kind, rest)
        assert (rest["border"], rest["height"]) == (plain["border"], plain["height"])
        page.locator("#probe-text").focus()
        page.keyboard.press("Shift+Tab" if kind == "password" else "Tab")
        page.locator(f"#probe-{kind}").focus()
        page.wait_for_timeout(200)
        ring = page.evaluate(CONTRAST, f"#probe-{kind}")
        assert (ring["ringStyle"], ring["ringWidth"], ring["ringOffset"]) == ("solid", 2, 2)
        assert ring["ring"] >= 3, (kind, ring)
        page.keyboard.type("0123")
        assert page.locator(f"#probe-{kind}").input_value() == "0123"
    assert page.locator("#probe-password").get_attribute("type") == "password"
