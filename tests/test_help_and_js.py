"""Help pages, tooltips and small regression guards for the static JavaScript."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from lxml.html import document_fromstring

from app.help_text import FIELD_HELP
from app.platform.routes.help import PAGES
from tests.html_query import one, text
from tests.template_files import TemplateTree

JS = Path(__file__).resolve().parent.parent / "app" / "static" / "js"
TEMPLATES = TemplateTree()


def test_every_help_page_renders(admin_client):
    index = admin_client.get("/help")
    assert index.status_code == 200
    cards = [ul for ul in document_fromstring(index.text).iter("ul") if "help-cards" in ul.classes]
    for slug, (title, _summary) in PAGES.items():
        if slug == "backups-telemetry":
            title = "Backups"
        link = one([a for card in cards for a in card.iter("a") if a.get("href") == f"/help/{slug}"], slug)
        assert text(one(link.xpath(".//h2"), slug)) == title
        page = admin_client.get(f"/help/{slug}")
        assert page.status_code == 200, slug
        assert title in page.text


def test_unknown_help_page_is_404(admin_client):
    assert admin_client.get("/help/../../etc/passwd").status_code == 404
    assert admin_client.get("/help/nope").status_code == 404


def test_help_needs_sign_in(client):
    r = client.get("/help/getting-started")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_tooltips_render_with_unique_described_text(admin_client):
    # DDR-021: forms give help under the field, so the "i" tooltip is now met only beside a page title.
    page = admin_client.get("/suppliers").text
    doc = document_fromstring(page)
    button = one(doc.xpath("//button[@aria-describedby='tip-page_suppliers']"), "page help")
    tip = one(doc.xpath("//*[@id='tip-page_suppliers']"), "page tooltip")
    assert tip.get("role") == "tooltip" and text(tip) == FIELD_HELP["page_suppliers"]
    assert button.get("aria-describedby") == tip.get("id")
    form = admin_client.get("/assets/new").text
    assert "tip-btn" not in form and "Needs a lawful basis, and may need a DPIA." in form


def test_field_help_has_no_dashes_or_blank_entries():
    for key, text in FIELD_HELP.items():
        assert text.strip(), key
        assert "\u2014" not in text and "\u2013" not in text, key


def test_quick_add_buttons_are_revealed_on_load_not_on_click():
    """Regression: the buttons are rendered hidden; un-hiding them inside their own click handler meant they never appeared."""
    src = (JS / "quick-add.js").read_text(encoding="utf-8")
    block = src[src.index('querySelectorAll("[data-quick-add]")'):]
    assert block.index("button.hidden = false") < block.index('button.addEventListener("click"')


def test_asset_form_labels_are_looked_up_by_category():
    """Regression: CATEGORY_FIELD_LABELS is {category: {field: label}}; indexing it by field never relabelled anything."""
    src = (JS / "asset-form.js").read_text(encoding="utf-8")
    assert "(form.fieldLabels || {})[category]" in src


def test_form_pages_have_unique_element_ids(admin_client, make_asset):
    """Duplicate ids break label/for, aria-describedby and the JS that looks elements up by id."""
    asset = make_asset(category="cloud_service")
    for path in ("/assets/new", "/assets/new?category=cloud_service", f"/assets/{asset.id}/edit",
                 "/requests/new", "/suppliers/new", "/locations/new", "/freshservice", "/admin/users/new", "/"):
        html = admin_client.get(path).text
        dupes = [i for i, n in Counter(document_fromstring(html).xpath("//@id")).items() if n > 1]
        assert dupes == [], f"{path}: duplicate ids {dupes}"
