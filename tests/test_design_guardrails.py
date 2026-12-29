"""Design guardrails (3.0.0, docs/DESIGN.md section 14): the mechanical rules that keep the layout as designed while
features are added. Each check reads the source; none needs a database.

Some checks are ratchets: the stylesheet still holds a few values from before the rules (the help figures' small type,
the code blocks' fixed dark palette, a white tile behind QR codes and logos). Their counts may go down, never up. When a
change removes some, lower the number here in the same change.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest
from jinja2 import Environment, nodes

from tests import css_checks
from tests.template_files import TemplateTree, template_name

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = TemplateTree()
CSS = (ROOT / "app" / "static" / "css" / "app.css").read_text()
CSS_AFTER_TOKENS = CSS[CSS.index("/* ---------- Base ----------"):]
EE_CSS_FILES = sorted((ROOT / "ee").rglob("static/css/*.css")) if (ROOT / "ee").is_dir() else []
EE_CSS = "\n".join(p.read_text(encoding="utf-8") for p in EE_CSS_FILES)

# The widths section 7 allows in @media (and nothing else).
ALLOWED_MEDIA_WIDTHS = {
    "max-width: 599.98px", "min-width: 600px",
    "max-width: 760px", "min-width: 761px",
    "max-width: 1023.98px", "min-width: 1024px",
    "min-width: 1440px", "min-width: 1800px",
}
# Ratchets: the counts at 3.0.0. They may only go down.
MAX_OKLCH_OUTSIDE_TOKENS = 23
MAX_HEX_COLOURS = 9
MAX_PX_FONT_SIZES = 33
# The sizes in rem and em from before they were checked (#760). Only take entries out: a new size uses --t-xs to --t-3xl.
OFF_SCALE_SIZES = [
    ".article :not(pre) > code: 0.86em",
    ".article h2: 1.375rem",
    ".article h2: 1.625rem",
    ".article h3: 1.1875rem",
    ".article: 1.0625rem",
    ".att__count: 1.375rem",
    ".help-head .page-head h1: 2.25rem",
    ".help-head .page-sub: 1.125rem",
    ".help-index__lede: 1.0625rem",
    ".notif-entry__link .notif-badge: 0.6875rem",
    ".palette__in input: 1.0625rem",
    ".path .mono, .path .tag: 0.92em",
    ".prose h2: 1.375rem",
    ".prose h3: 1.125rem",
    ".settings-nav__title: 1.375rem",
    "code: 0.86em",
]
# CSS variables a script sets that have neither a value in the stylesheet nor a fallback where they are used, each with
# the script that sets it (#751). There are none: give a new one a value or a fallback, so the page works without script.
RUNTIME_VARIABLES: dict[str, str] = {}


def _templates():
    """The pages' templates. exports/ holds documents WeasyPrint turns into PDF files, which carry their own print
    styles and are not pages of the app."""
    return sorted(p for p in TEMPLATES.rglob("*.html") if "exports" not in Path(template_name(p)).parts)


_STYLE_ATTRIBUTE = re.compile(r"(?<![\w:-])style\s*=", re.I)


def has_style_attribute(text: str) -> bool:
    """Check literal markup and Jinja strings, keeping style= arguments distinct (DDR-005)."""
    if re.search(r"""\{\{-?\s*['"]style['"]\s*-?\}\}\s*=""", text, re.I):
        return True
    # xmlattr converts mapping keys (including dict keywords) into actual attributes.
    if re.search(r"\|\s*xmlattr\b", text):
        tree = Environment().parse(text)
        for call in tree.find_all(nodes.Call):
            if isinstance(call.node, nodes.Name) and call.node.name == "dict":
                if any(arg.key.lower() == "style" for arg in call.kwargs):
                    return True
        for pair in tree.find_all(nodes.Pair):
            if isinstance(pair.key, nodes.Const) and str(pair.key.value).lower() == "style":
                return True
    if not _STYLE_ATTRIBUTE.search(text):
        return False
    for _, kind, value in Environment().lex(text):
        if kind in {"data", "string"} and _STYLE_ATTRIBUTE.search(value):
            return True
        # Component comments contain Jinja examples. Check their markup on the same terms.
        if kind == "comment" and has_style_attribute(value):
            return True
    return False


def test_templates_carry_no_inline_styles():
    offenders = []
    for path in _templates():
        text = path.read_text()
        if has_style_attribute(text) or "<style" in text.lower():
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"Inline styles or <style> blocks (DESIGN.md section 14, rule 3): {offenders}"


def test_templates_draw_no_navigation_of_their_own():
    """Breadcrumbs, sidebars and top bars belong to base.html and app/platform/services/nav.py (rules 1 and 2)."""
    banned = ('class="crumbs"', 'class="sidebar"', 'class="appbar"', 'class="rail"', 'class="panel-nav"',
              'class="phonebar"', 'class="settings-nav"')
    offenders = []
    for path in _templates():
        if path.name == "base.html":
            continue
        text = path.read_text()
        offenders += [f"{path.name}: {b}" for b in banned if b in text]
    assert not offenders, f"Navigation drawn in a template (DESIGN.md section 14, rules 1 and 2): {offenders}"


def test_pages_open_with_the_page_head_or_a_record_header():
    """Every page that extends base.html opens with page_head, record_header or the Home header (rule 1)."""
    heads = ("page_head", "record_header", 'class="topbar page-head"', 'class="dawn"', 'class="record"')
    offenders = []
    for path in _templates():
        text = path.read_text()
        if 'extends "base.html"' in text and not any(h in text for h in heads):
            offenders.append(path.name)
    assert not offenders, f"Pages without a page head (DESIGN.md section 7, page shapes): {offenders}"


def test_media_queries_use_only_the_breakpoints():
    widths = set()
    for query in re.findall(r"@media([^{]*)\{", CSS + "\n" + EE_CSS):
        widths.update(w.strip() for w in re.findall(r"\(((?:max|min)-width:[^)]*)\)", query))
    unknown = sorted(widths - ALLOWED_MEDIA_WIDTHS)
    assert not unknown, (f"Breakpoints outside DESIGN.md section 7: {unknown}. Use one of {sorted(ALLOWED_MEDIA_WIDTHS)} "
                         "or a container query on the page.")


def test_colours_come_from_the_tokens():
    assert not re.search(r"\brgba?\(", CSS + "\n" + EE_CSS), "rgb() in CSS: use a colour token (DESIGN.md section 14, rule 4)"
    oklch = len(re.findall(r"oklch\(", CSS_AFTER_TOKENS + "\n" + EE_CSS))
    assert oklch <= MAX_OKLCH_OUTSIDE_TOKENS, (
        f"{oklch} oklch() colours outside the token block (at most {MAX_OKLCH_OUTSIDE_TOKENS}): use a token")
    without_urls = re.sub(r"url\([^)]*\)", "", CSS + "\n" + EE_CSS)
    hexes = re.findall(r"#[0-9a-fA-F]{3,8}\b", without_urls)
    assert len(hexes) <= MAX_HEX_COLOURS, f"{len(hexes)} hex colours in CSS (at most {MAX_HEX_COLOURS}): use a token"


def test_type_sizes_come_from_the_scale():
    px_sizes = css_checks.pixel_sizes(CSS + "\n" + EE_CSS)
    assert len(px_sizes) <= MAX_PX_FONT_SIZES, (
        f"{len(px_sizes)} type sizes in px (at most {MAX_PX_FONT_SIZES}): use --t-xs to --t-3xl")


def test_type_sizes_in_rem_or_a_calculation_are_on_the_scale_too():
    """#760: a size off the scale used to pass when it was written in rem, em or calc() instead of px."""
    found = Counter(css_checks.off_scale_sizes(CSS + "\n" + EE_CSS))
    added = sorted((found - Counter(OFF_SCALE_SIZES)).elements())
    assert not added, f"Type sizes off the scale (DESIGN.md section 4): {added}. Use --t-xs to --t-3xl"
    removed = sorted((Counter(OFF_SCALE_SIZES) - found).elements())
    assert not removed, f"No longer in app.css, so take them out of OFF_SCALE_SIZES: {removed}"


SCALE_CSS = """:root { --t-xs: 0.75rem; --t-md: 0.9375rem; --t-xl: 1.25rem; }
:root[data-density="compact"] { --t-md: 0.875rem; }
"""


@pytest.mark.parametrize("size", [
    "font-size: 0.6875rem", "font-size: 0.86em", "font-size: 90%", "font-size: 2vw", "font-size: small",
    "font-size: calc(11rem / 16)", "font-size: calc(var(--t-xl) * 1.1)", "font-size: calc(var(--t-md) + 1px)",
    "font-size: clamp(0.75rem, 2vw, 1.25rem)", "font-size: max(var(--t-xs), 0.7rem)", "font-size: var(--other)",
    "font: 600 0.6875rem/1 serif", "font: italic 600 calc(11px * 1)/1 serif", "font: 600 0.7rem serif",
])
def test_an_off_scale_size_is_found_however_it_is_written(size):
    found = css_checks.off_scale_sizes(SCALE_CSS + f"@media (min-width: 600px) {{ .card b {{ {size}; }} }}")
    assert len(found) == 1 and found[0].startswith(".card b: "), found


@pytest.mark.parametrize("size", [
    "font-size: var(--t-xs)", "font-size: var(--t-md, 11px)", "font-size: 0.75rem",
    "font-size: calc(var(--t-xl) * 0.6)", "font-size: calc(0.5rem + 4px)", "font-size: max(var(--t-xs), var(--t-md))", "font-size: inherit",
    "font: 400 var(--t-md)/1.5 var(--font)", "font: inherit", "line-height: 1.1rem",
    "font-size: 11px",  # counted by the limit on sizes in px
])
def test_a_size_on_the_scale_is_not_reported(size):
    assert css_checks.off_scale_sizes(SCALE_CSS + f".card b {{ {size}; }} /* i {{ font-size: 1.1rem }} */") == []


def test_every_way_of_writing_a_px_size_counts_towards_the_limit():
    css = "a { font-size: 11px } b { font: 600 11px/1 serif } i { font: italic 600 11px serif } p { font-size: 1rem }"
    assert css_checks.pixel_sizes(css) == ["a: 11px", "b: 11px", "i: 11px"]


def test_only_page_and_record_titles_reduce_to_one_and_a_half_rem_on_a_narrow_screen():
    rule = "@media (max-width: %s) { %s { font-size: 1.5rem; } }"
    for width in ("760px", "599.98px"):
        assert css_checks.off_scale_sizes(SCALE_CSS + rule % (width, ".page-head h1, .record h1")) == []
    for width, selector in (("1023.98px", ".page-head h1"), ("760px", ".card p"), ("760px", ".record h1, .card p")):
        assert css_checks.off_scale_sizes(SCALE_CSS + rule % (width, selector)) == [f"{selector}: 1.5rem"]


def test_every_css_variable_has_a_value_or_a_fallback():
    """#751: a property that uses a variable nothing sets is dropped without a word."""
    missing = css_checks.unresolved_variables(CSS + "\n" + EE_CSS, RUNTIME_VARIABLES)
    assert not missing, f"CSS variables with no value and no fallback: {missing}"


def test_an_unresolved_variable_is_reported_with_its_rule():
    css = """:root { --s4: 16px; }
@media (max-width: 599.98px) {
  .menu { max-height: calc(100dvh - var(--s4) - var(--s16)); }
}
.late { gap: var(--a, var(--b)); --c: var(--d); }
/* :root { --s16: 64px; --b: 1px; --d: 1px; } */"""
    assert css_checks.unresolved_variables(css) == [
        "line 3, .menu { max-height }: --s16", "line 5, .late { gap }: --b", "line 5, .late { --c }: --d"]


@pytest.mark.parametrize("css", [
    ".a { gap: var(--x, 4px); }", ".a { gap: var(--x,); }", ":root { --s4: 1px; } .a { gap: var(--x, var(--s4)); }",
    ".qry { --soft: red; } .qry .row { color: var(--soft); }",  # set by a narrower rule
    "@media print { .qry { --soft: red; } } .qry .row { color: var(--soft); }",
    '@property --ln { syntax: "<number>"; inherits: true; initial-value: 0; } .a { opacity: var(--ln); }',
    "@keyframes draw { from { --o: 1; } to { --o: 0; } } .a { opacity: var(--o); }",
    '.a::before { content: "var(--x)"; } /* var(--x) */',
])
def test_a_fallback_a_scoped_value_and_a_registered_property_all_count(css):
    assert css_checks.unresolved_variables(css) == []


def test_a_runtime_variable_has_to_be_documented():
    css = ".tip { left: var(--tip-left); }"
    assert css_checks.unresolved_variables(css) == ["line 1, .tip { left }: --tip-left"]
    assert css_checks.unresolved_variables(css, {"--tip-left": "app.js"}) == []
    scripts = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "app" / "static" / "js").glob("*.js"))
    assert all(name in scripts for name in RUNTIME_VARIABLES)


def test_the_sizing_tokens_and_both_densities_exist():
    for token in ("--bar-h", "--ctl-h", "--ctl-h-sm", "--row-h", "--menu-row", "--page-pad", "--card-pad", "--gap",
                  "--rail-w", "--panel-w", "--settings-w"):
        assert re.search(rf"{token}:\s", CSS), token
    compact = CSS[CSS.index(':root[data-density="compact"]'):]
    compact = compact[:compact.index("}")]
    for token in ("--bar-h", "--ctl-h", "--row-h", "--menu-row", "--page-pad", "--card-pad", "--gap"):
        assert token in compact, f"compact density does not set {token}"


def test_controls_take_their_height_from_the_tokens():
    """Buttons, fields and table rows read the density tokens, so Compact changes them all."""
    assert re.search(r"\.btn, :where\(button\) \{[^}]*min-height: var\(--ctl-h\)", CSS)
    assert re.search(r'input\[type="text"\][^{]*\{[^}]*min-height: var\(--ctl-h\)', CSS)
    assert "table.list td { height: var(--row-h)" in CSS


def test_every_submit_button_has_a_class():
    """After 3.19.1: a submit button with no class took the page's ink on the primary's violet. A segmented control's
    buttons (aria-pressed, styled by .seg) are the one exception."""
    bare = []
    for path in TEMPLATES.rglob("*.html"):
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(r"<button\b((?:\{%.*?%\}|\{\{.*?\}\}|\"[^\"]*\"|'[^']*'|[^>\"'{]|\{)*)>", source, re.S):
            attributes = match.group(1)
            if re.search(r'type="(button|reset)"', attributes) or "aria-pressed" in attributes:
                continue
            if not re.search(r"(?<![-\w])class\s*=", attributes):
                bare.append(f"{template_name(path)}:{source.count(chr(10), 0, match.start()) + 1}")
    assert not bare, bare


def test_a_button_with_no_class_takes_the_primary_text_colour():
    """The element reset gives buttons the inherited ink and outranks the weightless :where(button)."""
    assert CSS.index("button, input, select, textarea { font: inherit; color: inherit; }") < CSS.index(
        "button:where(:not([class])) { color: var(--on-accent); }")
