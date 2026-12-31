"""Guards in the notification popover and the on-site password form (3.3.0, #400). Source checks: the browser part
needs a real browser, so these pin the rules the fixes rely on."""
from __future__ import annotations

from pathlib import Path

JS = Path(__file__).resolve().parents[1] / "app" / "static" / "js"


def _read(name: str) -> str:
    return (JS / name).read_text(encoding="utf-8")


def test_notification_panel_does_not_follow_a_redirect_to_the_login_page():
    source = _read("notifications.js")
    panel = source[source.index("function loadPanel"):source.index("function wireClear")]
    assert 'redirect: "manual"' in panel
    assert "opaqueredirect" in panel and "response.redirected" in panel
    assert "Your session has ended" in panel


def test_notification_panel_drops_stale_and_closed_answers():
    source = _read("notifications.js")
    assert "var mine = ++panelRequest;" in source
    assert "mine !== panelRequest || !open" in source
    # closing the panel invalidates a request still in flight
    assert "panelRequest++;" in source


def test_collector_form_has_an_in_flight_lock_and_resets_on_pageshow():
    source = _read("collector_secrets.js")
    assert 'form.getAttribute("data-collector-busy")' in source
    assert 'form.setAttribute("data-collector-busy", "1")' in source
    assert 'removeAttribute("data-collector-busy")' in source
    assert 'addEventListener("pageshow"' in source and "event.persisted" in source
    assert 'removeAttribute("data-collector-sealed")' in source


def test_collector_form_encrypts_every_field_before_touching_the_inputs():
    source = _read("collector_secrets.js")
    seal = source[source.index("async function sealAndSend"):source.index("function wire")]
    first_clear = seal.index('.value = "";')
    last_encrypt = seal.rindex("await encryptField")
    assert last_encrypt < first_clear
    assert seal.index("removeAttribute(\"name\")") > last_encrypt


# --- The D3 boundary (3.13.0, #542; DDR-034): vendored D3 v7 belongs to ee/intelligence's Explorer canvas alone. ---

_ROOT = Path(__file__).resolve().parents[1]
_APP = _ROOT / "app"
_EE = _ROOT / "ee"
_EE_EXPLORER_TEMPLATE = _EE / "intelligence" / "templates" / "explorer.html"
_EE_CANVAS_JS = _EE / "intelligence" / "static" / "js" / "explorer-canvas.js"
_EE_VENDOR = _EE / "intelligence" / "static" / "vendor"
_D3_LINK = "vendor/d3/"
_CANVAS_LINK = "js/explorer-canvas.js"


def test_d3_and_canvas_scripts_are_linked_only_by_the_explorer_template():
    linkers = set()
    for base in (_APP, _EE):
        if not base.is_dir():
            continue
        for path in base.rglob("*.html"):
            text = path.read_text(encoding="utf-8")
            if _D3_LINK in text or _CANVAS_LINK in text:
                linkers.add(path.relative_to(_ROOT).as_posix())
    if _EE.is_dir():
        assert linkers == {"ee/intelligence/templates/explorer.html"}
        explorer = _EE_EXPLORER_TEMPLATE.read_text(encoding="utf-8")
        assert "static_url('intelligence/vendor/d3/d3.min.js')" in explorer
        assert "static_url('intelligence/js/explorer-canvas.js')" in explorer
    else:
        assert linkers == set()


def test_no_other_script_or_python_file_references_d3():
    allowed = {_EE_CANVAS_JS.resolve()} if _EE.is_dir() else set()
    offenders = []
    js_roots = [JS]
    if _EE.is_dir():
        js_roots.extend(_EE.rglob("static/js"))
    for folder in js_roots:
        for path in folder.glob("*.js"):
            if path.resolve() in allowed:
                continue
            text = path.read_text(encoding="utf-8")
            if "d3." in text or "vendor/d3" in text or "window.d3" in text or "from 'd3" in text or 'from "d3' in text:
                offenders.append(path.relative_to(_ROOT).as_posix())
    assert offenders == []
    vendor_dir = _APP / "static" / "vendor"
    core_vendor = [p.name for p in vendor_dir.iterdir() if "d3" in p.name.lower()] if vendor_dir.is_dir() else []
    assert core_vendor == []
    if _EE.is_dir():
        ee_vendor = [p.name for p in _EE_VENDOR.iterdir() if "d3" in p.name.lower()]
        assert ee_vendor == ["d3"]


def test_the_canvas_keeps_its_no_script_companion():
    if not _EE.is_dir():
        return
    explorer = _EE_EXPLORER_TEMPLATE.read_text(encoding="utf-8")
    assert "data-xfallback" in explorer
