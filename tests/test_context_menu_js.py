"""Pure Node tests and static security checks for app/static/js/context-menu.js (DDR-033, issue 629)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "context-menu.js"
ORIGIN = "https://register.example.test"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")

RUNNER = """
const api = require(process.argv[1]);
const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = cases.map(([fn, args]) => {
  const value = typeof api[fn] === 'function' ? api[fn](...args) : api[fn];
  return value === undefined ? null : value;
});
process.stdout.write(JSON.stringify(out));
"""


def _run(cases: list) -> list:
    done = subprocess.run(["node", "-e", RUNNER, str(SCRIPT)], input=json.dumps(cases), capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_should_intercept_preserves_native_menu_in_inputs_selection_dialogs_and_shift():
    cases = [
        ["shouldIntercept", [{"shiftKey": False, "isEditableTarget": False, "hasDialogOpen": False, "selectionText": ""}]],
        ["shouldIntercept", [{"shiftKey": False, "isEditableTarget": False, "hasDialogOpen": False, "selectionText": "   "}]],
        ["shouldIntercept", [{"shiftKey": True, "isEditableTarget": False, "hasDialogOpen": False, "selectionText": ""}]],
        ["shouldIntercept", [{"shiftKey": False, "isEditableTarget": True, "hasDialogOpen": False, "selectionText": ""}]],
        ["shouldIntercept", [{"shiftKey": False, "isEditableTarget": False, "hasDialogOpen": True, "selectionText": ""}]],
        ["shouldIntercept", [{"shiftKey": False, "isEditableTarget": False, "hasDialogOpen": False, "selectionText": "LAP-014"}]],
        ["shouldIntercept", [None]],
    ]
    assert _run(cases) == [True, True, False, False, False, False, False]


def test_safe_action_url_accepts_only_same_origin_paths():
    good = [
        "/assets/12",
        "/assets/12/edit",
        "/explore/asset/12?direction=downstream",
        "/suggestions?q=LAP-014",
        f"{ORIGIN}/people/7",
    ]
    bad = [
        "",
        "javascript:alert(1)",
        "data:text/html,<script>",
        "https://evil.example/assets/12",
        "//evil.example/assets/12",
        "https://user:pass@register.example.test/assets/12",
    ]
    results = _run([["safeActionUrl", [href, ORIGIN]] for href in good + bad])
    assert results[:len(good)] == [
        "/assets/12",
        "/assets/12/edit",
        "/explore/asset/12?direction=downstream",
        "/suggestions?q=LAP-014",
        "/people/7",
    ]
    assert results[len(good):] == [None] * len(bad)


def test_clamp_menu_pos_stays_inside_viewport_and_clear_of_sidebar():
    cases = [
        # Normal click well inside desktop viewport
        ["clampMenuPos", [500, 300, 220, 200, 1440, 900, 254]],
        # Click near left edge behind desktop sidebar: pushed right of sidebar + 8px pad
        ["clampMenuPos", [120, 300, 220, 200, 1440, 900, 254]],
        # Click near bottom-right corner: clamped inside viewport with 8px margin
        ["clampMenuPos", [1400, 880, 220, 200, 1440, 900, 254]],
        # Phone viewport (no desktop sidebar) near right/bottom edge
        ["clampMenuPos", [360, 860, 220, 200, 390, 900, 0]],
    ]
    normal, left, corner, phone = _run(cases)
    assert normal == {"x": 500, "y": 300}
    assert left["x"] >= 262 and left["y"] == 300
    assert corner["x"] + 220 <= 1440 - 8 and corner["y"] + 200 <= 900 - 8
    assert phone["x"] >= 8 and phone["x"] + 220 <= 390 - 8 and phone["y"] + 200 <= 900 - 8


def test_context_menu_script_uses_no_unsafe_dom_sinks():
    src = SCRIPT.read_text(encoding="utf-8")
    for forbidden in (r"\.innerHTML\b", r"\.outerHTML\b", r"insertAdjacentHTML", r"\beval\s*\(", r"new\s+Function\b"):
        assert not re.search(forbidden, src), f"forbidden DOM sink {forbidden} in context-menu.js"
