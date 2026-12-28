"""The Warranty lookups pages (2.46.0, issue 79): the settings page for admins only, the refused save under its field,
the Look up now button, the lookup line on the asset page after a run with the fake Lenovo, and no inline style."""
from __future__ import annotations

import html as html_lib
from datetime import date

from lxml.html import document_fromstring

from tests.html_query import one, text
from tests.test_warranty_foundation import KEY, Lenovo, _asset, _client, _found, configured  # noqa: F401 (fixture)


def _form(doc, action="/admin/warranty"):
    return one(doc.xpath("//form[@method='post' and @action=$url]", url=action), action)


def _submit(form, label):
    button = one(form.xpath(".//button[@type='submit']"), label)
    assert text(button) == label
    return button


EDIT = "/admin/warranty/edit"


def _key(form):
    key = one(form.xpath(".//input[@name='lenovo_key']"), "Lenovo client ID")
    assert key.get("id") == "lenovo_key" and key.get("type") == "password"
    assert text(one(form.xpath(".//label[@for='lenovo_key']"), "key label")) == "Client ID"
    assert not key.get("value")
    return key


def test_the_settings_page_says_saved_and_never_shows_the_key(app, db, settings, configured):
    response = _client(app, db, "admin").get("/admin/warranty")
    assert response.status_code == 200
    page = response.text
    assert "Warranty lookups" in page
    assert KEY not in page
    doc = document_fromstring(page)
    rows = {text(r.xpath("./dt")[0]): text(r.xpath("./dd")[0]) for r in doc.xpath("//div[@class='settings-row']")}
    assert rows == {"Look up Lenovo devices": "On", "Client ID": "Set", "Replace dates people typed": "Off"}
    assert not doc.xpath("//input[@name='lenovo_key']"), "the form is on the edit page"
    edit = _client(app, db, "admin").get(EDIT)
    assert edit.status_code == 200 and KEY not in edit.text
    assert _key(_form(document_fromstring(edit.text))).get("autocomplete") == "off"


def test_the_summary_says_not_set_for_a_blank_client_id(app, db, settings):
    doc = document_fromstring(_client(app, db, "admin").get("/admin/warranty").text)
    rows = {text(r.xpath("./dt")[0]): text(r.xpath("./dd")[0]) for r in doc.xpath("//div[@class='settings-row']")}
    assert rows["Client ID"] == "Not set" and rows["Look up Lenovo devices"] == "Off"


def test_the_edit_page_has_one_form_with_save_changes_and_cancel(app, db, settings):
    doc = document_fromstring(_client(app, db, "admin").get(EDIT).text)
    forms = doc.xpath("//main//form[@method='post']") or doc.xpath("//form[@method='post' and @action='/admin/warranty']")
    assert len(forms) == 1 and forms[0].get("action") == "/admin/warranty"
    _submit(forms[0], "Save changes")
    cancel = one(forms[0].xpath(".//a[@href='/admin/warranty' and contains(@class,'btn')]"), "Cancel")
    assert text(cancel) == "Cancel"


def test_a_save_with_lenovo_on_and_no_key_is_shown_under_the_field(app, db, settings):
    admin = _client(app, db, "admin")
    response = admin.post("/admin/warranty", data={"csrf_token": admin.csrf, "lenovo_enabled": "1"})
    assert response.status_code == 200
    assert "Change warranty lookup settings" in response.text, "a refused save re-renders the edit page"
    page = response.text
    message = "Enter Lenovo's client ID before switching Lenovo on."
    assert html_lib.unescape(page).count(message) == 2  # the summary and the field
    doc = document_fromstring(page)
    form = _form(doc)
    summary = one(form.xpath(".//*[@id='form-errors' and @role='alert']"), "error summary")
    assert text(one(summary.xpath(".//a[@href='#lenovo_key']"), "key error link")) == message
    key = _key(form)
    assert key.get("aria-invalid") == "true" and key.get("aria-describedby") == "err-lenovo_key"
    error = one(doc.xpath("//*[@id='err-lenovo_key']"), "key error")
    assert error.getparent() == key.getparent() and text(error) == message
    enabled = one(form.xpath(".//input[@id='lenovo_enabled' and @name='lenovo_enabled']"), "Lenovo")
    assert enabled.get("type") == "checkbox" and "checked" in enabled.attrib, "the Lenovo tick box stays ticked"


def test_look_up_now_says_why_it_cannot_run_until_lenovo_is_ready(app, db, settings):
    page = _client(app, db, "admin").get("/admin/warranty").text
    doc = document_fromstring(page)
    assert not doc.xpath("//form[@action='/admin/warranty/run']") and "disabled" not in page
    assert not doc.xpath("//form[@action='/admin/warranty/test']")
    assert "A lookup can be run once Lenovo is switched on and its client ID is saved." in page
    assert "The connection can be tested once a Lenovo client ID is saved." in page


def test_look_up_now_and_test_connection_are_offered_once_lenovo_is_ready(app, db, settings, configured):
    page = _client(app, db, "admin").get("/admin/warranty").text
    doc = document_fromstring(page)
    _submit(_form(doc, "/admin/warranty/run"), "Look up now")
    _submit(_form(doc, "/admin/warranty/test"), "Test connection")
    assert "A lookup can be run once" not in page


def test_the_dell_and_hp_note_is_there(app, db, settings, configured):
    page = _client(app, db, "admin").get("/admin/warranty").text
    assert "Dell and HP keep the documentation for their warranty services behind a partner sign-in" in page


def test_only_admins_reach_the_settings_page(app, db, settings, configured):
    for role in ("staff", "viewer", "editor"):
        assert _client(app, db, role).get("/admin/warranty").status_code == 403, role
    assert _client(app, db, "admin").get("/admin/warranty").status_code == 200


def test_after_a_run_the_asset_pages_show_each_lookup(app, db, settings, configured, run_jobs):
    found = _asset(db, "PF0PGFND1")
    typed = _asset(db, "PF0PGTYP1", warranty_end=date(2026, 6, 30),
                   attributes={"field_sources": {"warranty_end": "manual"}})
    notfound = _asset(db, "PF0PGNOT1")
    fake = Lenovo(known={"PF0PGFND1": _found(), "PF0PGTYP1": _found()})
    app.state.warranty_client_factory = fake.client
    admin = _client(app, db, "admin")
    assert admin.post("/admin/warranty/run", data={"csrf_token": admin.csrf}).status_code == 303
    assert run_jobs() == 1

    page = admin.get(f"/assets/{found.id}").text
    assert "Dates from Lenovo" in page
    assert "Cover from Lenovo" in page and "Base warranty" in page

    page = admin.get(f"/assets/{typed.id}").text
    assert "Lenovo says the warranty runs" in page
    assert "The dates above were typed and are kept." in page

    page = admin.get(f"/assets/{notfound.id}").text
    assert "has no warranty for this serial number" in page


def test_the_pages_have_no_inline_style_and_work_without_script(app, db, settings, configured):
    admin = _client(app, db, "admin")
    found = _asset(db, "PF0NOSCR1")
    for path in ("/admin/warranty", EDIT, f"/assets/{found.id}"):
        page = admin.get(path).text
        assert "style=" not in page and "<style" not in page, path
    page = admin.get("/admin/warranty").text
    doc = document_fromstring(page)
    _submit(_form(document_fromstring(admin.get(EDIT).text)), "Save changes")
    _submit(_form(doc, "/admin/warranty/test"), "Test connection")
    _submit(_form(doc, "/admin/warranty/run"), "Look up now")
