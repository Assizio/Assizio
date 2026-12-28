"""Help pages with figures (2.31.0): the help layout, "On this page", figures, the Staff level's two pages.

Core's tests. Those that need ee/ are in ee/tests/test_help_pages.py.
"""

from __future__ import annotations

import re

from lxml.html import document_fromstring
from markupsafe import Markup

from app.platform.routes.help import PAGES, STAFF_PAGES
from app.platform.services.help_sections import sections
from tests.html_query import one, text  # noqa: F401


def test_sections_wrap_each_heading_and_keep_the_plain_heading():
    doc = sections(Markup("<p>Intro</p>\n<h2>First part</h2>\n<p>One</p>\n<h2>Second &amp; last</h2>\n<p>Two</p>\n"))
    html = str(doc["html"])
    assert html.startswith("<p>Intro</p>")
    assert '<section class="hsec" id="s-first-part">\n<h2>First part</h2>' in html
    assert '<section class="hsec" id="s-second-last">\n<h2>Second &amp; last</h2>' in html
    assert html.count("<section") == html.count("</section>") == 2
    assert [anchor for anchor, _ in doc["toc"]] == ["s-first-part", "s-second-last"]
    assert str(doc["toc"][1][1]) == "Second &amp; last"


def test_sections_give_repeated_headings_their_own_ids_and_handle_no_headings():
    doc = sections(Markup("<h2>Notes</h2><p>a</p><h2>Notes</h2><p>b</p>"))
    assert [anchor for anchor, _ in doc["toc"]] == ["s-notes", "s-notes-2"]
    plain = sections(Markup("<p>Only a paragraph</p>"))
    assert plain["toc"] == [] and str(plain["html"]) == "<p>Only a paragraph</p>"


def test_code_blocks_carry_the_command_and_a_hidden_copy_button():
    # No help page shows a command any more (#179), but the macro stays for the next one that needs it.
    from app.templating import build_templates
    env = build_templates("Assizio").env
    html = env.from_string('{% from "_macros.html" import code_block %}'
                           '{% call code_block("Label") %} echo hi {% endcall %}').render()
    block = one(document_fromstring(html).find_class("code"), "code block")
    assert one(block.xpath(".//pre/code"), "command").text_content() == "echo hi"
    button = one(block.xpath(".//button[@data-copy]"), "copy button")
    assert button.get("type") == "button" and "code__copy" in button.classes and "hidden" in button.attrib


def test_callouts_are_notes_or_warnings(admin_client):
    page = admin_client.get("/help/signing-in").text
    warnings = document_fromstring(page).xpath("//*[@role='note']")
    assert any({"callout", "callout--warn"} <= set(note.classes)
               and text(note).startswith("Keep at least one break-glass admin") for note in warnings)
    notes = document_fromstring(admin_client.get("/help/email").text).xpath("//*[@role='note']")
    assert any("callout" in note.classes and "callout--warn" not in note.classes for note in notes)


def test_next_cards_link_to_other_help_pages(admin_client):
    page = admin_client.get("/help/lifecycle").text
    section = one(document_fromstring(page).xpath("//section[@id='s-next']"), "Next")
    assert {"hsec", "help-next"} <= set(section.classes)
    assert [a.get("href") for a in section.iter("a")] == ["/help/ownership", "/help/connectors", "/help/iso27001"]


def test_the_wording_follows_the_screens(admin_client):
    started = admin_client.get("/help/getting-started").text
    assert "Red tiles" not in started and "Dashboard" not in started
    assert "Under Needs attention it lists what is overdue" in started
    for slug in PAGES:
        page = admin_client.get(f"/help/{slug}").text
        main = one(document_fromstring(page).xpath("//main[@id='main']"), slug)
        # 3.10.0 (#520 Slice 1A): Governance is a menu pillar again, so the help pages may name it.
        # 2.48.0: Home is the dashboard, so the Using the register page names it; the older pages do not.
        if slug != "using":
            source = re.search(r"<main\b.*?</main\s*>", page, re.I | re.S)
            assert source and "dashboard" not in source.group().lower() and "dashboard" not in text(main).lower(), slug
    portal = document_fromstring(admin_client.get("/help/portal").text)
    details = one([em for em in portal.xpath("//p/em") if text(em) == "Device details"], "Device details")
    assert details.xpath("string(preceding-sibling::node()[1])").rstrip().endswith("under")
    assert " ".join((details.tail or "").split()).startswith("on each card a short summary")


def _staff_links(page):
    doc = document_fromstring(page)
    one(doc.xpath("//main[@id='main']"), "Staff help")
    # Check disclosures throughout the response, including links outside the article.
    allowed = {f"/help/{slug}" for slug in STAFF_PAGES}
    assert set(re.findall(r'href="(/help/[a-z0-9-]+)"', page)) <= allowed
    assert set(doc.xpath("//@href[starts-with(., '/help/')]")) <= allowed
    return {href.removeprefix("/help/") for href in doc.xpath("//a/@href[starts-with(., '/help/')]")}


def test_staff_see_only_their_two_pages_in_the_help_layout(app, db):
    from tests.test_portal_pages import _signed_in, _staff  # noqa: PLC0415  (the portal tests' Staff sign-in)

    client = _signed_in(app, _staff(db))
    for slug in STAFF_PAGES:
        page = client.get(f"/help/{slug}").text
        linked = _staff_links(page)
        assert linked <= set(STAFF_PAGES), (slug, linked)
        assert "/help/categories" not in page and "/help/ownership" not in page
    index = client.get("/help").text
    assert _staff_links(index) == set(STAFF_PAGES)


def test_the_user_form_says_a_role_change_applies_on_the_next_page(admin_client):
    """#275: the role is read on every page, so a change does not wait for the next sign-in."""
    text = admin_client.get("/admin/users/new").text
    assert "applies on the next page the person opens" in text and "next sign-in." not in text.split("Role")[1][:200]


def test_no_help_page_skips_a_heading_level(admin_client):
    """After 3.19.1: the headings inside the drawn screens were H4 straight under an H2."""
    for slug in PAGES:
        main = one(document_fromstring(admin_client.get(f"/help/{slug}").text).xpath("//main[@id='main']"), slug)
        levels = [int(node.tag[1]) for node in main.iter("h1", "h2", "h3", "h4", "h5", "h6")]
        skips = [(before, after) for before, after in zip([1, *levels], levels) if after > before + 1]
        assert not skips, (slug, skips)
