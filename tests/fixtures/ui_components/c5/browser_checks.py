"""Explicit U00 browser run only. Intercept every request in a fresh local context."""
from __future__ import annotations

import os
from itertools import product
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest

from tests.test_ui_control_macros import APP, FIXTURE, PAIRS, SCRIPT, render

STATIC = APP / "static"
ORIGIN = "http://127.0.0.1"
START = f"{ORIGIN}/c5?{urlencode(PAIRS)}"
POLICY = ("default-src 'none'; style-src 'self'; script-src 'self'; font-src 'self'; "
          "img-src 'self' data:; form-action 'self'; base-uri 'none'")
MANUAL_ZOOM = os.environ.get("C5_MANUAL_ZOOM") == "1"
FORCED = os.environ.get("C5_FORCED_COLOURS") == "1"
WIDTHS = ("zoom",) if MANUAL_ZOOM else (390, 768, 1440, 3840)
CASES = list(product(WIDTHS, ("light", "dark"), ("comfortable", "compact")))
MODES = ("anchors", "classes", "native-noscript", "centred-noscript", "inline-noscript", "inline")


def stylesheet(mode):
    """Use the combined stylesheet. Simulate missing features only in the intercepted response."""
    css = (STATIC / "css/app.css").read_text(encoding="utf-8")
    assert css.count("--control-anchored: 1") == 1
    assert "anchor-scope: --control-trigger" in css
    if mode in ("classes", "centred-noscript"):
        guard = "@supports (anchor-name: --a)"
        assert css.count(guard) == 1
        css = css.replace(guard, "@supports (c5-disabled: none)")
    if mode.startswith("inline"):
        guard = "@supports selector(:popover-open)"
        assert css.count(guard) == 1
        css = css.replace(guard, "@supports (c5-disabled: none)")
    return css


def document(mode, theme, density, pairs):
    html = render(theme, density, pairs)
    if mode.startswith("inline"):
        # Simulate an engine ignoring popover. Keep the same buttons and forms.
        assert html.count('popover="auto"') == 3
        html = html.replace('popover="auto"', "")
    return html


@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        chrome = os.getenv("ASSIZIO_PLAYWRIGHT_CHROME") or playwright.chromium.executable_path
        if not Path(chrome).is_file():
            pytest.fail("Set ASSIZIO_PLAYWRIGHT_CHROME to the full Chromium build used by tests/visual")
        instance = playwright.chromium.launch(
            executable_path=chrome, headless=not MANUAL_ZOOM,
            args=["--window-size=1280,960"] if MANUAL_ZOOM else [],
        )
        try:
            yield instance
        finally:
            instance.close()


def check_bounds(page, panel):
    panel.wait_for(state="visible")
    box = panel.bounding_box()
    assert box and box["width"] > 0 and box["height"] > 0
    viewport = page.viewport_size or page.evaluate("({width: innerWidth, height: innerHeight})")
    for axis, extent in (("x", "width"), ("y", "height")):
        assert box[axis] >= -1 and box[axis] + box[extent] <= viewport[extent] + 1, (box, viewport)
    assert panel.evaluate("p => p.scrollWidth <= p.clientWidth")
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def check_focus(control):
    """Check keyboard focus, target size, the outline and clipping at the panel and viewport."""
    state = control.evaluate("""el => {
        const style = getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        const pad = Math.max(0, parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset));
        const panel = el.closest('.control-popover[popover]');
        const box = panel && panel.getBoundingClientRect();
        const x = box ? box.left + panel.clientLeft : 0;
        const y = box ? box.top + panel.clientTop : 0;
        const right = box ? x + panel.clientWidth : document.documentElement.clientWidth;
        const bottom = box ? y + panel.clientHeight : innerHeight;
        return {
            active: document.activeElement === el && el.matches(':focus-visible'),
            target: rect.width >= 24 && rect.height >= 24,
            outline: style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) >= 2 &&
                style.outlineColor !== 'rgba(0, 0, 0, 0)',
            inside: rect.left - pad >= Math.max(0, x) - 1 && rect.top - pad >= Math.max(0, y) - 1 &&
                rect.right + pad <= Math.min(innerWidth, right) + 1 &&
                rect.bottom + pad <= Math.min(innerHeight, bottom) + 1,
            exposed: el.contains(document.elementFromPoint(rect.x + rect.width/2, rect.y + rect.height/2)),
            colours: !matchMedia('(forced-colors: active)').matches || style.forcedColorAdjust === 'auto',
        };
    }""")
    assert all(state.values()), (control, state, control.bounding_box())


def tab_form(page, panel):
    for selector in ("select", "button[type=submit]", "a[data-popover-cancel]"):
        page.keyboard.press("Tab")
        check_focus(panel.locator(selector))


def exercise_zoom(page, mode, capture):
    """U00 changes desktop browser zoom. Reject viewport-only resizing and pinch zoom."""
    metrics = "() => ({width: innerWidth, height: innerHeight, dpr: devicePixelRatio, scale: visualViewport.scale})"
    start = page.evaluate(metrics)
    print("100%", start, flush=True)
    assert start["scale"] == 1, start
    key = page.keyboard.press
    room = page.locator("#c5-room")
    trigger = page.locator("button.control-trigger[popovertarget=c5-room]")
    for factor in (2, 4, 1):
        print(f"Set browser zoom to {100 * factor}%", flush=True)
        page.wait_for_function("dpr => Math.abs(devicePixelRatio - dpr) < 0.01",
                               arg=start["dpr"] * factor, polling=100, timeout=90000)
        actual = page.evaluate(metrics)
        print(actual, flush=True)
        assert actual["scale"] == 1
        for axis in ("width", "height"):
            assert abs(actual[axis] - start[axis] / factor) <= 2, (start, actual)
        page.locator("#c5-outside").focus()
        if not mode.startswith("inline"):
            key("Tab")
            check_focus(trigger)
            key("Enter")
            check_bounds(page, room)
        tab_form(page, room)
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        capture(f"{factor}x-cancel")
        if not mode.startswith("inline"):
            key("Tab")
            check_focus(room.locator(".control-close"))
            key("Escape")
            room.wait_for(state="hidden")
            check_focus(trigger)
        assert page.url == START


def exercise(page, mode, capture):
    trigger = page.get_by_role("button", name="Choose room", exact=True)
    room = page.locator("#c5-room")
    store = page.locator("#c5-store")
    field = room.locator("select")
    enhanced = mode in ("classes", "anchors")
    native = not mode.startswith("inline")
    key = page.keyboard.press

    def opened(button, panel, press):
        button.focus()
        key(press)
        check_bounds(page, panel)
        if mode == "classes":
            placement = ".is-left.is-below" if panel is room else ".is-right.is-above"
            page.locator("#" + panel.get_attribute("id") + placement).wait_for()
        else:
            anchored = panel.evaluate("p => getComputedStyle(p).getPropertyValue('--control-anchored').trim()")
            assert bool(anchored) == (mode in ("anchors", "native-noscript"))
            if anchored:
                a, b = button.bounding_box(), panel.bounding_box()
                # The room opens below its trigger. The delivery panel must flip above its own.
                gap = (b["y"] - a["y"] - a["height"] if panel is room
                       else a["y"] - b["y"] - b["height"])
                assert 0 <= gap <= 10, (a, b)
                assert b["x"] <= a["x"] + a["width"] and b["x"] + b["width"] >= a["x"]
        check_bounds(page, panel)

    def dismissed(button, panel):
        panel.wait_for(state="hidden")
        check_focus(button)
        assert page.url == START

    key("Tab")
    assert page.locator("#c5-outside").evaluate("e => e === document.activeElement")
    if native:
        key("Tab")
        check_focus(trigger)
        opened(trigger, room, "Enter")
        assert not store.is_visible()
        key("Tab")
        check_focus(field)
        capture("room")
        key("Shift+Tab")
        assert trigger.evaluate("b => b === document.activeElement")
        key("Tab")
        field.select_option("west")
        key("Escape")
        dismissed(trigger, room)
        capture("escape")
        opened(trigger, room, "Space")
        if enhanced:
            assert field.input_value() == "north"
        close = room.get_by_role("button", name="Close")
        tab_form(page, room)
        key("Tab")
        check_focus(close)
        key("Enter")
        dismissed(trigger, room)
        opened(trigger, room, "Enter")
        close.focus()
        key("Tab")
        other = page.get_by_role("button", name="Choose delivery room")
        assert other.evaluate("b => b === document.activeElement")
        key("Escape")
        room.wait_for(state="hidden")
        opened(other, store, "Space")
        assert not room.is_visible()
        assert store.locator("select").input_value() == "south"
        capture("error")
        if mode == "classes":
            page.evaluate("window.scrollBy(0, 400)")
            page.locator("#c5-store:not(.is-above)").wait_for()
            check_bounds(page, store)
            page.evaluate("window.scrollTo(0, 0)")
            page.locator("#c5-store.is-above").wait_for()
        key("Tab")
        check_focus(store.locator("select"))
        key("Escape")
        dismissed(other, store)
        opened(trigger, room, "Space")
        field.select_option("south")
        outside = page.locator("#c5-outside")
        outside.click()
        room.wait_for(state="hidden")
        assert outside.evaluate("b => b === document.activeElement")
        assert page.url == START
        outside.click()
        opened(trigger, room, "Enter")
        if enhanced:
            assert field.input_value() == "north"
        page.evaluate("window.scrollBy(0, 48)")
        check_bounds(page, room)
        page.evaluate("window.scrollTo(0, 0)")
        original = page.viewport_size
        page.set_viewport_size({"width": max(320, original["width"] // 2), "height": 450})
        check_bounds(page, room)
        page.set_viewport_size({"width": 320, "height": 180})
        check_bounds(page, room)
        if mode == "classes":
            page.locator("#c5-room:not(.is-below):not(.is-above)").wait_for()
            check_bounds(page, room)
        assert room.evaluate("p => p.scrollHeight > p.clientHeight")
        close.focus()
        assert room.evaluate("p => p.scrollTop > 0")
        check_focus(close)
        capture("short")
        key("Escape")
        dismissed(trigger, room)
        page.set_viewport_size(original)
        page.evaluate("window.scrollTo(0, 0)")
        opened(trigger, room, "Space")
    else:
        assert page.locator(".control-trigger:visible, .control-close:visible").count() == 0
        assert page.locator(".control-popover:visible").count() == 3
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        tab_form(page, room)
        capture("inline")
        tab_form(page, store)
        key("Tab")
        assert page.locator("#c5-empty a").evaluate("a => a === document.activeElement")

    field.select_option("north")
    field.focus()
    key("ArrowDown")
    assert field.input_value() == "south"
    cancel = room.get_by_role("link", name="Cancel")
    cancel.focus()
    if enhanced:
        key("Enter")
        dismissed(trigger, room)
        opened(trigger, room, "Enter")
    else:
        with page.expect_navigation():
            key("Enter")
        assert page.url == START
        if native:
            opened(trigger, room, "Enter")
    assert field.input_value() == "north"
    field.select_option("west")
    room.get_by_role("button", name="Apply").focus()
    with page.expect_navigation():
        key("Enter")
    assert parse_qsl(urlsplit(page.url).query) == [
        (k, v) for k, v in PAIRS if k != "room"] + [("room", "west")]
    assert field.input_value() == "west"
    if native:
        empty = page.locator("#c5-empty")
        button = page.get_by_role("button", name="Check other rooms")
        button.scroll_into_view_if_needed()
        button.focus()
        key("Enter")
        check_bounds(page, empty)
        empty.get_by_role("link", name="Return to room choices").focus()
        key("Escape")
        empty.wait_for(state="hidden")
        check_focus(button)


@pytest.mark.parametrize("width,theme,density", CASES)
@pytest.mark.parametrize("mode", MODES)
def test_c5_gallery(browser, width, theme, density, mode):
    folder = Path(os.environ["C5_EVIDENCE"])
    folder.mkdir(parents=True, exist_ok=True)
    size = {"no_viewport": True} if MANUAL_ZOOM else {"viewport": {"width": width, "height": 900}}
    context = browser.new_context(**size, color_scheme=theme, forced_colors="active" if FORCED else "none",
                                  java_script_enabled=not mode.endswith("noscript"),
                                  reduced_motion="reduce", service_workers="block")
    errors = []
    visits = []
    assets = {
        "/static/css/app.css": ("text/css", stylesheet(mode)),
        "/static/css/gallery.css": ("text/css", (FIXTURE / "gallery.css").read_bytes()),
        "/static/js/control-popover.js": ("text/javascript", SCRIPT.read_bytes()),
    }
    for font in (STATIC / "fonts").glob("*.woff2"):
        assets["/static/fonts/" + font.name] = ("font/woff2", font.read_bytes())

    def respond(route):
        url = urlsplit(route.request.url)
        if (url.scheme, url.netloc, route.request.method) == ("http", "127.0.0.1", "GET"):
            if url.path == "/c5":
                visits.append(route.request.url)
                html = document(mode, theme, density, parse_qsl(url.query))
                return route.fulfill(content_type="text/html; charset=utf-8", body=html,
                                     headers={"Content-Security-Policy": POLICY})
            if url.path in assets:
                content_type, body = assets[url.path]
                return route.fulfill(content_type=content_type, body=body)
        errors.append(route.request.url)
        route.abort()

    try:
        context.route("**/*", respond)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("console", lambda msg: errors.append(msg.text) if msg.type in ("error", "warning") else None)
        page.goto(START)
        page.evaluate("document.fonts.ready.then(() => true)")
        assert page.evaluate("matchMedia('(forced-colors: active)').matches") == FORCED

        def capture(state):
            name = f"{width}-{theme}-{density}-{mode}-{state}.png"
            page.screenshot(path=folder / name)

        if MANUAL_ZOOM:
            exercise_zoom(page, mode, capture)
            assert visits == [START]
        else:
            exercise(page, mode, capture)
            assert visits == [START] * (1 if mode in ("anchors", "classes") else 2) + [page.url]
        assert not errors, errors
    except Exception as failure:
        if errors:
            failure.add_note(f"Browser errors: {errors}")
        if context.pages:
            try:
                name = f"{width}-{theme}-{density}-{mode}-failure.png"
                context.pages[0].screenshot(path=folder / name)
            except Exception as capture_error:
                failure.add_note(f"Failure screenshot unavailable: {capture_error}")
        raise
    finally:
        context.close()
