"""User portal pages (2.20.0, task P1): the "My items" portal page, the staff navigation, the 403 page,
the admin level labels, the help pages and a smoke of the same. Black-box through the test client.

Helpers _staff, _signed_in and _asset are copies of the ones in tests/test_portal_foundation.py (that file
is final and is not imported here).
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import constants, security
from app.models import Asset, AssetCheckout, Location, User, today_utc, utcnow
from app.platform.services import portal
from tests.html_query import one, text
from tests.template_files import TemplateTree

TEMPLATES = TemplateTree()


def _staff(db, email="staff@example.org", **kw) -> User:
    user = User(email=email, display_name=email.split("@")[0], role="staff", is_active=True,
                password_hash=security.hash_password("staff password 123"), **kw)
    db.add(user)
    db.commit()
    return user


def _viewer(db, email="viewer@example.org") -> User:
    user = User(email=email, display_name="View Person", role="viewer", is_active=True,
                password_hash=security.hash_password("viewer password 123"))
    db.add(user)
    db.commit()
    return user


def _signed_in(app, user) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    r = c.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    c.csrf_token = r.json()["csrf"]
    return c


def _asset(db, tag, **kw) -> Asset:
    kw.setdefault("category", "hardware")
    kw.setdefault("lifecycle_stage", "in_use")
    asset = Asset(asset_tag=tag, name=kw.pop("name", tag.lower()), **kw)
    db.add(asset)
    db.commit()
    return asset


def _assert_link(page, href, label):
    links = document_fromstring(page).xpath("//a[@href=$url]", url=href)
    assert any(text(link) == label for link in links), (href, label)


def _labels(doc):
    # Include direct text beside icons and labels split across inline elements.
    return {part.strip() for part in doc.xpath("//text()")} | {text(node) for node in doc.xpath("//*")}


def _post_form(page, action):
    forms = document_fromstring(page).xpath("//form[@method='post'][@action]")
    form = one([f for f in forms if f.get("action").partition("?")[0] == action.partition("?")[0]], action)
    assert form.get("action") == action
    token = one(form.xpath(".//input[@name='csrf_token'][@type='hidden']"), action)
    assert token.get("value"), action
    return form


def _source_forms(html: str) -> list[str]:
    """Inspect every branch of the unrendered templates for the CSRF source check."""
    return [chunk.split("</form>")[0] for chunk in html.split("<form")[1:]]


# ------------------------------------------------------------------ the renamed page and navigation
def test_the_page_title_and_heading_say_my_items(app, db):
    page = _signed_in(app, _staff(db)).get("/my-assets")
    assert page.status_code == 200
    assert "My items &middot;" in page.text
    assert text(one(document_fromstring(page.text).xpath("//h1"), "page title")) == "My items"


def test_the_navigation_says_my_items_for_everyone(app, db, admin_client):
    page = admin_client.get("/my-assets")
    _assert_link(page.text, "/my-assets", "My items")
    assert "My assets" not in _labels(document_fromstring(page.text))


def test_staff_navigation_shows_only_portal_links(app, db):
    page = _signed_in(app, _staff(db)).get("/my-assets")
    _assert_link(page.text, "/my-assets", "My items")
    assert "Help and guidance" in page.text
    doc = document_fromstring(page.text)
    assert doc.xpath("//a[@href='/account']")
    buttons = doc.xpath("//form[@method='post'][@action='/logout']//button[@type='submit']")
    assert any(text(button) == "Sign out" for button in buttons)


def test_staff_navigation_hides_dashboard_and_the_register(app, db):
    page = _signed_in(app, _staff(db)).get("/my-assets")
    doc = document_fromstring(page.text)
    for gone in ["Dashboard", "Audit log", "Inventory", "Directory", "Governance"]:
        assert gone not in page.text, f"{gone} is still in the staff navigation"
    assert {"Assets", "People", "Admin"}.isdisjoint(_labels(doc))
    assert not doc.xpath("//*[@href='/contracts' or @href='/admin/users']")


def test_staff_navigation_shows_the_staff_role_label(app, db):
    page = _signed_in(app, _staff(db)).get("/my-assets")
    assert constants.ROLE_LABELS["staff"] in page.text


def test_a_viewer_keeps_the_full_navigation_with_my_items(app, db):
    page = _signed_in(app, _viewer(db)).get("/my-assets")
    _assert_link(page.text, "/my-assets", "My items")
    _assert_link(page.text, "/", "Home")
    doc = document_fromstring(page.text)
    for href in ["/assets", "/people", "/locations"]:
        assert doc.xpath("//a[@href=$url]", url=href), href
    # 2.32.0: the audit log needs the Editor level, so the viewer's navigation no longer links to it.
    assert not doc.xpath("//*[@href='/audit']")


def test_a_viewer_navigation_shows_the_viewer_role_label(app, db):
    page = _signed_in(app, _viewer(db)).get("/my-assets")
    assert constants.ROLE_LABELS["viewer"] in page.text


# ------------------------------------------------------------------ the 403 page
def test_the_403_page_for_staff_links_to_my_items(app, db):
    page = _signed_in(app, _staff(db)).get("/assets")
    assert page.status_code == 403
    _assert_link(page.text, "/my-assets", "Go to My items")


def test_the_403_page_for_staff_says_the_new_message(app, db):
    page = _signed_in(app, _staff(db)).get("/people")
    assert page.status_code == 403
    assert "This page is not part of your access. Your items are on My items." in page.text


def test_the_staff_403_page_drops_the_dashboard_button(app, db):
    page = _signed_in(app, _staff(db)).get("/assets")
    assert page.status_code == 403
    assert "Go to Home" not in page.text


def test_the_403_page_for_a_viewer_has_a_home_button(app, db):
    page = _signed_in(app, _viewer(db)).get("/admin/users")
    assert page.status_code == 403
    assert "Go to Home" in page.text
    assert "Go to My items" not in page.text


def test_the_403_page_says_what_is_needed_what_you_have_and_who_can_change_it(app, db):
    """#131: a viewer on an Admin page learns the level needed, their own level and where an Admin changes it."""
    page = _signed_in(app, _viewer(db)).get("/admin/users")
    assert page.status_code == 403
    assert "This page needs the access level Admin." in page.text
    assert "Your access level is Viewer: reads the whole register." in page.text
    assert "An Admin can change your access under Settings, then People and sign-in, then Register users." in page.text
    _assert_link(page.text, "/", "Go to Home")
    assert "Back to the dashboard" not in page.text
    assert "Insufficient role" not in page.text


def test_the_403_json_callers_keep_their_body_and_status(app, db):
    """#131: the API and other program callers still get {"detail": "Insufficient role"} with 403."""
    from fastapi import Depends

    from app.deps import user_dep

    app.add_api_route("/api/test-refused", lambda user=Depends(user_dep("admin")): {"ok": True}, methods=["GET"])
    client = _signed_in(app, _viewer(db))
    for path in ("/api/test-refused", "/api/v1/assets"):
        if path == "/api/v1/assets":
            client = _signed_in(app, _staff(db))
        response = client.get(path)
        assert response.status_code == 403, path
        assert response.json() == {"detail": "Insufficient role"}, path
# ------------------------------------------------------------------ the "Devices in your name" card
def test_devices_in_your_name_lists_each_asset_once_for_a_viewer(app, db):
    viewer = _viewer(db)
    assigned = _asset(db, "HW-900001", assigned_user_id=viewer.id)
    kept = _asset(db, "HW-900002", custodian_id=viewer.id)
    both = _asset(db, "HW-900003", assigned_user_id=viewer.id, custodian_id=viewer.id)
    page = _signed_in(app, viewer).get("/my-assets")
    assert "Devices in your name" in page.text
    for asset in [assigned, kept, both]:
        assert page.text.count(asset.asset_tag) == 1
        _assert_link(page.text, f"/assets/{asset.id}", asset.asset_tag)


def test_devices_in_your_name_joins_both_roles_when_both_apply(app, db):
    staff = _staff(db)
    _asset(db, "HW-900010", assigned_user_id=staff.id, custodian_id=staff.id)
    _asset(db, "HW-900011", assigned_user_id=staff.id)
    _asset(db, "HW-900012", custodian_id=staff.id)
    page = _signed_in(app, staff).get("/my-assets")
    doc = document_fromstring(page.text)
    table = one([t for t in doc.iter("table") if "items-table--name" in t.classes], "devices in your name")
    headings = [text(th) for th in table.xpath("./thead/tr/th[@scope='col']")]
    assert {"Asset", "Your role"} <= set(headings) and len(headings) == len(set(headings)), headings
    rows = [dict(zip(headings, row.findall("td"), strict=True)) for row in table.xpath("./tbody/tr")]
    expected = {"HW-900010": f"{portal.ROLE_ASSIGNED}, {portal.ROLE_CUSTODIAN}",
                "HW-900011": portal.ROLE_ASSIGNED, "HW-900012": portal.ROLE_CUSTODIAN}
    cells = [text(td) for td in doc.iter("td")]
    actual = [(text(one(row["Asset"].find_class("tag"), "asset tag")), text(row["Your role"])) for row in rows]
    for tag, role in expected.items():
        assert actual.count((tag, role)) == 1 and cells.count(role) == 1


def test_devices_in_your_name_hides_retired_and_other_people_assets(app, db):
    staff = _staff(db)
    other = _staff(db, "other@example.org")
    _asset(db, "HW-900020", assigned_user_id=staff.id, lifecycle_stage="retired")
    _asset(db, "HW-900021", assigned_user_id=other.id)
    page = _signed_in(app, staff).get("/my-assets")
    assert "HW-900020" not in page.text
    assert "HW-900021" not in page.text


def test_devices_in_your_name_is_absent_when_nothing_qualifies(app, db):
    page = _signed_in(app, _staff(db)).get("/my-assets")
    assert "Devices in your name" not in page.text


# ------------------------------------------------------------------ the staff summary
def test_staff_see_the_summary_values_of_an_item_in_their_name(app, db):
    staff = _staff(db)
    loc = Location(name="Leeds office")
    db.add(loc)
    db.commit()
    _asset(db, "HW-900030", name="Laptop 30", assigned_user_id=staff.id, manufacturer="Dell",
           model="Latitude 7450", serial_number="SN-30", location_id=loc.id)
    page = _signed_in(app, staff).get("/my-assets")
    assert "Dell Latitude 7450" in page.text
    assert "Leeds office" in page.text
    assert "SN-30" in page.text


def test_staff_see_every_summary_field_label(app, db):
    staff = _staff(db)
    loc = Location(name="York office")
    db.add(loc)
    db.commit()
    asset = _asset(db, "HW-900031", assigned_user_id=staff.id, owner_id=staff.id, manufacturer="Dell",
                   model="Latitude 7450", serial_number="SN-31", location_id=loc.id,
                   warranty_end=today_utc() + timedelta(days=100))
    db.add(AssetCheckout(asset_id=asset.id, user_id=staff.id, recipient_email=staff.email,
                         recipient_name=staff.display_name, checked_out_at=utcnow(),
                         checked_out_by="admin@example.test"))
    db.commit()
    page = _signed_in(app, staff).get("/my-assets")
    terms = [text(dt) for dt in document_fromstring(page.text).xpath("//details//dl//dt")]
    for label, _key in portal.STAFF_FIELDS:
        assert label in terms


def test_empty_summary_fields_are_skipped(app, db):
    staff = _staff(db)
    _asset(db, "HW-900032", assigned_user_id=staff.id)  # no serial, no warranty, no location, no owner
    page = _signed_in(app, staff).get("/my-assets")
    terms = [text(dt) for dt in document_fromstring(page.text).iter("dt")]
    assert "Tag" in terms
    assert "Serial number" not in terms
    assert "Warranty end" not in terms


def test_staff_page_has_no_asset_page_link(app, db):
    staff = _staff(db)
    _asset(db, "HW-900033", assigned_user_id=staff.id)
    _asset(db, "HW-900034", owner_id=staff.id, next_review=today_utc() - timedelta(days=1))
    page = _signed_in(app, staff).get("/my-assets")
    assert not document_fromstring(page.text).xpath("//*[starts-with(@href, '/assets/')]")


def test_a_viewer_page_links_the_asset(app, db):
    viewer = _viewer(db)
    asset = _asset(db, "HW-900035", assigned_user_id=viewer.id)
    _assert_link(_signed_in(app, viewer).get("/my-assets").text, f"/assets/{asset.id}", asset.asset_tag)


def test_notes_and_purchase_cost_never_appear_for_staff(app, db):
    staff = _staff(db)
    _asset(db, "HW-900036", assigned_user_id=staff.id, notes="secret note", purchase_cost=1234)
    page = _signed_in(app, staff).get("/my-assets")
    assert "secret note" not in page.text
    assert "1234" not in page.text


def test_a_display_name_with_a_script_tag_is_escaped(app, db):
    staff = _staff(db)
    staff.display_name = "Eve <script>alert(1)</script>"
    db.commit()
    page = _signed_in(app, staff).get("/my-assets")
    assert "Eve &lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    assert "alert(1)</script>" not in page.text


def test_an_asset_name_with_a_script_tag_is_escaped(app, db):
    staff = _staff(db)
    _asset(db, "HW-900037", name="<script>alert(2)</script>", assigned_user_id=staff.id)
    page = _signed_in(app, staff).get("/my-assets")
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in page.text
    assert "alert(2)</script>" not in page.text


# ------------------------------------------------------------------ acting on their own items
def test_the_confirm_form_carries_the_csrf_token(app, db):
    staff = _staff(db)
    asset = _asset(db, "HW-900040", owner_id=staff.id, next_review=today_utc() - timedelta(days=1))
    page = _signed_in(app, staff).get("/my-assets")
    _post_form(page.text, f"/assets/{asset.id}/review?next=/my-assets")


def test_staff_can_confirm_their_own_asset(app, db):
    staff = _staff(db)
    asset = _asset(db, "HW-900041", owner_id=staff.id, next_review=today_utc() - timedelta(days=1))
    c = _signed_in(app, staff)
    r = c.post(f"/assets/{asset.id}/review", data={"csrf_token": c.csrf_token})
    assert r.status_code == 303 and r.headers["location"] == "/my-assets"


def test_the_confirm_all_form_carries_the_csrf_token(app, db):
    staff = _staff(db)
    _asset(db, "HW-900042", owner_id=staff.id, next_review=today_utc() - timedelta(days=1))
    page = _signed_in(app, staff).get("/my-assets")
    _post_form(page.text, "/my-assets/confirm-all")


def test_staff_can_confirm_all_due(app, db):
    staff = _staff(db)
    _asset(db, "HW-900043", owner_id=staff.id, next_review=today_utc() - timedelta(days=1))
    c = _signed_in(app, staff)
    r = c.post("/my-assets/confirm-all", data={"csrf_token": c.csrf_token})
    assert r.status_code == 303 and r.headers["location"] == "/my-assets"


def test_the_accept_form_carries_the_csrf_token_and_the_box(app, db):
    staff = _staff(db)
    asset = _asset(db, "HW-900044")
    checkout = AssetCheckout(asset_id=asset.id, user_id=staff.id, recipient_email=staff.email,
                             recipient_name=staff.display_name, checked_out_at=utcnow(),
                             checked_out_by="admin@example.test", acceptance_required=True)
    db.add(checkout)
    db.commit()
    page = _signed_in(app, staff).get("/my-assets")
    form = _post_form(page.text, f"/checkouts/{checkout.id}/accept")
    box = one(form.xpath(".//input[@type='checkbox'][@name='agree']"), "acceptance box")
    assert box.get("id") and text(one(form.xpath(".//label[@for=$id]", id=box.get("id")), "acceptance label"))


def test_staff_can_accept_their_device(app, db):
    staff = _staff(db)
    asset = _asset(db, "HW-900045")
    checkout = AssetCheckout(asset_id=asset.id, user_id=staff.id, recipient_email=staff.email,
                             recipient_name=staff.display_name, checked_out_at=utcnow(),
                             checked_out_by="admin@example.test", acceptance_required=True)
    db.add(checkout)
    db.commit()
    c = _signed_in(app, staff)
    r = c.post(f"/checkouts/{checkout.id}/accept", data={"csrf_token": c.csrf_token, "agree": "yes"})
    assert r.status_code == 303 and r.headers["location"] == "/my-assets"
    db.expire_all()
    assert db.get(AssetCheckout, checkout.id).accepted_at is not None


def test_a_post_without_the_token_is_refused(app, db):
    staff = _staff(db)
    asset = _asset(db, "HW-900046", owner_id=staff.id, next_review=today_utc() - timedelta(days=1))
    c = _signed_in(app, staff)
    assert c.post(f"/assets/{asset.id}/review", data={"csrf_token": "not the token"}).status_code == 403


# ------------------------------------------------------------------ Admin, Users
def test_the_admin_user_form_offers_the_four_levels_with_labels(app, admin_client):
    page = admin_client.get("/admin/users/new")
    assert page.status_code == 200
    doc = document_fromstring(page.text)
    select = one(doc.xpath("//select[@name='role']"), "role selector")
    assert text(one(doc.xpath("//label[@for=$id]", id=select.get("id")), "role label")) == "Role"
    for role in constants.ROLES:
        option = one(doc.xpath("//option[@value=$role]", role=role), role)
        assert select in option.iterancestors() and text(option) == constants.ROLE_LABELS[role]


def test_the_admin_user_form_explains_the_staff_level(app, admin_client):
    page = admin_client.get("/admin/users/new")
    assert "Staff see only their own items on My items." in page.text
    assert "people added from forms) start as Staff." in page.text


def test_the_admin_can_save_a_staff_account(app, db, admin_client):
    r = admin_client.post("/admin/users/new", data={
        "csrf_token": admin_client.csrf_token, "email": "new-staff@example.org",
        "display_name": "New Staff", "role": "staff",
        "password": "a brand new staff pass 9", "confirm_password": "a brand new staff pass 9"})
    assert r.status_code == 303, r.text
    assert db.query(User).filter_by(email="new-staff@example.org").one().role == "staff"
    # #270: Staff accounts are listed under Register access, End users
    assert "Staff: own items only" in admin_client.get("/admin/users/end-users").text


def test_the_users_list_shows_the_role_label_badge(app, db, admin_client):
    _viewer(db)
    page = admin_client.get("/admin/users")
    badges = document_fromstring(page.text).xpath("//td//*[@title=$label]", label=constants.ROLE_LABELS["viewer"])
    assert any({"badge", "info"} <= set(b.classes) and text(b) == constants.ROLE_NAMES["viewer"] for b in badges)


# ------------------------------------------------------------------ help
def test_the_help_index_for_staff_lists_only_their_two_pages(app, db):
    page = _signed_in(app, _staff(db)).get("/help")
    assert page.status_code == 200
    assert "/help/portal" in page.text and "Your items" in page.text
    assert "/help/signing-in" in page.text
    assert "/help/ownership" not in page.text
    assert "/help/categories" not in page.text


def test_the_help_index_for_a_viewer_lists_the_full_pages(app, db):
    page = _signed_in(app, _viewer(db)).get("/help")
    assert "/help/ownership" in page.text
    assert "/help/portal" in page.text


def test_the_portal_help_page_names_the_summary_fields_and_no_costs(app, db):
    page = _signed_in(app, _staff(db)).get("/help/portal")
    assert page.status_code == 200
    lowered = page.text.lower()
    assert "serial number" in lowered and "warranty end" in lowered
    assert "no costs" in lowered


def test_the_ownership_help_page_has_the_access_levels_section(app, admin_client):
    page = admin_client.get("/help/ownership")
    assert page.status_code == 200
    assert "Access levels" in [text(h) for h in document_fromstring(page.text).iter("h2")]
    assert "start as Staff" in page.text


# ------------------------------------------------------------------ every POST form carries the token
def test_every_post_form_on_the_changed_templates_carries_the_csrf_token():
    changed = ["my_assets.html", "base.html", "error.html", "admin_user_form.html", "admin_users.html"]
    seen_forms = 0
    for name in changed:
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        for form in _source_forms(text):
            if 'method="post"' not in form:
                continue
            seen_forms += 1
            assert "csrf_token" in form, f"{name}: a POST form without the token: {form[:80]}"
    assert seen_forms >= 8
