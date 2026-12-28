"""Task C2: software request pages — list, record, edit, detail and create-asset.

The routes reuse the service layer from app/collaboration/services/requests.py; these tests
exercise the pages end to end through the test client (redirects not followed).
"""
from __future__ import annotations

import json
from datetime import date

import pytest
from lxml.html import document_fromstring, tostring

from app.collaboration.services import requests as request_service
from app.constants import REVIEW_STAGES
from app.models import Asset, AuditEvent, CustomRole, SoftwareRequest, User
from app.register.services import tags
from tests.html_query import one, text
from tests import paid_rows

pytestmark = pytest.mark.usefixtures("modules_on")  # 3.10.0 (#520): these pages belong to optional modules

STAGES = list(REVIEW_STAGES)


def _signed_in(client, db, email: str, display_name: str, role: str):
    """Sign a fresh user in through the test-only endpoint; stash their CSRF token."""
    user = User(email=email, display_name=display_name, role=role, is_active=True)
    db.add(user)
    db.commit()
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.fixture()
def viewer_client(client, db):
    return _signed_in(client, db, "viewer@example.test", "Vera Viewer", "viewer")


@pytest.fixture()
def editor_client(client, db):
    return _signed_in(client, db, "editor@example.test", "Eddie Editor", "editor")


def base_form(**overrides) -> dict:
    """A fully valid request form (approved, all reviews approved)."""
    form = {
        "application_name": "Contoso Billing",
        "fs_ticket": "SR-12345",
        "fs_url": "https://example.freshservice.com/requests/12345",
        "application_type": "web_saas",
        "version_required": "",
        "description": "Billing platform for customer invoices.",
        "purpose": "Customer invoicing and payment capture.",
        "requester_email": "asker@example.test",
        "application_owner": "Jane Doe",
        "owner_id": "",
        "deployment": "Vendor cloud",
        "cost": "1200",
        "currency": "GBP",
        "needed_by": "2026-12-01",
        "contract_term": "12 months",
        "supplier_id": "",
        "company_is_supplier": "no",
        "data_types_processed": "Customer contact details",
        "data_types_collected": "email address, postal address",
        "contains_personal_data": "yes",
        "data_storage": "Vendor cloud",
        "data_location": "UK South",
        "retained_for_contract": "yes",
        "data_retention": "Duration of contract plus 30 days",
        "ai_used": "no",
        "dpia_required": "no",
        "grc_reference": "",
        "decision": "approved",
        "decision_date": "2026-11-19",
        "decided_by": "Chief Information Officer",
        "conditions": "",
        "asset_id": "",
    }
    form.update(overrides)
    return form


def review_fields(stage: str, **overrides) -> dict:
    fields = {"outcome": "approved", "reviewer": "Reviewer", "date": "2026-11-10", "reference": "", "notes": ""}
    fields.update(overrides)
    return {f"review_{stage}_{part}": value for part, value in fields.items()}


def all_reviews(**overrides) -> dict:
    fields: dict = {}
    for stage in STAGES:
        fields.update(review_fields(stage))
    fields.update(overrides)
    return fields


def record_request(client, db, **overrides) -> SoftwareRequest:
    """POST /requests/new with a fully valid form and return the saved request.

    Pass ``_reviews`` (a dict of review_<stage>_<part> overrides) to vary the
    review outcomes; other overrides go into the base form.
    """
    review_overrides = overrides.pop("_reviews", {})
    form = base_form(**overrides)
    form.update(all_reviews(**review_overrides))
    response = client.post("/requests/new", data={**form, "csrf_token": client.csrf_token})
    assert response.status_code == 303, response.text
    return db.query(SoftwareRequest).order_by(SoftwareRequest.id.desc()).first()


def test_requests_list_renders_empty(admin_client):
    response = admin_client.get("/requests")
    assert response.status_code == 200
    assert "Software requests" in response.text
    assert "No software requests recorded" in response.text
    assert "Record a decision" in response.text


def test_empty_request_filters_can_be_cleared(admin_client, db):
    record_request(admin_client, db)
    term = {"field": "application_name", "op": "contains", "values": ["Missing"]}
    expr = json.dumps({"v": 1, "root": {"match": "all", "children": [term]}})
    for params in ({"expr": expr}, {"decision": "denied"}, {"q": "Missing", "expr": expr}):
        page = document_fromstring(admin_client.get("/requests", params=params).text)
        assert page.xpath("//*[@data-query-ribbon]")
        miss = one(page.find_class("no-matches"), "filtered result")
        assert "No software requests recorded" not in text(page)
        clear = one(miss.xpath(".//a[@href]"), "clear request filters")
        assert text(clear) == "Clear the search and filters"
        assert clear.get("href") == "/requests?all=1"
        assert "Contoso Billing" in admin_client.get(clear.get("href")).text


def test_requests_list_rows_filters_and_summary(admin_client, db):
    # one stage left "not recorded", so the reviews summary shows "4 of 5 approved"
    record_request(admin_client, db, _reviews={"review_compliance_supplier_outcome": "not_recorded"})
    record_request(
        admin_client,
        db,
        application_name="Fabrikam Portal",
        fs_ticket="SR-22222",
        fs_url="https://example.freshservice.com/requests/22222",
        decision="denied",
        decision_date="2026-11-18",
    )

    page = admin_client.get("/requests")
    assert page.status_code == 200
    assert "Contoso Billing" in page.text
    assert "Fabrikam Portal" in page.text
    # newest decision_date first (check within the table; the flash message mentions
    # the most recently recorded request and would shadow a plain substring search)
    doc = document_fromstring(page.text)
    table = one(doc.xpath("//main//*[@data-quick-views='requests']//table"), "requests table")
    headers = [text(th) for th in table.xpath("./thead/tr/th[@scope='col']")]
    assert headers.count("Application") == 1
    applications = []
    for row in table.xpath("./tbody/tr"):
        cells = row.findall("td")
        assert len(cells) == len(headers) + 2  # DDR-018: the two phone-card cells follow the columns
        link = one(cells[headers.index("Application")].xpath(".//a[@href]"), "application link")
        applications.append(text(link))
    assert applications == ["Contoso Billing", "Fabrikam Portal"]
    assert "4 of 5 approved" in page.text

    denied_page = admin_client.get("/requests", params={"decision": "denied"})
    assert "Fabrikam Portal" in denied_page.text
    assert "Contoso Billing" not in denied_page.text

    q_page = admin_client.get("/requests", params={"q": "contoso"})
    assert "Contoso Billing" in q_page.text
    assert "Fabrikam Portal" not in q_page.text

    ticket_page = admin_client.get("/requests", params={"q": "SR-22222"})
    assert "Fabrikam Portal" in ticket_page.text
    assert "Contoso Billing" not in ticket_page.text


def test_create_approved_request_redirects_and_saves_reviews_and_audit(admin_client, db):
    form = base_form()
    form.update(all_reviews())
    response = admin_client.post("/requests/new", data={**form, "csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    req = db.query(SoftwareRequest).filter_by(fs_ticket="SR-12345").one()
    assert response.headers["location"] == f"/requests/{req.id}"

    db.expire_all()
    assert len(req.reviews) == 5
    assert {review.stage for review in req.reviews} == set(STAGES)
    assert all(review.outcome == "approved" for review in req.reviews)
    assert req.created_by == "admin@example.test"

    event = (
        db.query(AuditEvent).filter_by(action="create", entity_type="software_request", entity_id=req.id).one()
    )
    assert event.actor == "admin@example.test"
    assert "application_name" in event.changes


def test_create_approved_without_senior_it_signoff_renders_error(admin_client, db):
    form = base_form()
    form.update(all_reviews(**review_fields("senior_it", outcome="not_recorded")))
    response = admin_client.post("/requests/new", data={**form, "csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "An approved request needs the Senior IT management sign-off recorded as approved." in response.text
    # the form is re-rendered with the submitted values
    assert "Contoso Billing" in response.text
    assert db.query(SoftwareRequest).count() == 0


def test_duplicate_ticket_is_rejected(admin_client, db):
    record_request(admin_client, db)
    form = base_form(application_name="Another application", fs_ticket="sr-12345")
    form.update(all_reviews())
    response = admin_client.post("/requests/new", data={**form, "csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "That service desk ticket is already recorded." in response.text
    assert db.query(SoftwareRequest).count() == 1


def test_edit_changes_decision_date_and_writes_audit_once(admin_client, db):
    req = record_request(admin_client, db)

    edit_page = admin_client.get(f"/requests/{req.id}/edit")
    assert edit_page.status_code == 200
    assert "Contoso Billing" in edit_page.text

    form = base_form(decision_date="2026-11-20")
    form.update(all_reviews())
    response = admin_client.post(f"/requests/{req.id}/edit", data={**form, "csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    assert response.headers["location"] == f"/requests/{req.id}"

    db.expire_all()
    assert req.decision_date == date(2026, 11, 20)
    events = db.query(AuditEvent).filter_by(action="update", entity_type="software_request", entity_id=req.id).all()
    assert len(events) == 1
    assert set(events[0].changes) == {"decision_date"}

    # same values again: no new audit row
    response = admin_client.post(f"/requests/{req.id}/edit", data={**form, "csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    assert db.query(AuditEvent).filter_by(action="update", entity_type="software_request", entity_id=req.id).count() == 1


def test_create_asset_from_approved_request(admin_client, db):
    req = record_request(admin_client, db)
    response = admin_client.post(
        f"/requests/{req.id}/create-asset", data={"csrf_token": admin_client.csrf_token}
    )
    assert response.status_code == 303
    asset = db.query(Asset).order_by(Asset.id.desc()).first()
    assert response.headers["location"] == f"/assets/{asset.id}"
    assert asset.category == "cloud_service"
    assert asset.lifecycle_stage == "planned"
    assert asset.name == "Contoso Billing"

    db.expire_all()
    assert req.asset_id == asset.id

    event = db.query(AuditEvent).filter_by(action="create", entity_type="asset", entity_id=asset.id).one()
    assert event.summary == f"Created {asset.asset_tag} from software request SR-12345"

    # a second POST does not create another asset
    response = admin_client.post(
        f"/requests/{req.id}/create-asset", data={"csrf_token": admin_client.csrf_token}
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/requests/{req.id}"
    assert db.query(Asset).count() == 1


@pytest.mark.parametrize("competing_link", [False, True])
def test_request_changes_during_asset_creation(admin_client, db, make_asset, monkeypatch, competing_link):
    req = record_request(admin_client, db)
    winner = make_asset() if competing_link else None
    build = request_service.asset_from_request

    def change_before_link(read_request):
        # The POST has already read approval in a separate session.
        asset = build(read_request)
        if winner:
            req.asset_id = winner.id
        else:
            req.decision = "withdrawn"
        db.commit()
        return asset

    monkeypatch.setattr(request_service, "asset_from_request", change_before_link)
    response = admin_client.post(f"/requests/{req.id}/create-asset", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    db.refresh(req)
    assert db.query(Asset).all() == ([winner] if winner else [])
    assert not db.query(AuditEvent).filter_by(action="create", entity_type="asset").count()
    assert not db.query(AuditEvent).filter_by(action="update", entity_type="software_request").count()
    if winner:
        assert req.asset_id == winner.id
        assert response.headers["location"] == f"/assets/{winner.id}"
    else:
        assert req.decision == "withdrawn" and req.asset_id is None
        assert response.headers["location"] == f"/requests/{req.id}"
        assert "Approval changed" in admin_client.get(response.headers["location"]).text


def test_creating_an_asset_from_a_request_needs_edit_on_assets_too(admin_client, client, db):
    """#376: a custom role with requests: edit and assets: none cannot make assets through a request."""
    req = record_request(admin_client, db)
    role = CustomRole(name="Requests only", name_key="requests only",
                      permissions={"areas": {"requests": "edit"}, "actions": []})
    db.add(role)
    db.flush()
    user = User(email="req.only@example.test", display_name="Req Only", role="custom", custom_role_id=role.id,
                is_active=True)
    db.add(user)
    db.commit()
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    page = client.get(f"/requests/{req.id}")
    assert page.status_code == 200 and "Create asset" not in page.text
    response = client.post(f"/requests/{req.id}/create-asset", data={"csrf_token": client.csrf_token})
    assert response.status_code == 403
    db.expire_all()
    assert db.query(Asset).count() == 0 and req.asset_id is None
    # with edit on assets as well it works
    role.permissions = {"areas": {"requests": "edit", "assets": "edit"}, "actions": []}
    db.commit()
    assert "Create asset" in client.get(f"/requests/{req.id}").text
    response = client.post(f"/requests/{req.id}/create-asset", data={"csrf_token": client.csrf_token})
    assert response.status_code == 303 and response.headers["location"].startswith("/assets/")


def test_a_tag_limited_editor_is_refused_cleanly_instead_of_crashing(admin_client, client, db):
    """#376: the new asset would carry no tag, so the limited editor could not see it (or the request) afterwards."""
    req = record_request(admin_client, db)
    tag = tags.create_tag(db, "Office", "test")
    user = User(email="limited.editor@example.test", display_name="Limited", role="editor", is_active=True)
    db.add(user)
    db.flush()
    paid_rows.set_limits(db, [tag.id], "test", user=user)
    db.commit()
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    response = client.post(f"/requests/{req.id}/create-asset", data={"csrf_token": client.csrf_token})
    assert response.status_code == 303 and response.headers["location"] == f"/requests/{req.id}"
    db.expire_all()
    assert db.query(Asset).count() == 0 and req.asset_id is None


def test_denied_request_cannot_create_asset(admin_client, db):
    req = record_request(admin_client, db, decision="denied", decision_date="2026-11-18")
    response = admin_client.post(
        f"/requests/{req.id}/create-asset", data={"csrf_token": admin_client.csrf_token}
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/requests/{req.id}"
    assert db.query(Asset).count() == 0


def test_detail_page_shows_facts_and_review_outcomes(admin_client, db):
    req = record_request(admin_client, db)
    response = admin_client.get(f"/requests/{req.id}")
    assert response.status_code == 200
    assert "Contoso Billing" in response.text
    assert "SR-12345" in response.text
    for label in REVIEW_STAGES.values():
        assert label in response.text
    assert "Approved" in response.text
    assert "Create asset" in response.text
    assert f"/requests/{req.id}/edit" in response.text


def test_detail_page_hides_create_asset_for_viewer_and_denied(admin_client, viewer_client, db):
    req = record_request(admin_client, db)

    viewer_page = viewer_client.get(f"/requests/{req.id}")
    assert viewer_page.status_code == 200
    assert "Contoso Billing" in viewer_page.text
    assert "Create asset" not in viewer_page.text
    assert f"/requests/{req.id}/edit" not in viewer_page.text

    denied = record_request(
        admin_client,
        db,
        application_name="Fabrikam Portal",
        fs_ticket="SR-22222",
        fs_url="https://example.freshservice.com/requests/22222",
        decision="denied",
        decision_date="2026-11-18",
    )
    admin_page = admin_client.get(f"/requests/{denied.id}")
    assert admin_page.status_code == 200
    assert "Create asset" not in admin_page.text
    assert "Denied" in admin_page.text


def test_viewer_cannot_create_request(admin_client, viewer_client, db):
    form = base_form()
    form.update(all_reviews())
    response = viewer_client.post("/requests/new", data={**form, "csrf_token": viewer_client.csrf_token})
    assert response.status_code == 403
    assert db.query(SoftwareRequest).count() == 0


def test_editor_cannot_delete_request(admin_client, editor_client, db):
    req = record_request(admin_client, db)
    response = editor_client.post(
        f"/requests/{req.id}/delete", data={"csrf_token": editor_client.csrf_token}
    )
    assert response.status_code == 403
    assert db.query(SoftwareRequest).filter_by(id=req.id).count() == 1


def test_asset_detail_links_back_to_request(admin_client, db):
    req = record_request(admin_client, db)
    response = admin_client.post(
        f"/requests/{req.id}/create-asset", data={"csrf_token": admin_client.csrf_token}
    )
    assert response.status_code == 303
    asset_id = int(response.headers["location"].rsplit("/", 1)[1])

    page = admin_client.get(f"/assets/{asset_id}")
    assert page.status_code == 200
    doc = document_fromstring(page.text)
    heading = one([h for h in doc.xpath("//main//h2") if text(h) == "Software request"], "request heading")
    link = one(heading.getparent().xpath(".//a[@href=$url]", url=f"/requests/{req.id}"), "request link")
    assert text(link) == "SR-12345"
    assert f"/requests/{req.id}" in page.text
    assert "SR-12345" in page.text


def test_asset_detail_without_request_has_no_request_block(admin_client, make_asset):
    asset = make_asset(name="Plain asset")
    page = admin_client.get(f"/assets/{asset.id}")
    assert page.status_code == 200
    assert all(text(h) != "Software request" for h in document_fromstring(page.text).iter("h2"))


def test_edit_keeps_the_asset_link_whatever_the_form_says(admin_client, db, make_asset):
    """Regression: the link is owned by create-asset; an edit form (or a tampered hidden field) must not move or drop it."""
    req = record_request(admin_client, db)
    admin_client.post(f"/requests/{req.id}/create-asset", data={"csrf_token": admin_client.csrf_token})
    db.expire_all()
    linked = req.asset_id
    other = make_asset(name="Somewhere else")
    for tampered in ("", str(other.id)):
        form = base_form(asset_id=tampered, decision_date="2026-11-18")
        form.update(all_reviews())
        r = admin_client.post(f"/requests/{req.id}/edit", data={**form, "csrf_token": admin_client.csrf_token})
        assert r.status_code == 303
        db.expire_all()
        assert req.asset_id == linked


def test_bad_page_number_does_not_error(admin_client):
    assert admin_client.get("/requests?page=abc").status_code == 200


def test_the_request_pages_name_no_service_desk_product(editor_client):
    """#432 and #178: the register works with any service desk, so the request pages and their help say "service
    desk" and never one product's name (the Freshservice connector keeps its own page)."""
    for path in ("/requests", "/requests/new", "/help/requests"):
        page = editor_client.get(path).text
        region = one(document_fromstring(page).xpath("//main"), "main content")
        # Keep the raw exclusion too. HTML serialisation can rewrite spaces in URLs or drop duplicate attributes.
        raw = page.split("<main", 1)[-1].split("</main>", 1)[0]
        for main in (raw, tostring(region, encoding="unicode", with_tail=False), text(region)):
            assert "Freshservice ticket" not in main and "Freshservice link" not in main, path
            assert "in Freshservice" not in main and "FS-4821" not in main, path
    assert "Service desk ticket" in editor_client.get("/requests/new").text


def test_requests_list_is_phone_cards_with_the_decision_as_the_chip(admin_client, db):
    """DDR-018: one title per row, the facts in words, and the decision as the chip."""
    record_request(admin_client, db, _reviews={"review_compliance_supplier_outcome": "not_recorded"})
    doc = document_fromstring(admin_client.get("/requests").text)
    table = one(doc.xpath("//table[contains(concat(' ', @class, ' '), ' is-cards ')]"), "request cards table")
    rows = table.xpath("./tbody/tr")
    assert len(rows) == 1 and len(rows[0].xpath("./td[@data-card='title']")) == 1
    summary = text(one(rows[0].xpath("./td[@class='card-summary']"), "card summary"))
    assert f"{len(STAGES) - 1} of {len(STAGES)} reviews approved" in summary and "Decided 19 Nov 2026" in summary
    assert text(one(rows[0].xpath("./td[@class='card-chip']"), "card chip")) == "Approved"


def test_the_supplier_opens_its_record_for_people_who_may_view_it(app, admin_client, db):
    """#855 Open the supplier record from a software request when permitted."""
    from fastapi.testclient import TestClient

    from app.models import Supplier

    supplier = Supplier(name="Contoso & Co")
    db.add(supplier)
    db.commit()
    req = record_request(admin_client, db)

    def reader(name, role="custom", **areas):
        custom = None
        if role == "custom":
            custom = CustomRole(name=name, name_key=name, permissions={"areas": areas, "actions": []})
            db.add(custom)
            db.flush()
        return _signed_in(TestClient(app, follow_redirects=False), db, f"{name}@supplier.test", name, "viewer"), custom

    def cell(client):
        page = document_fromstring(client.get(f"/requests/{req.id}").text)
        return one(page.xpath("//dt[normalize-space()='Supplier']/following-sibling::dd[1]"), "supplier")

    viewer, _none = reader("viewer", "viewer")
    blind, role = reader("blind", requests="view")
    person = db.query(User).filter_by(email="blind@supplier.test").one()
    person.role, person.custom_role_id = "custom", role.id
    db.commit()
    for client in (admin_client, viewer, blind):
        assert text(cell(client)) == "Not set" and not cell(client).xpath(".//a")
    req.supplier_id = supplier.id
    db.commit()
    for client in (admin_client, viewer):
        assert cell(client).xpath(".//a/@href") == [f"/suppliers/{supplier.id}"]
        assert client.get(f"/suppliers/{supplier.id}").status_code == 200
    assert text(cell(blind)) == "Contoso & Co" and not cell(blind).xpath(".//a")
    assert blind.get(f"/suppliers/{supplier.id}").status_code == 403
