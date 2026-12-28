"""Automated browser checks for #701: bulk actions bar layout, zero initial-load flash, and popovers."""
from __future__ import annotations

import os
from itertools import product
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.models import DisposalBatch, Tag, User


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        chrome = os.getenv("ASSIZIO_PLAYWRIGHT_CHROME") or pw.chromium.executable_path
        if not Path(chrome).is_file():
            pytest.skip("Playwright Chromium binary is not installed")
        instance = pw.chromium.launch(executable_path=chrome)
        yield instance
        instance.close()


@pytest.fixture
def seeded_lists(admin_client, db, make_asset, make_contract):
    for i in range(4):
        make_asset(name=f"Fleet laptop {i + 1}", subtype="Laptop", lifecycle_stage="in_use")
        make_contract(name=f"Support agreement {i + 1}")
        db.add(User(email=f"person{i + 1}@example.test", display_name=f"Person {i + 1}", role="staff", is_active=True))
    db.add(Tag(name="Priority kit", name_key="priority kit"))
    db.add(DisposalBatch(reference="DISP-2026-01", status="open", created_by="admin@example.test"))
    db.commit()
    return admin_client


def _route_client(context, client):
    responses = {}

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "testserver":
            return route.abort()
        if req.method == "GET":
            if req.url not in responses:
                responses[req.url] = client.get(req.url)
            resp = responses[req.url]
        else:
            resp = client.request(req.method, req.url, content=req.post_data_buffer or b"",
                                  headers={"content-type": req.headers.get("content-type", "")})
        headers = {k: v for k, v in resp.headers.items()
                   if k.lower() not in {"content-encoding", "content-length", "set-cookie"}}
        route.fulfill(status=resp.status_code, headers=headers, body=resp.content)

    context.route("**/*", serve)


FLASH_PROBE = """
window.__bulkFlash = { seenVisible: false, transitionsStarted: 0, animationsStarted: 0, maxOpacity: 0, framesChecked: 0 };
function checkBar() {
  const bar = document.querySelector('.bulk-bar');
  if (!bar) return;
  const cs = getComputedStyle(bar);
  const op = parseFloat(cs.opacity || '0');
  if (op > window.__bulkFlash.maxOpacity) window.__bulkFlash.maxOpacity = op;
  if (op > 0 && cs.visibility !== 'hidden') window.__bulkFlash.seenVisible = true;
}
function hasAppCss() {
  for (const s of document.styleSheets) {
    if (s.href && s.href.includes('app.css')) return true;
  }
  return false;
}
document.addEventListener('transitionstart', (e) => {
  if (e.target && e.target.classList && e.target.classList.contains('bulk-bar')) {
    window.__bulkFlash.transitionsStarted += 1;
  }
}, true);
document.addEventListener('animationstart', (e) => {
  if (e.target && e.target.classList && e.target.classList.contains('bulk-bar')) {
    window.__bulkFlash.animationsStarted += 1;
  }
}, true);
const obs = new MutationObserver(() => { if (hasAppCss()) checkBar(); });
obs.observe(document, { childList: true, subtree: true, attributes: true });
function sampleFrame() {
  window.__bulkFlash.framesChecked += 1;
  checkBar();
  if (window.__bulkFlash.framesChecked < 30) requestAnimationFrame(sampleFrame);
}
requestAnimationFrame(sampleFrame);
"""

CHECK_BUTTONS_JS = """() => {
  const bar = document.querySelector('.bulk-bar');
  const barRect = bar.getBoundingClientRect();
  const mainRect = document.querySelector('main').getBoundingClientRect();
  const buttons = Array.from(bar.querySelectorAll('button')).filter(b => {
    if (b.closest('.control-popover') && !b.closest(':popover-open')) return false;
    const cs = getComputedStyle(b);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && b.getBoundingClientRect().width > 0;
  });
  const truncated = [];
  for (const b of buttons) {
    const r = b.getBoundingClientRect();
    if (b.scrollWidth > b.clientWidth + 1) {
      truncated.push({ text: b.innerText.trim(), scrollWidth: b.scrollWidth, clientWidth: b.clientWidth });
    }
    if (r.left < barRect.left - 1 || r.right > barRect.right + 1) {
      truncated.push({ text: b.innerText.trim(), clippedOutsideBar: true, left: r.left, right: r.right });
    }
  }
  return {
    mainLeft: mainRect.left,
    barLeft: barRect.left,
    barRight: barRect.right,
    innerWidth: window.innerWidth,
    pageOverflow: document.documentElement.scrollWidth > window.innerWidth,
    truncated,
  };
}"""

CHECK_SELECT_JS = """(selector) => {
  const sel = document.querySelector(selector);
  const rect = sel.getBoundingClientRect();
  const cs = getComputedStyle(sel);
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d');
  ctx.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
  let longest = '';
  let maxTextW = 0;
  for (const opt of sel.options) {
    const w = ctx.measureText(opt.text).width;
    if (w > maxTextW) { maxTextW = w; longest = opt.text; }
  }
  const padL = parseFloat(cs.paddingLeft) || 0;
  const padR = parseFloat(cs.paddingRight) || 0;
  const chevronAllowance = 22;
  return {
    width: rect.width,
    longest,
    requiredWidth: maxTextW + padL + padR + chevronAllowance,
  };
}"""


def test_bulk_bar_zero_load_flash_positioning_and_popovers(browser, seeded_lists):
    """Verify #701 across /assets, /contracts and /people at 390, 768, 1440 and 3840 px."""
    # 1. Zero initial-load flash across all three list pages
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="light", locale="en-GB")
    _route_client(ctx, seeded_lists)
    ctx.add_init_script(FLASH_PROBE)
    page = ctx.new_page()
    for path in ("/assets", "/contracts", "/people"):
        page.goto(f"http://testserver{path}")
        page.wait_for_timeout(300)
        flash = page.evaluate("window.__bulkFlash")
        assert not flash["seenVisible"], (path, flash)
        assert flash["maxOpacity"] == 0, (path, flash)
        assert flash["transitionsStarted"] == 0, (path, flash)
        assert flash["animationsStarted"] == 0, (path, flash)
        assert flash["framesChecked"] > 0, (path, flash)
        bar_state = page.evaluate("""() => {
          const bar = document.querySelector('.bulk-bar');
          const cs = getComputedStyle(bar);
          return { opacity: cs.opacity, visibility: cs.visibility, animations: bar.getAnimations().length };
        }""")
        assert bar_state == {"opacity": "0", "visibility": "hidden", "animations": 0}, (path, bar_state)
    ctx.close()

    # 2. Positioning & zero truncation with 3 rows ticked across breakpoints, themes, densities & panel states
    for width, theme, density in product((390, 768, 1440, 3840), ("light", "dark"), ("comfortable", "compact")):
        ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme, locale="en-GB")
        _route_client(ctx, seeded_lists)
        ctx.add_init_script(f"""
          localStorage.setItem('theme-choice', '{theme}');
          localStorage.setItem('density-choice', '{density}');
        """)
        page = ctx.new_page()
        for path in ("/assets", "/contracts", "/people"):
            page.goto(f"http://testserver{path}")
            page.evaluate("document.fonts.ready")
            boxes = page.locator("input[name='ids']")
            for i in range(3):
                boxes.nth(i).check()
            page.wait_for_timeout(250)

            res = page.evaluate(CHECK_BUTTONS_JS)
            assert res["barLeft"] >= res["mainLeft"] - 0.5, (path, width, theme, density, res)
            assert res["barRight"] <= res["innerWidth"] + 0.5, (path, width, theme, density, res)
            assert not res["pageOverflow"], (path, width, theme, density, res)
            assert res["truncated"] == [], (path, width, theme, density, res)

            if path == "/assets":
                # Open Change stage popover and check placement + #bulk-stage zero truncation
                trigger = page.locator("button.control-trigger[popovertarget='bulk-stage-menu']")
                trigger.click()
                panel = page.locator("#bulk-stage-menu")
                assert panel.evaluate("el => el.matches(':popover-open')")
                stage_check = page.evaluate(CHECK_SELECT_JS, "#bulk-stage")
                assert stage_check["width"] >= stage_check["requiredWidth"], (width, theme, density, stage_check)
                pop_rect = panel.evaluate("el => el.getBoundingClientRect().toJSON()")
                assert pop_rect["left"] >= res["mainLeft"] - 0.5, (width, theme, density, pop_rect, res)
                assert pop_rect["right"] <= res["innerWidth"] + 0.5, (width, theme, density, pop_rect, res)
                assert pop_rect["top"] >= 0 and pop_rect["bottom"] <= 900 + 0.5, (width, theme, density, pop_rect)
                page.keyboard.press("Escape")
                assert not panel.evaluate("el => el.matches(':popover-open')")

                # At desktop widths, verify toggling the collapsible sidebar panel keeps bulk bar inside <main>
                if width >= 1440:
                    page.locator("[data-panel-hide]").click()
                    page.wait_for_timeout(50)
                    collapsed = page.evaluate(CHECK_BUTTONS_JS)
                    assert collapsed["barLeft"] >= collapsed["mainLeft"] - 0.5, (width, "collapsed", collapsed)
                    assert collapsed["barRight"] <= collapsed["innerWidth"] + 0.5, (width, "collapsed", collapsed)
                    # Restore panel for next iteration
                    page.locator("[data-nav-toggle].menu-btn").click()
                    page.wait_for_timeout(50)
        ctx.close()


def test_bulk_bar_popovers_work_without_javascript(browser, seeded_lists):
    """Verify full no-JS fallback: bulk bar sits in flow and native popovertarget opens #bulk-stage-menu."""
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, java_script_enabled=False, locale="en-GB")
    _route_client(ctx, seeded_lists)
    page = ctx.new_page()
    page.goto("http://testserver/assets")
    bar = page.locator(".bulk-bar")
    assert bar.is_visible()
    page.locator("button.control-trigger[popovertarget='bulk-stage-menu']").click()
    assert page.locator("#bulk-stage").is_visible()
    assert page.locator("#bulk-stage-reason").is_visible()
    assert page.locator("button[formaction='/bulk/stage']").is_visible()
    ctx.close()
