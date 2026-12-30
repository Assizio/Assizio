"""Task B1: asset routes, form validation and templates."""
from __future__ import annotations

from tests.asset_edit import edit_asset
from datetime import date, datetime, timedelta

import pytest
from lxml.html import document_fromstring

from tests.html_query import one, text
from app.models import Asset, AssetLink, AuditEvent, User
from app.register.services import tags

TODAY = date.today()
NOW = datetime.utcnow()


def _signed_in(client, db, email: str, display_name: str, role: str):
    """Sign a fresh user in via the test-only endpoint; stash their CSRF token on the client."""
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


def _exists(db, asset_id: int) -> bool:
    """Query-based existence check (immune to the fixture session's identity map)."""
    return db.query(Asset.id).filter(Asset.id == asset_id).count() == 1


# ---------------------------------------------------------------------------
# List page
# ---------------------------------------------------------------------------

def test_asset_list_page_200_for_viewer(viewer_client, make_asset):
    make_asset(name="Visible to viewers")
    response = viewer_client.get("/assets")
    assert response.status_code == 200
    assert "Visible to viewers" in response.text


@pytest.mark.parametrize(
    ("filter_name", "match_kw", "other_kw"),
    [
        ("no_owner", {}, {"owner_group": "Platform team"}),
        ("unclassified", {"classification": None}, {"classification": "Confidential"}),
        ("warranty_expired", {"warranty_end": TODAY - timedelta(days=1)}, {"warranty_end": TODAY + timedelta(days=365)}),
        ("warranty_due", {"warranty_end": TODAY + timedelta(days=30)}, {"warranty_end": TODAY + timedelta(days=365)}),
        ("support_expired", {"support_end": TODAY - timedelta(days=1)}, {"support_end": TODAY + timedelta(days=365)}),
        ("support_due", {"support_end": TODAY + timedelta(days=30)}, {"support_end": TODAY + timedelta(days=365)}),
        ("eol_passed", {"end_of_life": TODAY - timedelta(days=1)}, {"end_of_life": TODAY + timedelta(days=365)}),
        ("eol_due", {"end_of_life": TODAY + timedelta(days=30)}, {"end_of_life": TODAY + timedelta(days=365)}),
        ("review_overdue", {"next_review": TODAY - timedelta(days=1)}, {"next_review": TODAY + timedelta(days=365)}),
        ("review_due", {"next_review": TODAY + timedelta(days=30)}, {"next_review": TODAY + timedelta(days=365)}),
        ("discovered", {"source": "defender", "discovered": True, "last_seen": NOW}, {}),
        ("stale", {"source": "intune", "last_seen": NOW - timedelta(days=60)}, {"source": "intune", "last_seen": NOW}),
    ],
)
def test_asset_list_named_filters(admin_client, make_asset, filter_name, match_kw, other_kw):
    matching = make_asset(name=f"{filter_name} matching asset", **match_kw)
    other = make_asset(name=f"{filter_name} other asset", **other_kw)
    response = admin_client.get("/assets", params={"filter": filter_name})
    assert response.status_code == 200
    assert f"/assets/{matching.id}" in response.text
    assert f"/assets/{other.id}" not in response.text


def test_asset_list_owner_filter(admin_client, db, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    owned = make_asset(name="Owned asset", owner_id=admin.id)
    orphan = make_asset(name="Orphan asset")
    response = admin_client.get("/assets", params={"owner": str(admin.id)})
    assert f"/assets/{owned.id}" in response.text
    assert f"/assets/{orphan.id}" not in response.text
    response = admin_client.get("/assets", params={"owner": "none"})
    assert f"/assets/{orphan.id}" in response.text
    assert f"/assets/{owned.id}" not in response.text


def test_asset_list_search_q(admin_client, make_asset):
    alpha = make_asset(name="Alpha search server", serial_number="SN-ALPHA-1")
    beta = make_asset(name="Beta search server", serial_number="SN-BETA-9")
    response = admin_client.get("/assets", params={"q": "ALPHA"})
    assert response.status_code == 200
    assert f"/assets/{alpha.id}" in response.text
    assert f"/assets/{beta.id}" not in response.text
    response = admin_client.get("/assets", params={"q": "SN-BETA-9"})
    assert f"/assets/{beta.id}" in response.text
    assert f"/assets/{alpha.id}" not in response.text


def test_asset_list_sort_and_unknown_sort_ignored(admin_client, make_asset):
    aardvark = make_asset(name="Aardvark asset")
    zebra = make_asset(name="Zebra asset")
    response = admin_client.get("/assets", params={"sort": "name", "dir": "desc"})
    assert response.status_code == 200
    assert response.text.index(f"/assets/{zebra.id}") < response.text.index(f"/assets/{aardvark.id}")
    response = admin_client.get("/assets", params={"sort": "name", "dir": "asc"})
    assert response.text.index(f"/assets/{aardvark.id}") < response.text.index(f"/assets/{zebra.id}")
    response = admin_client.get("/assets", params={"sort": "bogus", "dir": "desc"})
    assert response.status_code == 200
    assert f"/assets/{aardvark.id}" in response.text


def test_asset_list_unknown_filter_pauses(admin_client, make_asset):
    asset = make_asset(name="Plain asset")
    response = admin_client.get("/assets", params={"filter": "bogus"})
    assert response.status_code == 200
    assert "View paused" in response.text and f"/assets/{asset.id}" not in response.text


def test_asset_list_shows_no_owner_badge(admin_client, make_asset):
    asset = make_asset(name="Badge asset")
    response = admin_client.get("/assets")
    assert response.status_code == 200
    assert "No owner" in response.text
    assert f"/assets/{asset.id}" in response.text


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

def test_create_asset(admin_client, db):
    for name in ("fleet", "laptops"):
        tags.create_tag(db, name, "test")
    db.commit()
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "New laptop",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
            "tags": "fleet, laptops, fleet",
            "mac_addresses": "AA:BB:CC:DD:EE:FF",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/assets/")
    asset = db.query(Asset).filter_by(name="New laptop").one()
    assert asset.asset_tag == "HW-000001"
    assert asset.tags == ["fleet", "laptops"]
    # Manual MACs are normalised like discovered ones (G3 item 6): lowercase, colon-separated.
    assert asset.mac_addresses == ["aa:bb:cc:dd:ee:ff"]
    event = (
        db.query(AuditEvent)
        .filter_by(action="create", entity_type="asset", entity_id=asset.id)
        .one()
    )
    assert event.actor == "admin@example.test"


def test_create_asset_with_errors_rerenders_and_does_not_insert(admin_client, db):
    before = db.query(Asset).count()
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "   ",
            "category": "spaceship",
            "lifecycle_stage": "bogus",
            "disposal_date": "not-a-date",
            "purchase_cost": "-5",
            "currency": "GBP",
        },
    )
    assert response.status_code == 200
    assert "Name is required." in response.text
    assert "Category must be one of the known categories." in response.text
    assert "Lifecycle stage must be one of the known stages." in response.text
    assert "Disposal date must be a date in YYYY-MM-DD format" in response.text
    assert "Purchase cost must be zero or more." in response.text
    assert db.query(Asset).count() == before


def test_disposed_without_disposal_date_or_method_is_an_error(admin_client, db):
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Old server",
            "category": "hardware",
            "lifecycle_stage": "disposed",
            "currency": "GBP",
        },
    )
    assert response.status_code == 200
    assert "Disposed assets need a disposal date and a disposal method." in response.text
    assert db.query(Asset).filter_by(name="Old server").count() == 0


def test_warranty_end_before_warranty_start_is_an_error(admin_client, db):
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Warranty test",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "currency": "GBP",
            "warranty_start": "2026-01-10",
            "warranty_end": "2026-01-01",
        },
    )
    assert response.status_code == 200
    assert "Warranty end must be on or after the warranty start." in response.text
    assert db.query(Asset).filter_by(name="Warranty test").count() == 0


def test_unknown_owner_id_is_an_error(admin_client, db):
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Owned by ghost",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "currency": "GBP",
            "owner_id": "999999",
        },
    )
    assert response.status_code == 200
    assert "Owner must be an existing user." in response.text
    assert db.query(Asset).filter_by(name="Owned by ghost").count() == 0


def test_viewer_cannot_create_asset(viewer_client, db):
    before = db.query(Asset).count()
    response = viewer_client.post(
        "/assets/new",
        data={
            "csrf_token": viewer_client.csrf_token,
            "name": "Nope",
            "category": "hardware",
            "lifecycle_stage": "in_use",
        },
    )
    assert response.status_code == 403
    assert db.query(Asset).count() == before


def test_create_post_without_csrf_is_rejected(admin_client, db):
    before = db.query(Asset).count()
    response = admin_client.post(
        "/assets/new",
        data={"name": "No token", "category": "hardware", "lifecycle_stage": "in_use"},
    )
    assert response.status_code == 403
    assert db.query(Asset).count() == before


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------

def test_edit_asset_writes_audit_diff(admin_client, db, make_asset):
    asset = make_asset(name="Before name")
    response = edit_asset(admin_client,
        f"/assets/{asset.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "After name",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
        },
    )
    assert response.status_code == 303
    db.expire_all()
    assert asset.name == "After name"
    event = (
        db.query(AuditEvent)
        .filter_by(action="update", entity_type="asset", entity_id=asset.id)
        .one()
    )
    assert event.actor == "admin@example.test"
    assert event.changes == {"name": ["Before name", "After name"]}


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

def test_editor_cannot_delete_asset(editor_client, db, make_asset):
    asset = make_asset(name="Editor cannot delete me")
    response = editor_client.post(f"/assets/{asset.id}/delete", data={"csrf_token": editor_client.csrf_token})
    assert response.status_code == 403
    assert _exists(db, asset.id)


def test_admin_cannot_delete_in_use_asset_without_force(admin_client, db, make_asset):
    asset = make_asset(name="Still in use")
    response = admin_client.post(f"/assets/{asset.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "disposed or retired" in response.text
    assert _exists(db, asset.id)


def test_admin_deletes_retired_asset(admin_client, db, make_asset):
    asset = make_asset(name="Retired server", lifecycle_stage="retired")
    response = admin_client.post(f"/assets/{asset.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    assert response.headers["location"] == "/assets"
    assert not _exists(db, asset.id)
    event = db.query(AuditEvent).filter_by(action="delete", entity_type="asset", entity_id=asset.id).one()
    assert event.actor == "admin@example.test"
    assert asset.asset_tag in event.summary


# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------

def test_review_sets_dates(editor_client, db, make_asset):
    asset = make_asset(name="Review me")
    response = editor_client.post(f"/assets/{asset.id}/review", data={"csrf_token": editor_client.csrf_token})
    assert response.status_code == 303
    db.expire_all()
    assert asset.last_reviewed == TODAY
    from app.collaboration.services.confirmations import add_months

    assert asset.next_review == add_months(TODAY, 12)  # 2.9.0: the default frequency, 12 months
    event = db.query(AuditEvent).filter_by(action="review", entity_type="asset", entity_id=asset.id).one()
    assert event.actor == "editor@example.test"


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

def test_add_link_refuse_self_and_duplicate_then_delete(editor_client, db, make_asset):
    source_asset = make_asset(name="Link source")
    target = make_asset(name="Link target")

    response = editor_client.post(
        f"/assets/{source_asset.id}/links",
        data={"csrf_token": editor_client.csrf_token, "to_asset_id": str(target.id), "relation": "part_of"},
    )
    assert response.status_code == 303
    link = (
        db.query(AssetLink)
        .filter_by(from_asset_id=source_asset.id, to_asset_id=target.id, relation="part_of")
        .one()
    )

    self_response = editor_client.post(
        f"/assets/{source_asset.id}/links",
        data={"csrf_token": editor_client.csrf_token, "to_asset_id": str(source_asset.id), "relation": "part_of"},
    )
    assert self_response.status_code == 200
    assert "itself" in self_response.text.lower()

    duplicate_response = editor_client.post(
        f"/assets/{source_asset.id}/links",
        data={"csrf_token": editor_client.csrf_token, "to_asset_id": str(target.id), "relation": "part_of"},
    )
    assert duplicate_response.status_code == 200
    assert "already exists" in duplicate_response.text.lower()
    assert db.query(AssetLink).count() == 1

    # the relationships tab offers a remove form for the link
    page = editor_client.get(f"/assets/{source_asset.id}?tab=relationships").text
    doc = document_fromstring(page)
    action = f"/assets/{source_asset.id}/links/{link.id}/delete"
    form = one(doc.xpath("//form[@action=$url and @method='post']", url=action), "remove relationship")
    row = one(form.xpath("ancestor::tr"), "relationship row")
    assert row.xpath(".//a[@href=$url]", url=f"/assets/{target.id}")
    assert form.xpath(".//input[@name='csrf_token' and @type='hidden']")
    assert text(one(form.xpath(".//button[@type='submit']"), "remove button")) == "Remove"

    delete_response = editor_client.post(
        f"/assets/{source_asset.id}/links/{link.id}/delete",
        data={"csrf_token": editor_client.csrf_token},
    )
    assert delete_response.status_code == 303
    assert db.query(AssetLink).count() == 0


def test_the_database_refuses_a_link_from_an_asset_to_itself(db, make_asset):
    """#141 (migration 0062): not only the form; a direct insert is refused by ck_asset_links_not_self."""
    from sqlalchemy.exc import IntegrityError

    asset = make_asset(name="Lonely")
    db.add(AssetLink(from_asset_id=asset.id, to_asset_id=asset.id, relation="part_of"))
    with pytest.raises(IntegrityError, match="ck_asset_links_not_self"):
        db.flush()
    db.rollback()


# ---------------------------------------------------------------------------
# Detail page
# ---------------------------------------------------------------------------

def test_detail_page_tabs_all_200(admin_client, make_asset):
    asset = make_asset(name="Tabbed asset")
    for tab in ("overview", "relationships", "contracts", "discovery", "history"):
        response = admin_client.get(f"/assets/{asset.id}", params={"tab": tab})
        assert response.status_code == 200, tab


def test_detail_page_shows_asset_facts(admin_client, make_asset):
    asset = make_asset(name="Fact asset", serial_number="SN-FACTS-1", department="Finance")
    response = admin_client.get(f"/assets/{asset.id}")
    assert response.status_code == 200
    assert asset.asset_tag in response.text
    assert "SN-FACTS-1" in response.text
    assert "Finance" in response.text


def test_unknown_asset_id_is_404(admin_client):
    assert admin_client.get("/assets/999999").status_code == 404
    assert admin_client.get("/assets/999999/edit").status_code == 404


def test_asset_form_category_details_reachable_without_javascript(admin_client, db, make_asset):
    """#1072 / F117: No-JS users can switch categories and reveal/enable category detail fields without saving."""
    from lxml.html import document_fromstring

    new_page = admin_client.get("/assets/new")
    assert new_page.status_code == 200
    assert 'name="_switch_category"' in new_page.text
    assert 'class="btn secondary"' in new_page.text
    # Primary submit button inside <noscript> precedes _switch_category so Enter submits normally without JS
    assert new_page.text.index('type="submit" class="visually-hidden"') < new_page.text.index('name="_switch_category"')

    # Tampered unknown category on _switch_category=1 falls back to default active category
    bad_switch = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "_switch_category": "1",
            "name": "Bad Cat",
            "category": "not_a_real_category",
        },
    )
    assert bad_switch.status_code == 200
    assert 'option value="hardware" selected' in bad_switch.text

    # POST _switch_category=1 on /assets/new switches to certificate without creating an asset or validation errors
    switched = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "_switch_category": "1",
            "name": "TLS Wildcard",
            "category": "certificate",
        },
    )
    assert switched.status_code == 200
    doc = document_fromstring(switched.text)
    issuer = doc.xpath("//input[@id='detail-certificate-issuer']")[0]
    assert "disabled" not in issuer.attrib
    cert_group = doc.xpath("//div[@data-detail-category='certificate']")[0]
    assert "field-hidden" not in (cert_group.get("class") or "")
    assert db.query(Asset).filter_by(name="TLS Wildcard").first() is None

    # Same on /assets/{id}/edit (both GET ?category= and POST _switch_category=1)
    hw = make_asset(name="Switchable Asset", category="hardware")
    edit_get = admin_client.get(f"/assets/{hw.id}/edit", params={"category": "cloud_service"})
    assert edit_get.status_code == 200
    doc_get = document_fromstring(edit_get.text)
    assert "disabled" not in doc_get.xpath("//input[@id='detail-cloud_service-service_url']")[0].attrib

    edit_post = admin_client.post(
        f"/assets/{hw.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "_switch_category": "1",
            "name": "Switchable Asset Edited",
            "category": "certificate",
        },
    )
    assert edit_post.status_code == 200
    doc_post = document_fromstring(edit_post.text)
    assert "disabled" not in doc_post.xpath("//input[@id='detail-certificate-issuer']")[0].attrib
    db.expire_all()
    assert db.get(Asset, hw.id).category == "hardware"
