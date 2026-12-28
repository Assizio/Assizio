"""Explicit U00 check for the seeded stock count. See the C1 test request."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from PIL import Image

from tests.visual.coverage_plan import HEIGHT, MATRIX
from tests.visual.test_browser import LAYOUT, browser  # noqa: F401

HERE = Path(__file__).resolve().parent
STATIC = HERE.parents[3] / "app/static"
ORIGIN = "https://testserver"
SHEET = "north-store-rear-shelf-stock-count-2026-12-13-for-local-review-only.csv"


def stylesheets():
    before = Path(os.environ["C1_BEFORE"])
    after = Path(os.getenv("C1_AFTER", STATIC / "css/app.css"))
    assert before.read_bytes() != after.read_bytes(), "Supply distinct base and candidate stylesheets"
    return (("before", before), ("after", after))


def serve_example(context, theme, density, css, errors):
    fragment = (HERE / "stock_count.html").read_text(encoding="utf-8")
    document = f"""<!doctype html>
    <html lang="en-GB" data-theme="{theme}" data-density="{density}">
    <head><meta charset="utf-8"><title>Stock count</title>
    <link rel="stylesheet" href="/static/css/app.css"></head>
    <body><main>{fragment}</main></body></html>"""
    assets = {f"{ORIGIN}/static/fonts/{font.name}": font for font in (STATIC / "fonts").glob("*.woff2")}

    def serve(route):
        request = route.request
        if request.method == "GET":
            if request.url == ORIGIN + "/":
                return route.fulfill(content_type="text/html; charset=utf-8", body=document, headers={
                    "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; "
                                               "font-src 'self'; img-src 'self' data:; form-action 'none'"})
            if request.url == ORIGIN + "/static/css/app.css":
                return route.fulfill(content_type="text/css", path=css)
            if request.url in assets:
                return route.fulfill(content_type="font/woff2", path=assets[request.url])
        errors.append(f"Unexpected request {request.method} {request.url}")
        route.abort()

    context.route("**/*", serve)


METRICS = """() => {
  const results = {};
  for (const el of document.querySelectorAll('input,select,textarea')) {
    const style = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    const label = el.labels[0].getBoundingClientRect();
    results[el.id] = {
      height: box.height, width: box.width, min: parseFloat(style.minHeight),
      label: [label.width, label.height], choice: ['checkbox','radio'].includes(el.type), disabled: el.matches(':disabled'),
      invalid: el.matches(':invalid'), appearance: style.appearance,
      border: style.border, radius: style.borderRadius, colour: style.color,
      background: style.backgroundColor, resize: style.resize,
      line: parseFloat(style.lineHeight), cursor: style.cursor,
      inside: box.left >= 0 && box.right <= document.documentElement.clientWidth + 1
    };
  }
  return results;
}"""


def check_sizes(page, controls, density):
    ordinary, small = (32, 28) if density == "compact" else (40, 32)
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    for key, item in controls.items():
        assert item["inside"], key
        if item["disabled"]:
            assert item["cursor"] == "not-allowed", key
        if key in {"c1-signed", "c1-email", "c1-today", "c1-tomorrow"}:
            assert item["invalid"], key
        if item["choice"]:
            assert min(item["label"]) >= 24 and item["appearance"] != "none", key
            continue
        expected = small if key in {"c1-bin", "c1-unit"} else ordinary
        assert item["height"] >= expected, key
        if key != "c1-note":
            assert item["min"] == expected, key
        assert item["radius"] == "10px", key
    for prop in ("min", "height", "border", "radius", "colour", "background"):
        assert controls["c1-site"][prop] == controls["c1-room"][prop], prop
    note = controls["c1-note"]
    assert note["resize"] == "vertical" and note["height"] >= 4 * note["line"]
    assert controls["c1-shelves"]["height"] > ordinary
    assert page.locator("#c1-file").evaluate(
        "el => parseFloat(getComputedStyle(el, '::file-selector-button').minHeight)") == small


def contrast(a, b):
    def luminance(pixel):
        def linear(c):
            return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

        return sum(weight * linear(channel / 255)
                   for weight, channel in zip((0.2126, 0.7152, 0.0722), pixel, strict=True))

    dark, light = sorted((luminance(a), luminance(b)))
    return (light + 0.05) / (dark + 0.05)


def check_repeat_spacing(page, focused=None):
    # Both outlines extend beyond the input boxes and enclose the 3px glow.
    today, tomorrow = page.locator("#c1-today, #c1-tomorrow").evaluate_all("""els => els.map(el => {
        const box = el.getBoundingClientRect();
        const label = el.labels[0].getBoundingClientRect();
        const style = getComputedStyle(el);
        return {
            id: el.id, top: box.top, bottom: box.bottom, target: Math.min(label.width, label.height),
            width: parseFloat(style.outlineWidth), offset: parseFloat(style.outlineOffset),
            colour: style.outlineColor, outline: style.outlineStyle, shadow: style.boxShadow,
            focused: el.matches(':focus-visible')
        };
    })""")
    for radio in (today, tomorrow):
        assert radio["target"] >= 24, radio
        assert radio["outline"] == "solid" and radio["width"] == radio["offset"] == 2, radio
        if focused:
            assert radio["focused"] == (radio["id"] == focused), radio
            if radio["focused"]:
                assert radio["shadow"] != "none", radio
    if focused:
        assert today["colour"] != tomorrow["colour"], (today, tomorrow)
    gap = (tomorrow["top"] - tomorrow["offset"] - tomorrow["width"]
           - (today["bottom"] + today["offset"] + today["width"]))
    assert gap >= 2, f"Follow-up outline gap {gap}px: {today}, {tomorrow}"


def check_keyboard(page, folder):
    # Sample the straight left edge at scale 1. The fieldset has room for the outline on both sides.
    site = page.locator("#c1-site").bounding_box()
    x, y = round(site["x"]), round(site["y"] + site["height"] / 2)
    with Image.open(folder / "after.png") as png:
        pixels = png.convert("RGB")
        assert contrast(pixels.getpixel((x, y)), pixels.getpixel((x + 4, y))) >= 3
    page.keyboard.press("Tab")
    for key in ("site", "room"):
        field = page.locator(f"#c1-{key}")
        assert field.evaluate("e => e.matches(':focus-visible') && getComputedStyle(e).outlineWidth === '2px'")
        if key == "site":
            path = folder / "field-focus.png"
            page.screenshot(path=path, full_page=True, animations="disabled")
            with Image.open(path) as png:
                pixels = png.convert("RGB")
                assert contrast(pixels.getpixel((x - 4, y)), pixels.getpixel((x - 8, y))) >= 3
        page.keyboard.press("Tab")
    assert page.locator("#c1-date").evaluate("e => e.matches(':focus')")
    page.locator("#c1-file").focus()
    page.keyboard.press("Tab")
    checked = page.locator("#c1-checked")
    assert checked.evaluate("e => e.matches(':focus-visible') && getComputedStyle(e).boxShadow !== 'none'")
    page.keyboard.press("Space")
    assert not checked.is_checked()
    page.locator("label[for=c1-checked]").click()
    assert checked.is_checked()
    page.keyboard.press("Tab")
    signed = page.locator("#c1-signed")
    assert signed.evaluate("e => e.matches(':focus-visible') && e.matches(':invalid')")
    page.screenshot(path=folder / "focus.png", full_page=True, animations="disabled")
    page.keyboard.press("Space")
    assert signed.is_checked()
    page.keyboard.press("Tab")
    assert page.locator("#c1-manual").evaluate("e => e.matches(':focus-visible')")
    page.keyboard.press("ArrowRight")
    assert page.locator("#c1-scanned").is_checked()
    page.keyboard.press("Tab")
    assert page.locator("#c1-today").evaluate("e => e.matches(':focus-visible') && e.matches(':invalid')")
    check_repeat_spacing(page, "c1-today")
    page.screenshot(path=folder / "radio-focus.png", full_page=True, animations="disabled")
    page.keyboard.press("Space")
    assert page.locator("#c1-today").is_checked()
    check_repeat_spacing(page, "c1-today")
    page.keyboard.press("ArrowRight")
    assert page.locator("#c1-tomorrow").is_checked()
    check_repeat_spacing(page, "c1-tomorrow")
    page.keyboard.press("ArrowLeft")
    assert page.locator("#c1-today").is_checked()
    page.locator("label[for=c1-tomorrow]").click()
    assert page.locator("#c1-tomorrow").is_checked() and not page.locator("#c1-today").is_checked()
    check_repeat_spacing(page)


@pytest.mark.parametrize("width,theme,density", MATRIX)
def test_stock_count(browser, width, theme, density):
    folder = Path(os.environ["C1_OUTPUT"]) / f"{width}-{theme}-{density}"
    folder.mkdir(parents=True, exist_ok=False)
    for stage, css in stylesheets():
        errors = []
        context = browser.new_context(viewport={"width": width, "height": HEIGHT}, device_scale_factor=1,
                                      color_scheme=theme, reduced_motion="reduce", locale="en-GB", timezone_id="UTC",
                                      java_script_enabled=False, service_workers="block")
        try:
            serve_example(context, theme, density, css, errors)
            page = context.new_page()
            page.on("pageerror", lambda error, errors=errors: errors.append(str(error)))
            page.on("console", lambda msg, errors=errors: errors.append(msg.text) if msg.type == "error" else None)
            page.goto(ORIGIN + "/")
            page.evaluate("document.fonts.ready")
            assert page.evaluate("Array.from(document.fonts).some(f => f.status === 'loaded' && "
                                 "f.family.includes('Host Grotesk'))")
            page.screenshot(path=folder / f"{stage}.png", full_page=True, animations="disabled")
            controls = page.evaluate(METRICS)
            (folder / f"{stage}.json").write_text(json.dumps(controls, indent=2), encoding="utf-8")
            upload = page.locator("#c1-file")
            upload.set_input_files({"name": SHEET, "mimeType": "text/csv", "buffer": b"shelf,count\nA1,12\n"})
            assert upload.evaluate("e => e.files[0].name") == SHEET
            page.locator("#c1-aisle").select_option("rear")
            page.screenshot(path=folder / f"{stage}-long.png", full_page=True, animations="disabled")
            if stage == "after":
                page.goto(ORIGIN + "/")
                page.evaluate("document.fonts.ready")
                check_sizes(page, controls, density)
                check_repeat_spacing(page)
                check_keyboard(page, folder)
            assert not errors, errors
        finally:
            context.close()


@pytest.mark.parametrize("width,theme,density", MATRIX)
def test_existing_forms(browser, admin_client, width, theme, density):
    """Measure actual seeded GET responses twice, changing only the served stylesheet."""
    pages = {"asset": ("/assets/new", "#name"),
             "branding": ("/admin/branding", "#logo_light"),
             "review": ("/software/evidence/review", "#source-name")}
    folder = Path(os.environ["C1_OUTPUT"]) / f"forms-{width}-{theme}-{density}"
    folder.mkdir(parents=True, exist_ok=False)
    responses = {}
    for path, _ in pages.values():
        response = admin_client.get(path)
        assert response.status_code == 200, path
        responses[str(response.url)] = response
    failures = []

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if request.method != "GET" or url.netloc != "testserver" or url.scheme != "http":
            failures.append(f"Blocked request {request.method} {url.path}")
            return route.abort()
        if url.path == "/static/css/app.css":
            return route.fulfill(content_type="text/css", path=css)
        if request.url not in responses:
            responses[request.url] = admin_client.get(request.url)
        response = responses[request.url]
        headers = {k: v for k, v in response.headers.items()
                   if k not in {"content-encoding", "content-length", "set-cookie"}}
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    for stage, css in stylesheets():
        context = browser.new_context(viewport={"width": width, "height": HEIGHT}, device_scale_factor=1,
                                      reduced_motion="reduce", color_scheme=theme, locale="en-GB",
                                      timezone_id="UTC", service_workers="block")
        try:
            context.route("**/*", serve)
            context.add_init_script(f"""if (location.origin === 'http://testserver') {{
                localStorage.setItem('theme-choice', '{theme}');
                localStorage.setItem('density-choice', '{density}');
            }}""")
            for name, (path, selector) in pages.items():
                page = context.new_page()
                page.on("pageerror", lambda error: failures.append(str(error)))
                page.on("console", lambda msg: failures.append(msg.text) if msg.type == "error" else None)
                page.goto("http://testserver" + path)
                page.evaluate("document.fonts.ready")
                assert page.locator(selector).first.is_visible(), name
                assert page.locator("html").get_attribute("data-theme") == theme
                assert (page.locator("html").get_attribute("data-density") or "comfortable") == density
                page.screenshot(path=folder / f"{name}-{stage}.png", full_page=True, animations="disabled")
                sizes = page.locator("main form, main fieldset, main input, main select, main textarea").evaluate_all(
                    """els => els.filter(el => el.checkVisibility()).map(el => ({
                        tag: el.tagName, id: el.id, name: el.name, type: el.getAttribute('type'),
                        height: el.getBoundingClientRect().height, width: el.getBoundingClientRect().width
                    }))""")
                assert sizes
                if name == "review" and stage == "after":
                    assert page.locator("#source-name").evaluate(
                        "el => getComputedStyle(el).minHeight") == ("32px" if density == "compact" else "40px")
                issues = page.evaluate(LAYOUT)
                data = {"boxes": sizes, "issues": issues}
                (folder / f"{name}-{stage}.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
                failures.extend(f"{name} {stage} {issue}" for issue in issues)
                page.close()
        finally:
            context.close()
    assert not failures, failures
