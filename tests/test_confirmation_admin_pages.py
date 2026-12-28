"""Task W4 pages (2.9.0): /admin/owner-confirmation, the frequency fields on the category and
asset forms with the team datalist, /admin/people-import and the ownership help.

The routes read and write through the FINAL services (confirmations, teams); these tests drive
them over HTTP exactly as an admin would and check what comes back, including the rule that the
Entra client secret is never put back into a page.
"""
from __future__ import annotations

from tests.asset_edit import edit_asset
from dataclasses import replace
from datetime import date

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import AppSetting, Asset, Category, Team, TeamMember, User
from app.collaboration.services import confirmations
from app.platform.services import entitlements
from app.register.services import teams
from tests.html_query import one, text

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT_ID = "66666666-7777-8888-9999-000000000000"
SECRET = "a-long-client-secret-value-never-shown-back"

GOOD_CSV = (
    b"email,display_name,department,team\r\n"
    b"w4.one@example.test,W4 One,Finance,W4 Smoke\r\n"
    b"w4.two@example.test,W4 Two,Finance,W4 Smoke\r\n"
)


def _post_form(doc, action):
    return one(doc.xpath("//form[@method='post' and @action=$url]", url=action), action)


def _field(form, name, kind="text"):
    field = one(form.xpath(".//input[@name=$name]", name=name), name)
    assert field.get("type") == kind and field.get("id") == name
    assert one(form.xpath("//*[@id=$name]", name=name), name) == field
    assert text(one(form.xpath(".//label[@for=$name]", name=name), f"{name} label"))
    return field


def _months(page, action="/admin/owner-confirmation", name="default_months"):
    return _field(_post_form(document_fromstring(page), action), name, "number").get("value")


def _check_submit(form, label):
    button = one(form.xpath(".//button[@type='submit']"), label)
    assert text(button) == label


def _check_status(page, heading, status):
    doc = document_fromstring(page)
    title = one([h for h in doc.xpath("//h2 | //h3") if text(h) == heading], heading)
    panel = title.xpath("ancestor::section[1]")
    badges = [node for node in (panel[0] if panel else title.getparent()).xpath(".//*") if "badge" in node.classes]
    assert text(one(badges, heading)) == status


def _entra(page):
    return _post_form(document_fromstring(page), "/admin/people-import/entra")


def _signed_in(client: TestClient, db, email: str, display_name: str, role: str) -> TestClient:
    """Sign a fresh user in via the test-only endpoint; stash their CSRF token on the client."""
    user = User(email=email, display_name=display_name, role=role, is_active=True)
    db.add(user)
    db.commit()
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.fixture()
def viewer_client(client, db) -> TestClient:
    return _signed_in(client, db, "w4-viewer@example.test", "W4 Vera Viewer", "viewer")


@pytest.fixture()
def editor_client(client, db) -> TestClient:
    return _signed_in(client, db, "w4-editor@example.test", "W4 Eric Editor", "editor")


def _category_form(client: TestClient, db, key: str, months: str) -> dict[str, str]:
    """Form values for the category edit POST, keeping the stored label and prefix."""
    from app.register.services import categories

    entry = categories.registry(db).entries[key]
    return {
        "csrf_token": client.csrf_token,
        "label": entry.label,
        "tag_prefix": entry.tag_prefix,
        "subtypes": "\n".join(entry.subtypes),
        "confirm_every_months": months,
    }


def _no_encryption_key(app) -> None:
    """Drop the Fernet key so the pages take their 'cannot store a secret' paths."""
    app.state.settings = replace(app.state.settings, encryption_key="")


# ---------------------------------------------------------------------------
# /admin/owner-confirmation
# ---------------------------------------------------------------------------

def test_owner_confirmation_page_is_admin_only(app, viewer_client, editor_client, admin_client):
    for c in (viewer_client, editor_client):
        assert c.get("/admin/owner-confirmation").status_code == 403
    anonymous = TestClient(app, follow_redirects=False).get("/admin/owner-confirmation")
    assert anonymous.status_code == 303
    assert anonymous.headers["location"].startswith("/login")
    assert admin_client.get("/admin/owner-confirmation").status_code == 200


def test_owner_confirmation_summary_shows_the_saved_values(admin_client):
    page = admin_client.get("/admin/owner-confirmation").text
    doc = document_fromstring(page)
    assert text(one(doc.xpath("//main//h1"), "page heading")) == "Owner confirmation"
    assert not doc.xpath("//main//form")
    assert "12 months" in page
    assert "Off" in page
    assert 'href="/admin/owner-confirmation/edit"' in page
    alerts = entitlements.current(admin_client.app).can_read("intelligence")
    assert ("Owner confirmations missed" in page) is alerts  # #1006: an email alert list, which Core does not have
    assert "every day at 02:50 in your organisation's time zone" in page


def test_owner_confirmation_edit_page_has_one_form(admin_client):
    page = admin_client.get("/admin/owner-confirmation/edit").text
    doc = document_fromstring(page)
    assert len(doc.xpath("//main//form")) == 1
    form = _post_form(doc, "/admin/owner-confirmation")
    assert _field(form, "default_months", "number").get("value") == "12"
    assert _field(form, "sightings_count", "checkbox").get("value") == "on"
    _check_submit(form, "Save changes")
    assert form.xpath(".//a[@href='/admin/owner-confirmation'][normalize-space()='Cancel']")


def test_owner_confirmation_save_moves_due_dates(admin_client, db, make_asset):
    asset = make_asset(name="W4 moved", last_reviewed=date(2026, 1, 15),
                       next_review=date(2027, 1, 15))
    response = admin_client.post("/admin/owner-confirmation",
                                 data={"csrf_token": admin_client.csrf_token,
                                       "default_months": "24"})
    assert response.status_code == 303
    db.expire_all()
    assert confirmations.load(db).default_months == 24
    assert asset.next_review == confirmations.add_months(date(2026, 1, 15), 24)
    assert asset.next_review == date(2028, 1, 15)
    page = admin_client.get("/admin/owner-confirmation").text
    assert "Owner confirmation settings saved." in page
    assert "24 months" in page
    assert _months(admin_client.get("/admin/owner-confirmation/edit").text) == "24"


def test_owner_confirmation_sightings_toggle(admin_client, db):
    admin_client.post("/admin/owner-confirmation",
                      data={"csrf_token": admin_client.csrf_token,
                            "default_months": "12", "sightings_count": "on"})
    db.expire_all()
    assert confirmations.load(db).sightings_count is True
    admin_client.post("/admin/owner-confirmation",
                      data={"csrf_token": admin_client.csrf_token, "default_months": "12"})
    db.expire_all()
    assert confirmations.load(db).sightings_count is False


def test_owner_confirmation_save_refused_renders_error(admin_client, db):
    response = admin_client.post("/admin/owner-confirmation",
                                 data={"csrf_token": admin_client.csrf_token,
                                       "default_months": "70"})
    assert response.status_code == 200
    assert "Default frequency (months) must be a whole number of months from 1 to 60." in response.text
    assert _months(response.text) == "70"
    assert 'href="/admin/owner-confirmation"' in response.text and "Save changes" in response.text
    db.expire_all()
    assert confirmations.load(db).default_months == 12


def test_owner_confirmation_page_lists_category_frequencies(admin_client, db):
    row = db.get(Category, "hardware")
    row.confirm_every_months = 6
    db.commit()
    page = admin_client.get("/admin/owner-confirmation").text
    doc = document_fromstring(page)
    row = one(doc.xpath("//tbody/tr[td//a[@href='/admin/categories/hardware/edit']]"), "hardware row")
    headers = row.xpath("ancestor::table[1]/thead/tr/th[@scope='col']")
    cells = dict(zip(map(text, headers), row.findall("td"), strict=True))
    assert text(one(cells["Key"].xpath(".//code"), "category key")) == "hardware"
    assert text(cells["Confirm every"]) == "6 months"
    assert "Default (12 months)" in page
    assert cells["Set"].xpath(".//a[@href='/admin/categories/hardware/edit']")


def test_owner_confirmation_page_last_run_not_yet(admin_client):
    assert "Not run yet." in admin_client.get("/admin/owner-confirmation").text


def test_owner_confirmation_page_last_run_after_a_run(admin_client, db):
    confirmations.run_automatic(db)
    db.commit()
    page = admin_client.get("/admin/owner-confirmation").text
    _check_status(page, "Automatic confirmations", "Done")
    assert "Connector sightings do not count as confirmation; nothing done." in page


# ---------------------------------------------------------------------------
# The frequency field on the category form
# ---------------------------------------------------------------------------

def test_category_form_has_frequency_field(admin_client):
    page = admin_client.get("/admin/categories/hardware/edit").text
    form = _post_form(document_fromstring(page), "/admin/categories/hardware/edit")
    _field(form, "confirm_every_months", "number")
    assert "Blank uses the organisation's default." in page


def test_category_form_prefills_stored_frequency(admin_client, db):
    row = db.get(Category, "hardware")
    row.confirm_every_months = 18
    db.commit()
    action = "/admin/categories/hardware/edit"
    assert _months(admin_client.get(action).text, action, "confirm_every_months") == "18"


def test_category_edit_sets_frequency_and_moves_assets(admin_client, db, make_asset):
    asset = make_asset(name="W4 category due", last_reviewed=date(2026, 3, 1),
                       next_review=date(2027, 3, 1))
    response = admin_client.post("/admin/categories/hardware/edit",
                                 data=_category_form(admin_client, db, "hardware", "6"))
    assert response.status_code == 303, response.text
    db.expire_all()
    assert db.get(Category, "hardware").confirm_every_months == 6
    assert asset.next_review == date(2026, 9, 1)


def test_category_edit_refuses_bad_frequency(admin_client, db):
    response = admin_client.post("/admin/categories/hardware/edit",
                                 data=_category_form(admin_client, db, "hardware", "0"))
    assert response.status_code == 200
    assert "Confirm every (months) must be a whole number of months from 1 to 60." in response.text
    db.expire_all()
    assert db.get(Category, "hardware").confirm_every_months is None


def test_category_add_applies_frequency(admin_client, db):
    response = admin_client.post("/admin/categories",
                                 data={"csrf_token": admin_client.csrf_token,
                                       "label": "W4 Widgets", "tag_prefix": "W4W",
                                       "subtypes": "", "confirm_every_months": "9"})
    assert response.status_code == 303
    db.expire_all()
    row = db.get(Category, "w4_widgets")
    assert row is not None and row.confirm_every_months == 9


def test_category_add_refused_rolls_back_the_category(admin_client, db):
    response = admin_client.post("/admin/categories",
                                 data={"csrf_token": admin_client.csrf_token,
                                       "label": "W4 Bad", "tag_prefix": "W4B",
                                       "subtypes": "", "confirm_every_months": "0"})
    assert response.status_code == 200
    assert "Confirm every (months) must be a whole number of months from 1 to 60." in response.text
    db.expire_all()
    assert db.get(Category, "w4_bad") is None


# ---------------------------------------------------------------------------
# The frequency field and the team datalist on the asset form
# ---------------------------------------------------------------------------

def test_asset_form_shows_and_prefills_frequency(editor_client, db, make_asset):
    asset = make_asset(name="W4 asset months", last_reviewed=date(2026, 1, 10),
                       next_review=date(2027, 1, 10), confirm_every_months=24)
    page = editor_client.get(f"/assets/{asset.id}/edit").text
    assert _months(page, f"/assets/{asset.id}/edit", "confirm_every_months") == "24"
    assert "Blank uses the category's frequency, or the organisation's." in page


def test_asset_form_blank_prefill(editor_client, make_asset):
    asset = make_asset(name="W4 no months")
    action = f"/assets/{asset.id}/edit"
    assert _months(editor_client.get(action).text, action, "confirm_every_months") == ""


def test_asset_form_save_sets_frequency_and_due(editor_client, db, make_asset):
    asset = make_asset(name="W4 save months", last_reviewed=date(2026, 5, 1),
                       next_review=date(2027, 5, 1))
    response = edit_asset(editor_client, f"/assets/{asset.id}/edit",
                                  data={"csrf_token": editor_client.csrf_token,
                                        "name": "W4 save months", "category": "hardware",
                                        "lifecycle_stage": "in_use", "classification": "Internal",
                                        "currency": "GBP",
                                        "last_reviewed": asset.last_reviewed.isoformat(),
                                        "next_review": asset.next_review.isoformat(),
                                        "confirm_every_months": "6"})
    assert response.status_code == 303, response.text
    db.expire_all()
    assert asset.confirm_every_months == 6
    assert asset.next_review == date(2026, 11, 1)


def test_asset_form_blank_clears_frequency(editor_client, db, make_asset):
    asset = make_asset(name="W4 clear months", last_reviewed=date(2026, 4, 1),
                       next_review=date(2028, 4, 1), confirm_every_months=24)
    response = edit_asset(editor_client, f"/assets/{asset.id}/edit",
                                  data={"csrf_token": editor_client.csrf_token,
                                        "name": "W4 clear months", "category": "hardware",
                                        "lifecycle_stage": "in_use", "classification": "Internal",
                                        "currency": "GBP",
                                        "last_reviewed": asset.last_reviewed.isoformat(),
                                        "next_review": asset.next_review.isoformat(),
                                        "confirm_every_months": ""})
    assert response.status_code == 303, response.text
    db.expire_all()
    assert asset.confirm_every_months is None
    # back to the organisation default (12 months), as the category sets none
    assert asset.next_review == date(2027, 4, 1)


def test_asset_form_has_team_names_datalist(editor_client, db):
    team, errors = teams.create(db, "W4 Facilities", "w4-tester")
    assert errors == []
    db.commit()
    page = editor_client.get("/assets/new").text
    doc = document_fromstring(page)
    group = _field(_post_form(doc, "/assets/new"), "owner_group")
    assert group.get("list") == "team-names"
    choices = one(doc.xpath("//*[@id='team-names']"), "team names")
    assert choices.tag == "datalist"
    option = one(choices.xpath(".//option[@value='W4 Facilities']"), "W4 Facilities")
    assert text(option) == ""


# ---------------------------------------------------------------------------
# /admin/people-import
# ---------------------------------------------------------------------------

def test_people_import_page_is_admin_only(app, viewer_client, editor_client, admin_client):
    for c in (viewer_client, editor_client):
        assert c.get("/admin/people-import").status_code == 403
    anonymous = TestClient(app, follow_redirects=False).get("/admin/people-import")
    assert anonymous.status_code == 303
    assert anonymous.headers["location"].startswith("/login")
    assert admin_client.get("/admin/people-import").status_code == 200


def test_people_import_page_renders(admin_client):
    page = admin_client.get("/admin/people-import").text
    doc = document_fromstring(page)
    assert text(one(doc.xpath("//main//h1"), "page heading")) == "People import"
    assert "User.Read.All" in page
    form = _post_form(doc, "/admin/people-import/entra")
    _field(form, "tenant_id")
    _field(form, "client_id")
    assert not _field(form, "client_secret", "password").get("value")
    _field(form, "clear_client_secret", "checkbox")
    assert "The secret is stored encrypted and is never shown back on this page." in page
    assert "Not imported yet." in page
    _check_submit(_post_form(doc, "/admin/people-import/csv"), "Check file")
    assert "email, display_name, department, team" in page


def test_entra_secret_saved_is_never_shown_back(admin_client, db):
    refused = admin_client.post("/admin/people-import/entra",
                                data={"tenant_id": TENANT, "client_id": CLIENT_ID,
                                      "client_secret": SECRET})
    assert refused.status_code == 403  # no CSRF token
    saved = admin_client.post("/admin/people-import/entra",
                              data={"csrf_token": admin_client.csrf_token,
                                    "tenant_id": TENANT, "client_id": CLIENT_ID,
                                    "client_secret": SECRET})
    assert saved.status_code == 303
    db.expire_all()
    assert teams.directory_config(db).has_secret is True
    page = admin_client.get("/admin/people-import").text
    assert SECRET not in page
    assert 'value="' + SECRET + '"' not in page
    assert "A secret is stored. Leave blank to keep it." in page
    form = _entra(page)
    assert _field(form, "tenant_id").get("value") == TENANT
    assert _field(form, "client_id").get("value") == CLIENT_ID
    assert not _field(form, "client_secret", "password").get("value")


def test_entra_settings_invalid_guid_renders_error(admin_client):
    response = admin_client.post("/admin/people-import/entra",
                                 data={"csrf_token": admin_client.csrf_token,
                                       "tenant_id": "not-a-guid", "client_id": CLIENT_ID})
    assert response.status_code == 200
    assert "Directory (tenant) ID must be the tenant&#39;s GUID" in response.text
    errors = document_fromstring(response.text).xpath("//*[@role='alert']//li")
    assert any("Directory (tenant) ID must be the tenant's GUID" in text(error) for error in errors)
    assert _field(_entra(response.text), "tenant_id").get("value") == "not-a-guid"


def test_entra_clear_box_removes_the_secret(admin_client, db):
    admin_client.post("/admin/people-import/entra",
                      data={"csrf_token": admin_client.csrf_token, "tenant_id": TENANT,
                            "client_id": CLIENT_ID, "client_secret": SECRET})
    response = admin_client.post("/admin/people-import/entra",
                                 data={"csrf_token": admin_client.csrf_token, "tenant_id": TENANT,
                                       "client_id": CLIENT_ID, "clear_client_secret": "on"})
    assert response.status_code == 303
    db.expire_all()
    assert teams.directory_config(db).has_secret is False
    page = admin_client.get("/admin/people-import").text
    assert "The secret is stored encrypted and is never shown back on this page." in page
    assert "A secret is stored." not in page


def test_entra_clear_and_new_secret_refused(admin_client):
    response = admin_client.post("/admin/people-import/entra",
                                 data={"csrf_token": admin_client.csrf_token, "tenant_id": TENANT,
                                       "client_id": CLIENT_ID, "client_secret": SECRET,
                                       "clear_client_secret": "on"})
    assert response.status_code == 200
    assert "Client secret: either tick Clear or enter a new value, not both." in response.text


def test_import_now_only_when_settings_complete(admin_client, db):
    admin_client.post("/admin/people-import/entra",
                      data={"csrf_token": admin_client.csrf_token, "tenant_id": TENANT,
                            "client_id": CLIENT_ID})
    db.expire_all()
    incomplete = admin_client.get("/admin/people-import").text
    assert ">Import now<" not in incomplete
    doc = document_fromstring(incomplete)
    assert not doc.xpath("//form[@action='/admin/people-import/entra/run']")
    assert all(text(node) != "Import now" for node in doc.xpath("//button | //a"))
    admin_client.post("/admin/people-import/entra",
                      data={"csrf_token": admin_client.csrf_token, "tenant_id": TENANT,
                            "client_id": CLIENT_ID, "client_secret": SECRET})
    db.expire_all()
    page = admin_client.get("/admin/people-import").text
    _check_submit(_post_form(document_fromstring(page), "/admin/people-import/entra/run"), "Import now")
    assert "Imported 0 rows" not in page  # the button is offered, not run


def test_secret_warning_when_no_encryption_key(admin_client, app):
    _no_encryption_key(app)
    page = admin_client.get("/admin/people-import").text
    assert "ENCRYPTION_KEY is not set, so a client secret cannot be stored." in page


def test_secret_refused_when_no_encryption_key(admin_client, app):
    _no_encryption_key(app)
    response = admin_client.post("/admin/people-import/entra",
                                 data={"csrf_token": admin_client.csrf_token, "tenant_id": TENANT,
                                       "client_id": CLIENT_ID, "client_secret": SECRET})
    assert response.status_code == 200
    assert "ENCRYPTION_KEY is not set, so the client secret cannot be saved." in response.text


def test_last_import_shown_done_and_failed(admin_client, db):
    row = AppSetting(key="entra_directory.last_import",
                     value={"at": "2026-11-20T09:30:00+00:00", "ok": False,
                            "message": "The token request failed (badclient)."})
    db.add(row)
    db.commit()
    page = admin_client.get("/admin/people-import").text
    _check_status(page, "Last import", "Failed")
    assert "The token request failed (badclient)." in page
    assert "20 Nov 2026" in page
    row.value = {"at": "2026-11-21T09:30:00+00:00", "ok": True, "message": "Imported 12 users."}
    db.commit()
    page = admin_client.get("/admin/people-import").text
    _check_status(page, "Last import", "Done")
    assert "Imported 12 users." in page


def test_csv_preview_counts_and_offers_import(admin_client, db):
    response = admin_client.post("/admin/people-import/csv",
                                 data={"csrf_token": admin_client.csrf_token},
                                 files={"file": ("people.csv", GOOD_CSV, "text/csv")})
    assert response.status_code == 200
    assert "The file has 2 rows: 2 new people, 1 new teams." in response.text
    doc = document_fromstring(response.text)
    form = one(doc.xpath("//form[@method='post' and @action='/admin/people-import/csv']"
                         "[.//input[@name='confirm']]"), "CSV confirmation")
    confirm = one(form.xpath(".//input[@name='confirm']"), "confirm")
    assert confirm.get("type") == "hidden" and confirm.get("value") == "yes"
    _check_submit(form, "Import")
    db.expire_all()
    assert db.query(User).filter(User.email == "w4.one@example.test").count() == 0  # preview only


def test_csv_error_listed_on_the_page(admin_client):
    response = admin_client.post("/admin/people-import/csv",
                                 data={"csrf_token": admin_client.csrf_token},
                                 files={"file": ("people.csv", b"name,Bob\n", "text/csv")})
    assert response.status_code == 200
    assert "The first row must name the columns, including email." in response.text


def test_csv_missing_file_prompt(admin_client):
    response = admin_client.post("/admin/people-import/csv",
                                 data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "Choose a CSV file." in response.text


def test_csv_import_adds_people_teams_and_flashes(admin_client, db):
    response = admin_client.post("/admin/people-import/csv",
                                 data={"csrf_token": admin_client.csrf_token, "confirm": "yes"},
                                 files={"file": ("people.csv", GOOD_CSV, "text/csv")})
    assert response.status_code == 303
    db.expire_all()
    assert db.query(Team).filter(Team.name == "W4 Smoke").count() == 1
    user = db.query(User).filter(User.email == "w4.one@example.test").one()
    assert user.role == "staff" and user.password_hash is None
    assert db.query(TeamMember).count() == 2
    page = admin_client.get("/admin/people-import").text
    assert "Imported 2 rows: 2 people added, 1 teams created, 2 memberships added." in page


# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------

def test_help_ownership_explains_the_feature(admin_client):
    page = admin_client.get("/help/ownership").text
    headings = [text(node) for node in document_fromstring(page).xpath("//article//h2")]
    for heading in ("Confirming you still hold an asset", "Automatic confirmations",
                    "The owner confirmations report", "Importing people and teams"):
        assert heading in headings
    assert "Confirm all due" in page
    assert "daily check (02:50 in your organisation's time zone" in page
    assert "User.Read.All" in page
    assert "Owner confirmations" in page
