"""Targets, contrast, motion and headings of the shared components, measured in a real browser (3.19.1).

Click targets (#859, #860, #866, #874 to #878), contrast (#867, #868, #879, #880, #884), reduced motion (#869, #881) and
sentence case (#884, #885, #886).

Core's tests. Those that need ee/ are in ee/tests/test_shared_targets_browser.py.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote

import pytest

from app.models import Comment, User, utcnow
from tests.test_branding_admin import _form  # noqa: F401
from tests.test_bulk_bar_browser import seeded_lists  # noqa: F401
from tests.test_shared_shell_browser import DENSITIES, LOOKS, THEMES, _no_page_overflow, open_page  # noqa: F401
from tests.test_bulk_bar_browser import browser  # noqa: F401  (fixtures)


# The name, size and edges of every visible match.
BOXES = """selector => Array.from(document.querySelectorAll(selector)).filter(e => e.checkVisibility({visibilityProperty: true}) &&
  e.getBoundingClientRect().width > 0).map(e => { const b = e.getBoundingClientRect();
    return {name: (e.getAttribute('aria-label') || e.textContent).replace(/\\s+/g, ' ').trim().slice(0, 50),
            w: Math.round(b.width * 100) / 100, h: Math.round(b.height * 100) / 100,
            x: b.x, y: b.y, right: b.right, bottom: b.bottom}; })"""


# The contrast of an element's text (or a named property) on what is painted behind it, with every opacity applied.
CONTRAST = """([selector, property, pseudo]) => {
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 1;
  const ctx = canvas.getContext('2d', {willReadFrequently: true});
  const paint = colours => { ctx.clearRect(0, 0, 1, 1);
    for (const [colour, alpha] of colours) { ctx.globalAlpha = alpha; ctx.fillStyle = colour; ctx.fillRect(0, 0, 1, 1); }
    return Array.from(ctx.getImageData(0, 0, 1, 1).data).slice(0, 3); };
  const light = rgb => { const [r, g, b] = rgb.map(v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  return Array.from(document.querySelectorAll(selector)).filter(e => e.getClientRects().length).map(el => {
    const layers = []; let faded = 1;
    for (let node = el; node; node = node.parentElement) {
      const cs = getComputedStyle(node);
      if (!(node === el && property !== 'color')) layers.unshift([cs.backgroundColor, 1]);
      faded *= parseFloat(cs.opacity);
    }
    layers.unshift(['white', 1]);
    const back = paint(layers), front = paint([...layers, [getComputedStyle(el, pseudo || null)[property], 1]]);
    // A faded group is blended with the page behind it, so both of its colours move towards that page.
    const page = paint([['white', 1], [getComputedStyle(document.body).backgroundColor, 1]]);
    const seen = c => c.map((v, i) => v * faded + page[i] * (1 - faded));
    const [hi, lo] = [light(seen(front)), light(seen(back))].sort((p, q) => q - p);
    return Math.round((hi + 0.05) / (lo + 0.05) * 100) / 100;
  });
}"""


CASE = """selector => Array.from(document.querySelectorAll(selector)).map(e => { const cs = getComputedStyle(e);
  return [e.textContent.trim(), cs.textTransform, cs.letterSpacing]; })"""


def _boxes(page, selector, at_least=1):
    found = page.evaluate(BOXES, selector)
    assert len(found) >= at_least, selector
    return found


def _targets(page, selector, size, at_least=1):
    found = _boxes(page, selector, at_least)
    small = [b for b in found if b["w"] < size or b["h"] < size]
    assert not small, small
    return found


def _apart(boxes):
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            across = min(a["right"], b["right"]) - max(a["x"], b["x"])
            down = min(a["bottom"], b["bottom"]) - max(a["y"], b["y"])
            assert across <= 0.01 or down <= 0.01, (a, b)


def _contrast(page, selector, target, prop="color", pseudo=""):
    found = page.evaluate(CONTRAST, [selector, prop, pseudo])
    assert found and min(found) >= target, (selector, found)


# ------------------------------------------------------------------ #874 the phone drawer
@pytest.mark.parametrize("density", DENSITIES)
@pytest.mark.parametrize("path", ["/assets", "/admin/users"])
def test_phone_drawer_links_are_44_px_and_the_desktop_rows_are_unchanged(open_page, path, density):  # noqa: F811
    page = open_page(path, width=390, height=844, density=density)
    page.locator(".phonebar [data-nav-toggle]").click()
    page.wait_for_timeout(400)
    links = _targets(page, ".panel-nav .panel-item, .settings-nav .panel-item, .settings-nav__back, .rail__item", 44, 8)
    _apart(links)
    assert _no_page_overflow(page)
    wide = open_page(path, density=density)
    rows = {b["h"] for b in _boxes(wide, ".settings-nav .panel-item, .panel-nav__list > li > .panel-item")}
    assert rows == {34 if density == "comfortable" else 29}  # --menu-row, or the text and its padding when taller


# ------------------------------------------------------------------ #860 the Suppliers portfolio menu
@pytest.mark.parametrize("density", DENSITIES)
@pytest.mark.parametrize("height", [480, 844])
def test_the_portfolio_menu_keeps_apply_above_the_phone_bar(open_page, density, height):  # noqa: F811
    page = open_page("/suppliers", width=390, height=height, density=density)
    page.locator(".sup-scope > summary").click()
    menu = page.locator(".sup-scope__menu")
    bar = page.locator(".phonebar").bounding_box()["y"]
    assert float(menu.evaluate("e => getComputedStyle(e).maxHeight").removesuffix("px")) == height - 64 - 72
    assert menu.evaluate("e => getComputedStyle(e).overflowY") == "auto"
    apply = page.get_by_role("button", name="Apply", exact=True).and_(page.locator(".sup-scope__actions .btn"))
    for _ in range(30):  # by keyboard
        page.keyboard.press("Tab")
        if apply.evaluate("e => e === document.activeElement"):
            break
    box = apply.bounding_box()
    assert box["y"] >= 0 and box["y"] + box["height"] <= bar, (box, bar)
    # By touch: the end of the page leaves the whole menu clear of the bar.
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    end = menu.bounding_box()
    assert end["y"] + end["height"] <= bar, (end, bar)
    assert _no_page_overflow(page)
    wide = open_page("/suppliers", density=density)
    wide.locator(".sup-scope > summary").click()
    assert wide.locator(".sup-scope__menu").evaluate("e => getComputedStyle(e).maxHeight") == "none"


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("primary", ["", "#000000", "#767676"])
def test_every_estate_slice_has_a_visible_edge(open_page, admin_client, make_asset, theme, primary):  # noqa: F811
    if primary:
        saved = admin_client.post("/admin/branding", data=_form(csrf_token=admin_client.csrf_token, primary=primary))
        assert saved.status_code == 303, saved.text[-600:]
    for i, category in enumerate(["hardware", "software", "virtual", "information", "facility"]):
        for _ in range(5 - i):
            make_asset(name=f"{category} item", category=category)
    page = open_page("/export/register", theme=theme)
    assert page.locator(".estate__bar rect").count() == page.locator(".estate__legend li").count() == 4
    _contrast(page, ".estate__bar rect", 3, "stroke")
    _contrast(page, ".estate__legend li i", 3, "borderTopColor")
    fills = page.evaluate("Array.from(document.querySelectorAll('.estate__bar rect')).map(e => getComputedStyle(e).fill)")
    marks = page.evaluate("Array.from(document.querySelectorAll('.estate__legend li i')).map(e => getComputedStyle(e).backgroundColor)")
    assert fills == marks and len(set(fills)) == 4
    assert [b["name"] for b in _boxes(page, ".estate__legend li b")][0] == "5"


# ------------------------------------------------------------------ #869 and #881 reduced motion
@pytest.mark.parametrize("motion,seconds", [("reduce", "0s"), ("no-preference", "0.2s")])
def test_the_home_underline_and_the_skip_link_stop_under_reduced_motion(open_page, motion, seconds):  # noqa: F811
    page = open_page("/", motion=motion)
    duration = "([s, p]) => getComputedStyle(document.querySelector(s), p).transitionDuration"
    assert page.evaluate(duration, [".home-fig", "::after"]) == seconds
    assert page.evaluate(duration, [".skip-link", None]) == seconds
    page.locator(".home-fig").first.focus()
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Tab")
    assert page.evaluate("getComputedStyle(document.activeElement).outlineStyle") == "solid"
    page = open_page("/", motion=motion)
    page.keyboard.press("Tab")
    top = "document.querySelector('.skip-link').getBoundingClientRect().top"
    assert page.evaluate("document.activeElement.matches('.skip-link')")
    if motion == "reduce":
        assert page.evaluate(top) == 16
    page.wait_for_timeout(300)
    assert page.evaluate(top) == 16
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.tagName") == "MAIN"


# ------------------------------------------------------------------ #875, #880 and #884 the filter ribbon and its editor
EXPR = {"v": 1, "root": {"match": "all", "children": [
    {"field": "name", "op": "contains", "values": ["a"]},
    {"match": "any", "children": [{"field": "name", "op": "contains", "values": ["b"]},
                                  {"field": "asset_tag", "op": "contains", "values": ["1"]}]}]}}


QUERY = "/assets?expr=" + quote(json.dumps(EXPR))


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("density", DENSITIES)
def test_filter_ribbon_controls_have_24_px_targets(open_page, make_asset, density, width):  # noqa: F811
    make_asset(name="Tablet 1")
    page = open_page(QUERY, width=width, density=density)
    ribbon = ".qry-ribbon"
    for control, count in ((".qry-pill__edit", 3), ("a.qry-join", 1), (".qry-group__mode", 1), (".qry-group__add", 1),
                           (".qry-x", 3), (".qry-end-link", 1), (".control-trigger", 2)):
        _targets(page, f"{ribbon} {control}", 24, count)
    _apart(_boxes(page, f"{ribbon} :is(a, button)"))
    assert _no_page_overflow(page)
    order = page.evaluate("Array.from(document.querySelectorAll('.qry-ribbon__query :is(a, button)')).filter(e => "
                          "e.getClientRects().length).map(e => e.className.split(' ')[0] + (e.dataset.queryEdit || ''))")
    assert order[:9] == ["qry-pill__text0", "qry-x", "qry-join", "qry-group__mode", "qry-pill__text1.0", "qry-x",
                         "qry-pill__text1.1", "qry-x", "qry-group__add"]
    # Opening a condition and applying it without a change keeps the saved expression.
    page.locator(".qry-pill__edit").first.click()
    page.locator(".qry dialog.sheet [data-apply]").click()
    page.wait_for_load_state("load")
    saved = page.evaluate("JSON.parse(new URLSearchParams(location.search).get('expr'))")
    assert saved["root"]["match"] == "all" and saved["root"]["children"][1]["match"] == "any"


@pytest.mark.parametrize("theme,density", LOOKS)
def test_filter_editor_headings_and_hints_are_legible(open_page, make_asset, theme, density):  # noqa: F811
    make_asset(name="Tablet 1")
    page = open_page(QUERY, theme=theme, density=density)
    page.locator(".qry-ribbon [data-filter-popover] .control-trigger").click()  # not "Use query" beside it (DDR-032)
    page.locator("[data-filter-advanced]").click()
    page.wait_for_selector(".qe-group .qe-group")
    page.wait_for_timeout(300)  # the sheet's fade
    case = page.evaluate(CASE, ".qe-group__title")
    assert [row[:2] for row in case] == [["Filters", "none"], ["Group", "none"]] and {row[2] for row in case} == {"normal"}
    hints = page.evaluate("Array.from(document.querySelectorAll('.qe-switch__opt small')).map(e => "
                          "[e.textContent, getComputedStyle(e).fontSize, getComputedStyle(e).opacity])")
    assert hints == [["AND", "12px", "1"], ["OR", "12px", "1"]] * 2
    _contrast(page, ".qe-group__title, .qe-switch__opt small, .qe-switch__opt span", 4.5)
    assert page.evaluate("getComputedStyle(document.querySelector('.qe-join'), '::before').content") == '"and"'
    page.locator(".qe-switch__opt input").first.focus()
    page.keyboard.press("ArrowRight")
    assert page.locator(".qe-group").first.get_attribute("data-match") == "any"
    _contrast(page, ".qe-group__title, .qe-switch__opt small, .qe-switch__opt span", 4.5)


# ------------------------------------------------------------------ #876 quick add
@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("density", DENSITIES)
def test_quick_add_has_a_24_px_target_clear_of_its_field(open_page, density, width):  # noqa: F811
    page = open_page("/assets/new?category=hardware", width=width, density=density)
    adds = _targets(page, "form.form-sheet [data-quick-add]", 24, 3)
    fields = _boxes(page, "form.form-sheet :is(input, select, textarea):not([type=hidden])", 5)
    for add in adds:
        _apart([add, *[f for f in fields if abs(f["y"] - add["y"]) < 60 and f["x"] < add["right"]][:1]])
        for field in fields:
            _apart([add, field])
    button = page.locator("[data-quick-add=location]")
    button.focus()
    page.keyboard.press("Enter")
    assert page.locator("dialog[open]").count() == 1
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    assert button.evaluate("e => e === document.activeElement")
    assert _no_page_overflow(page)


# ------------------------------------------------------------------ #877 the Help tip
@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("density", DENSITIES)
def test_the_heading_tip_has_a_24_px_target_around_the_same_circle(open_page, density, width):  # noqa: F811
    page = open_page("/suppliers", width=width, density=density)
    page.evaluate("document.querySelector('h1').firstChild.textContent = 'Suppliers with a long heading that wraps on a phone '")
    box = _targets(page, "h1 .tip-btn", 24)[0]
    wrapper = _boxes(page, "h1 .tip")[0]
    assert (box["w"], box["h"]) == (24, 24) and wrapper["w"] == 20  # the layout still gives the circle 20 px
    circle = page.evaluate("(() => { const c = getComputedStyle(document.querySelector('h1 .tip-btn'), '::before'); "
                           "return [c.width, c.height, c.borderTopWidth]; })()")
    assert circle == ["20px", "20px", "1px"]
    for x, y in ((box["x"] + 1, box["y"] + 12), (box["right"] - 1, box["y"] + 12), (box["x"] + 12, box["y"] + 1)):
        assert page.evaluate("([x, y]) => document.elementFromPoint(x, y).matches('.tip-btn')", [x, y])
    tip = page.locator("h1 .tip-text")
    page.locator("h1 .tip-btn").focus()
    page.wait_for_timeout(200)
    assert tip.is_visible()
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    assert not tip.is_visible() and page.evaluate("document.activeElement.matches('.tip-btn')")
    assert _no_page_overflow(page)


# ------------------------------------------------------------------ #878 bulk selection
@pytest.mark.parametrize("width", [390, 768, 1440])
@pytest.mark.parametrize("path", ["/assets", "/contracts", "/people"])
def test_a_click_beside_a_selection_box_ticks_it_once(open_page, seeded_lists, path, width):  # noqa: F811
    for density in DENSITIES:
        page = open_page(path, width=width, density=density)
        rows = _targets(page, "td.c-select > label", 24, 4)
        boxes = _boxes(page, "td.c-select input")
        _apart(rows)
        here = page.url
        ticked = "document.querySelectorAll('td.c-select input:checked').length"
        page.mouse.click(rows[0]["x"] + 1.5, rows[0]["y"] + 1.5)  # inside the label, outside the box
        assert rows[0]["x"] + 1.5 < boxes[0]["x"] or rows[0]["y"] + 1.5 < boxes[0]["y"] or boxes[0]["w"] >= 24
        assert page.evaluate(ticked) == 1 and page.locator(".bulk-bar__state").inner_text() == "1 selected"
        box = page.locator("td.c-select input").first
        box.focus()
        page.keyboard.press("Space")
        assert page.evaluate(ticked) == 0 and page.url == here
        assert page.evaluate("Array.from(document.querySelectorAll('.c-select label')).every(l => l.tabIndex < 0 && "
                             "l.querySelectorAll('input').length === 1)")
        assert re.fullmatch(r"Select .+", box.evaluate("e => e.labels[0].textContent.trim()"))
        if width > 760:
            head = _targets(page, "th.c-select > label", 24)[0]
            page.mouse.click(head["x"] + 1.5, head["y"] + 1.5)
            assert page.evaluate(ticked) == page.locator("td.c-select input").count()
            assert page.locator("#select-page-head").is_checked()
        assert _no_page_overflow(page)


# ------------------------------------------------------------------ #879 resolved comments
@pytest.mark.parametrize("theme", THEMES)
def test_resolved_comments_keep_full_text_contrast(open_page, db, make_asset, theme):  # noqa: F811
    asset = make_asset(name="Laptop")
    admin = db.query(User).filter_by(email="admin@example.test").one()
    for body, resolved in (("Open question", None), ("Answered question", utcnow())):
        db.add(Comment(asset_id=asset.id, author_id=admin.id, body=body, resolved_at=resolved))
    db.commit()
    page = open_page(f"/assets/{asset.id}?resolved=1", theme=theme)
    assert page.locator(".comment").count() == 2
    resolved = page.locator(".comment--resolved")
    assert resolved.count() == 1 and resolved.locator(".badge", has_text="Resolved").is_visible()
    _contrast(page, ".comment :is(.comment__meta, .comment__meta strong, .comment__meta time, .comment__text, .badge)", 4.5)
    assert len(set(page.evaluate(CONTRAST, [".comment__meta time", "color", ""]))) == 1


# ------------------------------------------------------------------ #880 secondary text on the selection tints
@pytest.mark.parametrize("theme", THEMES)
def test_secondary_text_on_selected_items_is_readable_with_a_black_brand(open_page, admin_client, make_asset, theme):  # noqa: F811
    saved = admin_client.post("/admin/branding", data=_form(csrf_token=admin_client.csrf_token, primary="#000000"))
    assert saved.status_code == 303, saved.text[-600:]
    make_asset(name="Laptop")
    page = open_page("/", theme=theme)
    page.evaluate("""() => { const add = (parent, cls, tag) => { const e = document.createElement(tag || 'small'); e.className = cls;
        e.textContent = 'Secondary'; parent.append(e); };
      add(document.querySelector('.home-fig[aria-current="true"]'), 'home-fig__note probe', 'span');
      const row = document.createElement('table'); row.innerHTML = '<tbody><tr class="is-selected"><td></td></tr></tbody>';
      document.querySelector('main .content').append(row); add(row.querySelector('td'), 'muted probe'); }""")
    page.wait_for_timeout(200)
    _contrast(page, ".probe", 4.5)
    page.keyboard.press("Control+k")
    page.locator("[data-palette-input]").fill("Laptop")
    page.wait_for_selector('.palette__list a[aria-selected="true"]')
    page.wait_for_timeout(300)  # the palette's fade
    page.evaluate("document.querySelector('.palette__list a[aria-selected=\"true\"]').append("
                  "Object.assign(document.createElement('small'), {textContent: 'Asset'}))")
    _contrast(page, '.palette__list a[aria-selected="true"] small', 4.5)
    settings = open_page("/admin/branding", theme=theme)
    _contrast(settings, '.settings-nav .panel-item[aria-current="page"]', 4.5)


def test_every_selection_cell_wraps_its_box_in_a_label():
    """The browser check above opens three lists; the discovered list and the stock-take results share the markup."""
    root = Path(__file__).resolve().parents[1]
    cells = [(path.name, cell) for folder in ("app", "ee") for path in (root / folder).rglob("*.html")
             for cell in re.findall(r'<td class="c-select">.*?</td>', path.read_text(encoding="utf-8"))]
    assert {name for name, _ in cells} >= {"assets_list.html", "contracts_list.html", "people_list.html", "discovered.html",
                                           "stock_take_results.html"}
    for name, cell in cells:
        assert re.fullmatch(r'<td class="c-select"><label><input type="checkbox".*><span class="visually-hidden">Select .+</span></label></td>',
                            cell), (name, cell)
