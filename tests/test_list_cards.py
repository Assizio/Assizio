"""DDR-018: lists of records on a phone. The People list is the first example: the table is marked is-cards, each
row names its title cell, and card_cells adds a chip only when it needs attention and the facts in words. The CSS
shows the card (Comfortable) or the two-line row (Compact) at 760 px and below; the desktop table is unchanged.
"""
from __future__ import annotations

from lxml.html import document_fromstring

from app.models import User
from tests.html_query import one, text


def _person(db, email, **kw):
    user = User(email=email, display_name=email.split("@")[0].title(), role="staff", is_active=True,
                department="Finance", **kw)
    db.add(user)
    db.commit()
    return user


def _row(doc, name):
    link = one(doc.xpath("//table[contains(@class,'is-cards')]//td[@data-card='title']/a[normalize-space()=$n]", n=name), name)
    return link.getparent().getparent()


def test_the_people_list_is_marked_for_phone_cards(admin_client, db):
    _person(db, "dana@example.test")
    doc = document_fromstring(admin_client.get("/people").text)
    table = one(doc.xpath("//table[contains(@class,'list') and contains(@class,'is-cards')]"), "people table")
    rows = table.xpath("./tbody/tr")
    assert rows and all(len(r.xpath("./td[@data-card='title']")) == 1 for r in rows)
    assert all(len(r.xpath("./td[@data-card='actions']")) == 1 for r in rows)


def test_the_card_says_its_facts_in_words(admin_client, db):
    _person(db, "dana@example.test")
    row = _row(document_fromstring(admin_client.get("/people").text), "Dana")
    summary = one(row.xpath("./td[contains(@class,'card-summary')]"), "summary")
    assert text(one(summary.find_class("card-sub"), "sub")) == "dana@example.test"
    assert text(one(summary.find_class("card-facts"), "facts")) == "Finance · Staff: own items only · 0 assets"


def test_the_chip_shows_only_when_the_entra_account_needs_attention(admin_client, db):
    _person(db, "on@example.test", entra_account_state="enabled")
    _person(db, "off@example.test", entra_account_state="disabled")
    doc = document_fromstring(admin_client.get("/people").text)
    assert not _row(doc, "On").xpath("./td[contains(@class,'card-chip')]//span")
    chip = one(_row(doc, "Off").xpath("./td[contains(@class,'card-chip')]//span[contains(@class,'badge')]"), "chip")
    assert text(chip) == "Entra account off" and "warn" in chip.classes


def test_the_row_menu_repeats_the_row_actions(admin_client, db):
    person = _person(db, "dana@example.test")
    row = _row(document_fromstring(admin_client.get("/people").text), "Dana")
    menu = one(row.xpath(".//*[contains(@class,'more-menu__panel')]"), "row menu")
    assert menu.xpath(".//a[@href=$u]", u=f"/people/{person.id}/edit")
    delete = one(menu.xpath(".//form[@action=$u]", u=f"/people/{person.id}/delete"), "delete form")
    assert delete.get("data-confirm") and delete.xpath(".//input[@name='csrf_token']")
