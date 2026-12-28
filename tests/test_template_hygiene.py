"""Whole-app template rules the Content-Security-Policy and autoescaping depend on."""

from __future__ import annotations

import re
from pathlib import Path
from tests.template_files import TemplateTree
from tests.test_design_guardrails import has_style_attribute

TEMPLATES = TemplateTree()
STATIC_JS = Path(__file__).resolve().parent.parent / "app" / "static" / "js"


def _templates():
    files = sorted(TEMPLATES.glob("*.html"))
    assert len(files) >= 25  # guard against the glob silently matching nothing
    return files


def test_no_inline_scripts_or_handlers():
    for path in _templates():
        text = path.read_text(encoding="utf-8")
        for tag in re.findall(r"<script\b[^>]*>", text, re.IGNORECASE):
            assert "src=" in tag, f"{path.name}: inline <script> (CSP blocks it): {tag}"
        assert not re.search(r"\son[a-z]+\s*=", text, re.IGNORECASE), f"{path.name}: inline event handler"
        assert "javascript:" not in text.lower(), f"{path.name}: javascript: URL"


def test_no_inline_styles():
    for path in _templates():
        text = path.read_text(encoding="utf-8")
        assert not has_style_attribute(text), f"{path.name}: inline style attribute"
        assert "<style" not in text.lower(), f"{path.name}: <style> block"


def test_no_safe_filter_or_autoescape_off():
    for path in _templates():
        text = path.read_text(encoding="utf-8")
        assert "|safe" not in text.replace(" ", ""), f"{path.name}: |safe"
        assert "autoescape false" not in text.replace("  ", " "), f"{path.name}: autoescape disabled"


def test_static_js_never_uses_innerhtml_or_eval():
    for path in sorted(STATIC_JS.glob("*.js")):
        text = path.read_text(encoding="utf-8")
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function", "document.write"):
            assert banned not in text, f"{path.name}: {banned}"
