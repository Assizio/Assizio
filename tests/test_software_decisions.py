"""Recorded software decisions (next review, personal data, AI use), the decision form, People and the list columns."""

from dataclasses import replace
from datetime import date, timedelta

import pytest
from lxml.html import document_fromstring
from sqlalchemy import select

from app.connectors.services import software_catalogue as catalogue
from app.models import Asset, AuditEvent, SoftwareDecision
from app.register.services import software_query
from tests.html_query import text  # noqa: F401
from tests.test_side_panels_pages import _client, _user  # noqa: F401
from tests.test_supplier_policy import mapped, save  # noqa: F401


def key_of(db, scope, title):
    return next(p.key for p in software_query.products(db, scope) if p.title == title)


def test_decide_records_details_and_audits(db):
    _, scope, _ = mapped(db, names=("Writer",))
    key = key_of(db, scope, "Writer")
    when = date.today() + timedelta(days=365)
    row = catalogue.decide(db, scope, key, "approved", next_review=when, personal_data="yes", ai_use="feature",
                           notes="  Reviewed  ", actor="reviewer@example.test")
    assert (row.decision, row.next_review, row.personal_data, row.ai_use, row.notes) == (
        "approved", when, "yes", "feature", "Reviewed")
    assert row.decided_by == "reviewer@example.test" and row.decided_at and not row.needs_review
    event = db.scalars(select(AuditEvent).where(AuditEvent.entity_type == "software_decision")).one()
    assert event.actor == "reviewer@example.test" and "approved" in event.summary
    # A later decision replaces the details; None means not assessed.
    row = catalogue.decide(db, scope, key, "denied", actor="reviewer@example.test")
    assert (row.decision, row.next_review, row.personal_data, row.ai_use, row.notes) == ("denied", None, None, None, None)
    assert db.query(SoftwareDecision).count() == 1


def test_decide_keeps_its_guards(db):
    _, scope, _ = mapped(db, names=("Writer",))
    key = key_of(db, scope, "Writer")
    with pytest.raises(PermissionError):
        catalogue.decide(db, replace(scope, review=False), key, "approved")
    with pytest.raises(ValueError):
        catalogue.decide(db, scope, "not-a-product", "approved")
    for bad in (dict(personal_data="maybe"), dict(ai_use="some"), dict(next_review="2030-01-01"),
                dict(notes="x" * 2001)):
        with pytest.raises(ValueError):
            catalogue.decide(db, scope, key, "approved", **bad)
    with pytest.raises(ValueError):
        catalogue.decide(db, scope, key, "maybe")
    assert db.query(SoftwareDecision).count() == 0


def test_decision_form_permission_csrf_validation_and_success(db, admin_client, app):
    _, scope, _ = mapped(db, names=("Writer",))
    key = key_of(db, scope, "Writer")
    page = admin_client.get(f"/software/{key}")
    doc = document_fromstring(page.text)
    form = doc.xpath(f"//form[contains(@action, '/software/{key}/decision')]")
    assert form and doc.xpath("//section[@id='decision']//select[@name='personal_data']")
    default = (date.today() + timedelta(days=365)).isoformat()
    assert doc.xpath("//input[@name='next_review']/@value") == [default]
    path = f"/software/{key}/decision?company_id={scope.company}"
    data = dict(decision="approved", next_review=default, personal_data="yes", ai_use="service", notes="Fine")
    assert admin_client.post(path, data=data).status_code == 403  # no CSRF token
    bad = admin_client.post(path, data={**data, "csrf_token": admin_client.csrf_token,
                                        "next_review": "soon", "ai_use": "lots"})
    assert bad.status_code == 422 and "Enter the next review as a date." in bad.text
    assert db.query(SoftwareDecision).count() == 0
    ok = admin_client.post(path, data={**data, "csrf_token": admin_client.csrf_token})
    assert ok.status_code == 303 and ok.headers["location"].endswith("#decision")
    db.expire_all()
    row = db.query(SoftwareDecision).one()
    assert (row.decision, row.personal_data, row.ai_use, row.notes) == ("approved", "yes", "service", "Fine")
    assert "Software decision saved." in admin_client.get(f"/software/{key}").text
    # Someone who cannot decide sees the facts, not the form, and cannot post.
    viewer = _client(app, _user(db, "viewer"))
    facts = viewer.get(f"/software/{key}")
    assert facts.status_code == 200 and "<form method=\"post\" action=\"/software/" + key + "/decision" not in facts.text
    assert "Personal data" in facts.text and "AI service" in facts.text
    assert viewer.post(path, data={**data, "csrf_token": viewer.csrf_token}).status_code == 403


def test_list_columns_people_review_and_decide_link(db, admin_client):
    _, scope, _ = mapped(db, names=("Writer", "Runtime", "Calendar"))
    writer, calendar = key_of(db, scope, "Writer"), key_of(db, scope, "Calendar")
    asset = db.query(Asset).first()
    person = _user(db, "viewer")
    asset.assigned_user_id = person.id
    db.commit()
    today = date.today()
    save(db, scope, "product", "approved", ["Writer"])
    catalogue.decide(db, scope, writer, "approved", next_review=today - timedelta(days=5), personal_data="yes",
                     ai_use="service", actor="r@example.test")
    db.commit()
    products = {p.title: p for p in software_query.products(db, scope)}
    assert products["Writer"].people == 1 and products["Writer"].devices
    page = document_fromstring(admin_client.get("/software").text)
    headers = [text(th) for th in page.xpath("//table[contains(@class,'sw-table')]//th")]
    assert headers[:6] == ["Product", "Decision", "Flags", "People", "Devices", "Review"]
    row = next(tr for tr in page.xpath("//table[contains(@class,'sw-table')]//tr[td]") if "Writer" in text(tr))
    cells = [text(td) for td in row.xpath("./td")]
    assert cells[1].startswith("Approved") and "PII" in cells[2] and "AI" in cells[2]
    assert cells[3] == "1" and cells[5] == "Overdue 5d" and cells[6].startswith("Open")
    other = next(tr for tr in page.xpath("//table[contains(@class,'sw-table')]//tr[td]") if "Calendar" in text(tr))
    action = other.xpath(".//a[contains(@class,'btn')]")[0]
    assert text(action).startswith("Decide") and action.get("href").endswith("#decision")
    # Installed shares Discovered's dataset; every tab but SaaS counts it.
    tabs = {text(a).rsplit(" ", 1)[0]: text(a).rsplit(" ", 1)[1] for a in page.xpath("//nav[contains(@class,'sw-tabs')]/a")
            if text(a)[-1:].isdigit()}
    assert tabs["Installed"] == tabs["Discovered"] == "3" and tabs["Approved"] == "1"
    assert admin_client.get("/api/v1/software").json()["items"][0]["people"] in (0, 1)
    csv = admin_client.get("/software.csv?columns=title,people,flags,review")
    assert csv.status_code == 200 and "PII, AI" in csv.text and (today - timedelta(days=5)).isoformat() in csv.text
    assert calendar


def test_no_decision_is_kept_apart_from_needs_review(db, admin_client):
    """#628: a product nobody has decided on shows a quiet "No decision"; one sent back shows "Needs review"."""
    _, scope, _ = mapped(db, names=("Writer", "Calendar"))
    row = catalogue.decide(db, scope, key_of(db, scope, "Writer"), "approved", actor="r@example.test")
    row.needs_review = True
    db.commit()
    page = document_fromstring(admin_client.get("/software").text)
    badges = {text(tr.xpath("./td")[0]).split()[0]: tr.xpath("./td")[1].xpath(".//span[contains(@class,'badge')]")[0]
              for tr in page.xpath("//table[contains(@class,'sw-table')]//tr[td]")}
    assert text(badges["Calendar"]) == "No decision" and "muted" in badges["Calendar"].get("class")
    assert text(badges["Writer"]) == "Needs review" and "warn" in badges["Writer"].get("class")
    product = document_fromstring(admin_client.get(f"/software/{key_of(db, scope, 'Calendar')}").text)
    assert "No decision" in text(product.xpath("//main")[0]) and "Needs review" not in text(product.xpath("//main")[0])
