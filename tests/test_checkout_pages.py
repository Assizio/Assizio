"""Device check-out pages (2.10.0, task W5): the asset Check-out tab, the My assets sections,
the device check-outs report and its CSV, the admin terms page, navigation, help and escaping."""
from __future__ import annotations

import re
from datetime import date, datetime

import pytest
from lxml.html import document_fromstring

from app.models import AssetCheckout, User
from app.collaboration.services import checkouts as co
from tests.html_query import one, text

pytestmark = pytest.mark.usefixtures("modules_on")  # 3.10.0 (#520): these pages belong to optional modules

NOW = datetime(2026, 11, 28, 15, 0, 0)
TODAY = date.today().isoformat()
WHEN = "28 Nov 2026"
TERMS = "Look after the device.\nDo not lend it out."
CSV_HEADER = ("asset_tag,name,recipient_email,recipient_name,checked_out_at,checked_out_by,returned_at,"
              "returned_by,acceptance,accepted_at,accepted_via,terms_version,notes,return_notes,"
              "expected_return_date,days_overdue,return_condition")  # 3.13.0 (#202): three columns added at the end


def _user(db, email, role="viewer", active=True):
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=active)
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def people(db):
    return {"editor": _user(db, "ed@example.test", "editor"), "alice": _user(db, "alice@example.test"),
            "bob": _user(db, "bob@example.test"), "viewer": _user(db, "viewer@example.test")}


def _sign_in(client, user, via="password"):
    client.csrf_token = client.post(f"/test/sign-in/{user.id}?via={via}").json()["csrf"]
    return client


def _set_terms(db, text=TERMS, acceptance_default=False):
    """Store terms and the acceptance default through the FINAL service."""
    assert co.save_settings(db, {"terms": text,
                                 "acceptance_default": "on" if acceptance_default else ""},
                            "admin@example.test") == []
    db.commit()
    return co.current_terms(db)


def _check_out(db, asset, recipient, actor, ask=True, notes=""):
    row = co.check_out(db, asset, recipient, actor, {"ask_acceptance": "on" if ask else "", "notes": notes}, NOW)
    db.commit()
    return row


def _return(db, asset, actor, notes=""):
    row = co.record_return(db, asset, actor, {"return_notes": notes}, NOW)
    db.commit()
    return row


def _tab(client, asset):
    return client.get(f"/assets/{asset.id}?tab=checkout")


def _post_form(page, action):
    form = one(page.xpath(".//form[@action=$url]", url=action), action)
    assert form.get("method", "").lower() == "post"
    return form


def _assert_absent(page, name, action):
    assert not page.xpath("//*[@name=$name]", name=name)
    assert not page.xpath("//form[@action=$url]", url=action)


def _field(form, name, label, kind):
    field = one(form.xpath(".//*[@name=$name]", name=name), name)
    if kind in {"select", "textarea"}:
        assert field.tag == kind
    else:
        assert field.tag == "input" and field.get("type") == kind
    assert field.get("id") and "disabled" not in field.attrib
    caption = one(form.xpath(".//label[@for=$id]", id=field.get("id")), label)
    assert text(caption) == label
    return field


def _checkbox(form, name, label, checked):
    box = _field(form, name, label, "checkbox")
    assert box.get("value") == "on"
    assert ("checked" in box.attrib) is checked


def _ask_acceptance(form, checked):
    _checkbox(form, "ask_acceptance", "Ask the recipient to accept the device and the terms on My items", checked)


def _heading(page, level, title):
    return one([h for h in page.iter(level) if text(h) == title], title)


def _link(scope, href, label):
    link = one(scope.xpath(".//a[@href=$url]", url=href), href)
    assert text(link) == label
    return link


def _receipt(page, row, label):
    section = one(_heading(page, "h2", "Devices to accept").xpath("ancestor::section[1]"), "acceptance section")
    form = _post_form(section, f"/checkouts/{row.id}/accept")
    assert _field(form, "agree", label, "checkbox").get("value") == "yes"
    assert form.get("data-confirm")
    assert text(one(form.xpath(".//button[@type='submit']"), "accept button")) == "Accept"
    return section


# ------------------------------------------------------------------ the asset page tab
def test_the_tab_link_sits_between_contracts_and_discovery(client, make_asset, people):
    asset = make_asset(name="Laptop")
    _sign_in(client, people["viewer"])
    body = _tab(client, asset).text
    page = document_fromstring(body)
    nav = one(page.xpath("//nav[@aria-label='Sections of this asset']"), "asset tabs")
    hrefs = nav.xpath(".//a/@href")  # DDR-025: Overview links elsewhere to Discovery too, so read the tabs
    assert ([i for i, h in enumerate(hrefs) if h.endswith("tab=contracts")] < [i for i, h in enumerate(hrefs) if h.endswith("tab=checkout")]
            < [i for i, h in enumerate(hrefs) if h.endswith("tab=discovery")])
    tab = _link(nav, f"/assets/{asset.id}?tab=checkout", "Check-out")
    assert "active" in tab.classes and tab.get("aria-current") == "page"


def test_a_viewer_sees_no_checkout_forms_on_the_tab(client, make_asset, people):
    asset = make_asset(name="Laptop")
    _sign_in(client, people["viewer"])
    body = _tab(client, asset).text
    assert "Not checked out." in body
    assert 'name="user_id"' not in body
    assert 'name="returned_on"' not in body
    page = document_fromstring(body)
    _assert_absent(page, "user_id", f"/assets/{asset.id}/checkout")
    _assert_absent(page, "returned_on", f"/assets/{asset.id}/return")


def test_an_editor_gets_the_check_out_form_with_the_people(client, make_asset, people):
    asset = make_asset(name="Laptop")
    _sign_in(client, people["editor"])
    body = _tab(client, asset).text
    form = _post_form(document_fromstring(body), f"/assets/{asset.id}/checkout")
    people_list = _field(form, "user_id", "To", "select")
    assert text(one(people_list.xpath(".//option[@value='']"), "prompt")) == "Choose a person"
    bob = one(people_list.xpath(".//option[@value=$id]", id=str(people["bob"].id)), "Bob")
    assert text(bob) == "Bob · bob@example.test"
    assert "Choose a person" in body
    assert "Bob &middot; bob@example.test" in body
    assert _field(form, "checked_out_on", "Check-out date", "date").get("value") == TODAY
    assert _field(form, "notes", "Notes", "textarea").get("maxlength") == "1000"
    _ask_acceptance(form, checked=False)


def test_the_ask_box_is_ticked_only_when_the_admin_set_the_default(client, make_asset, people, db):
    asset = make_asset(name="Laptop")
    _sign_in(client, people["editor"])
    action = f"/assets/{asset.id}/checkout"
    _ask_acceptance(_post_form(document_fromstring(_tab(client, asset).text), action), checked=False)
    _set_terms(db, text="", acceptance_default=True)
    _ask_acceptance(_post_form(document_fromstring(_tab(client, asset).text), action), checked=True)


def test_a_disposed_asset_gets_no_check_out_form(client, make_asset, people):
    asset = make_asset(name="Old laptop", lifecycle_stage="disposed")
    _sign_in(client, people["editor"])
    body = _tab(client, asset).text
    assert "Not checked out." in body
    assert 'name="user_id"' not in body
    _assert_absent(document_fromstring(body), "user_id", f"/assets/{asset.id}/checkout")


def test_the_open_card_shows_the_recipient_waiting_to_accept(client, make_asset, people, db):
    asset = make_asset(name="Laptop")
    _check_out(db, asset, people["alice"], people["editor"], notes="Charger and bag")
    _sign_in(client, people["viewer"])
    body = _tab(client, asset).text
    _heading(document_fromstring(body), "h2", "Checked out")
    assert "Alice &middot; alice@example.test" in body
    assert WHEN in body
    assert "ed@example.test" in body
    assert "Charger and bag" in body
    assert "Waiting for the recipient" in body


def test_the_open_card_says_not_asked_when_acceptance_was_not_requested(client, make_asset, people, db):
    asset = make_asset(name="Laptop")
    _check_out(db, asset, people["alice"], people["editor"], ask=False)
    _sign_in(client, people["viewer"])
    body = _tab(client, asset).text
    assert "Not asked" in body
    assert "Waiting for the recipient" not in body


def test_the_open_card_shows_the_acceptance_with_the_way_in_and_the_terms_version(client, make_asset,
                                                                                  people, db):
    asset = make_asset(name="Laptop")
    terms = _set_terms(db)
    row = _check_out(db, asset, people["alice"], people["editor"])
    co.accept(db, row.id, people["alice"], "password", NOW)
    db.commit()
    _sign_in(client, people["viewer"])
    body = _tab(client, asset).text
    assert f"Accepted on {WHEN} (Signed in with a password), terms version {terms.id}" in body


def test_the_open_card_shows_an_acceptance_with_no_terms_as_microsoft(client, make_asset, people, db):
    asset = make_asset(name="Laptop")
    row = _check_out(db, asset, people["bob"], people["editor"])
    co.accept(db, row.id, people["bob"], "entra", NOW)
    db.commit()
    _sign_in(client, people["viewer"])
    body = _tab(client, asset).text
    assert f"Accepted on {WHEN} (Signed in with Microsoft)" in body
    assert ", terms version" not in body


def test_an_editor_gets_the_return_form_with_a_confirmation(client, make_asset, people, db):
    asset = make_asset(name="Laptop")
    _check_out(db, asset, people["alice"], people["editor"])
    _sign_in(client, people["editor"])
    body = _tab(client, asset).text
    form = _post_form(document_fromstring(body), f"/assets/{asset.id}/return")
    assert form.get("data-confirm") == "Record that this device has come back?"
    assert "Record the return" in body
    assert _field(form, "returned_on", "Return date", "date").get("value") == TODAY
    assert _field(form, "return_notes", "Notes", "textarea").get("maxlength") == "1000"
    _field(form, "return_condition", "Condition", "select")  # 3.13.0 (#202)
    assert 'data-confirm="Record that this device has come back?"' in body
    assert "Record return" in body


def test_a_viewer_never_sees_the_return_form(client, make_asset, people, db):
    asset = make_asset(name="Laptop")
    _check_out(db, asset, people["alice"], people["editor"])
    _sign_in(client, people["viewer"])
    body = _tab(client, asset).text
    assert "Checked out" in body
    assert 'name="returned_on"' not in body
    _assert_absent(document_fromstring(body), "returned_on", f"/assets/{asset.id}/return")


def test_the_history_table_lists_checkouts_returns_and_acceptances(client, make_asset, people, db):
    asset = make_asset(name="Laptop")
    first = _check_out(db, asset, people["alice"], people["editor"], notes="Charger")
    co.accept(db, first.id, people["alice"], "password", NOW)
    db.commit()
    _return(db, asset, people["editor"], notes="Screen fine")
    _check_out(db, asset, people["bob"], people["editor"], ask=False)
    _sign_in(client, people["editor"])
    body = _tab(client, asset).text
    _heading(document_fromstring(body), "h2", "History")
    assert "Out: Charger" in body
    assert "Returned: Screen fine" in body
    assert f"{WHEN} (Signed in with a password)" in body
    assert "Not asked" in body
    assert body.count("Not yet") == 2


def test_the_history_table_says_there_is_nothing_yet(client, make_asset, people):
    asset = make_asset(name="Laptop")
    _sign_in(client, people["viewer"])
    assert "This asset has never been checked out." in _tab(client, asset).text


def test_the_tab_quotes_the_standard_it_evidences(client, make_asset, people):
    asset = make_asset(name="Laptop")
    _sign_in(client, people["viewer"])
    body = _tab(client, asset).text
    assert ("Check-out records who received a device and when it came back, as evidence for "
            "ISO/IEC 27002 control 5.11 (return of assets).") in body


# ------------------------------------------------------------------ My assets
def test_my_assets_asks_the_recipient_to_accept_with_the_terms(client, make_asset, people, db):
    asset = make_asset(name="Laptop")
    _set_terms(db)
    row = _check_out(db, asset, people["alice"], people["editor"])
    _sign_in(client, people["alice"])
    body = client.get("/my-assets").text
    section = _receipt(document_fromstring(body), row,
                       "I have received this device and accept the terms and conditions")
    _heading(section, "h3", "Terms and conditions")
    payload = one([pre for pre in section.iter("pre") if "payload" in pre.classes], "terms payload")
    assert payload.text_content() == TERMS
    assert "Do not lend it out." in body
    assert "data-confirm=" in body


def test_my_assets_drops_the_terms_wording_when_no_terms_are_set(client, make_asset, people, db):
    asset = make_asset(name="Laptop")
    row = _check_out(db, asset, people["alice"], people["editor"])
    _sign_in(client, people["alice"])
    body = client.get("/my-assets").text
    assert "Devices to accept" in body
    _receipt(document_fromstring(body), row, "I have received this device")
    assert "Terms and conditions" not in body
    assert "accept the terms" not in body


def test_my_assets_lists_held_devices_in_each_state(client, make_asset, people, db):
    accepted = _check_out(db, make_asset(name="One"), people["alice"], people["editor"])
    co.accept(db, accepted.id, people["alice"], "password", NOW)
    db.commit()
    _check_out(db, make_asset(name="Two"), people["alice"], people["editor"])
    _check_out(db, make_asset(name="Three"), people["alice"], people["editor"], ask=False)
    _sign_in(client, people["alice"])
    body = client.get("/my-assets").text
    _heading(document_fromstring(body), "h2", "Devices checked out to you")
    assert f"Accepted on {WHEN}" in body
    assert "Waiting for you" in body
    assert "Not asked" in body


def test_my_assets_shows_nothing_to_people_it_was_not_checked_out_to(client, make_asset, people, db):
    _set_terms(db)
    _check_out(db, make_asset(name="Laptop"), people["alice"], people["editor"])
    _sign_in(client, people["alice"])
    assert "Devices to accept" in client.get("/my-assets").text
    _sign_in(client, people["bob"])
    body = client.get("/my-assets").text
    _heading(document_fromstring(body), "h1", "My items")
    assert "Devices to accept" not in body
    assert "Devices checked out to you" not in body


# ------------------------------------------------------------------ the report and the CSV
@pytest.fixture
def reported(client, make_asset, people, db):
    """Three check-outs: one open and awaiting, one open and accepted, one returned."""
    one = make_asset(name="Laptop one")
    two = make_asset(name="Laptop two")
    three = make_asset(name="Laptop three")
    _check_out(db, one, people["alice"], people["editor"])
    accepted = _check_out(db, two, people["bob"], people["editor"])
    co.accept(db, accepted.id, people["bob"], "password", NOW)
    db.commit()
    _check_out(db, three, people["alice"], people["editor"], ask=False)
    _return(db, three, people["editor"])
    _sign_in(client, people["viewer"])
    return {"one": one, "two": two, "three": three}


def test_empty_checkouts_report_has_no_table_or_filter_message(admin_client):
    page = document_fromstring(admin_client.get("/reports/checkouts").text)
    assert "No check-outs recorded" in text(one(page.find_class("empty"), "empty report"))
    assert not page.find_class("no-matches")
    assert not page.xpath("//main//table | //*[@data-query-ribbon]")


def test_filtered_checkouts_report_keeps_controls_without_table_headings(client, reported):
    for query in ("state=overdue", "q=Missing", "state=returned&q=Missing"):
        page = document_fromstring(client.get("/reports/checkouts?" + query).text)
        miss = one(page.find_class("no-matches"), "filtered report")
        assert "No check-outs match" in text(miss)
        if "q=" in query:
            assert "Missing" in text(miss)
        _link(miss, "/reports/checkouts?all=1", "Clear the search and filters")
        assert page.xpath("//*[@data-query-ribbon]")
        assert not page.xpath("//main//table")


def test_the_report_shows_the_rows_with_tab_counts(client, reported):
    body = client.get("/reports/checkouts").text
    page = document_fromstring(body)
    _heading(page, "h1", "Device check-outs")
    assert ("Who received each device and when it came back, as evidence for "
            "ISO/IEC 27002 control 5.11.") in body
    tabs = one(page.find_class("tabs"), "check-out report tabs")
    _link(tabs, "/reports/checkouts?all=1", "All (3)")
    _link(tabs, "/reports/checkouts?state=open", "Checked out (2)")
    _link(tabs, "/reports/checkouts?state=returned", "Returned (1)")
    _link(tabs, "/reports/checkouts?state=awaiting", "Waiting for acceptance (1)")
    assert reported["one"].asset_tag in body
    assert "Laptop one" in body
    assert "alice@example.test" in body
    assert "ed@example.test" in body
    assert f"{WHEN} (Signed in with a password)" in body
    assert "Waiting for the recipient" in body
    assert "Not asked" in body
    assert " by ed@example.test" in body


def test_the_report_state_filter_narrows_the_rows(client, reported):
    open_body = client.get("/reports/checkouts?state=open").text
    assert "Laptop one" in open_body and "Laptop two" in open_body and "Laptop three" not in open_body
    awaiting = client.get("/reports/checkouts?state=awaiting").text
    assert "Laptop one" in awaiting and "Laptop two" not in awaiting and "Laptop three" not in awaiting
    returned = client.get("/reports/checkouts?state=returned").text
    assert "Laptop three" in returned and "Laptop one" not in returned


def test_an_unknown_state_pauses_the_report(client, reported):
    for suffix in ("", ".csv"):
        response = client.get(f"/reports/checkouts{suffix}?state=bogus")
        assert response.status_code == 400
        assert "Laptop one" not in response.text


def test_check_out_pager_names_the_report_and_keeps_the_query(client, reported, db):
    # The fixture has one returned loan. Add enough history to reach the second page.
    db.add_all(AssetCheckout(asset_id=reported["three"].id, recipient_name="Alice",
                             recipient_email="alice@example.test", checked_out_by="ed@example.test",
                             checked_out_at=NOW, returned_at=NOW) for _ in range(co.REPORT_LIMIT))
    db.commit()
    query = "state=returned&q=Laptop&columns=asset"
    for current, target, label, count in [(1, 2, "Next", co.REPORT_LIMIT), (2, 1, "Previous", 1)]:
        page = document_fromstring(client.get(f"/reports/checkouts?{query}&page={current}").text)
        pager = one(page.xpath("//nav[@aria-label='Check-out pages']"), "check-out pager")
        _link(pager, f"?{query}&page={target}", label)
        assert len(page.xpath("//main//table/tbody/tr")) == count


def test_the_report_carries_the_state_onto_the_csv_link(client, reported):
    page = document_fromstring(client.get("/reports/checkouts?state=open").text)
    _link(page, "/reports/checkouts.csv?state=open", "Download CSV")
    _link(document_fromstring(client.get("/reports/checkouts").text), "/reports/checkouts.csv", "Download CSV")


def test_the_csv_has_its_header(client, reported):
    first = client.get("/reports/checkouts.csv").text.splitlines()[0]
    assert first == "\ufeff" + CSV_HEADER


def test_the_csv_rows_carry_iso_dates_and_every_column(client, reported):
    three = reported["three"]
    line = next(line for line in client.get("/reports/checkouts.csv").text.splitlines()
                if three.asset_tag in line)
    assert (f"{three.asset_tag},Laptop three,alice@example.test,Alice,2026-11-28,ed@example.test,"
            "2026-11-28,ed@example.test,not asked,,,,,") in line


def test_the_csv_neutralises_a_formula_like_asset_name(client, make_asset, people, db):
    asset = make_asset(name="=SUM(1)")
    _check_out(db, asset, people["bob"], people["editor"], ask=False)
    _sign_in(client, people["viewer"])
    text = client.get("/reports/checkouts.csv").text
    assert f"{asset.asset_tag},'=SUM(1)," in text
    assert f",{asset.asset_tag},=SUM(1)," not in text


# ------------------------------------------------------------------ the admin page
def test_the_admin_page_is_only_for_admins(client, people, admin_client):
    _sign_in(client, people["viewer"])
    assert client.get("/admin/checkout").status_code == 403
    _sign_in(client, people["editor"])
    assert client.get("/admin/checkout").status_code == 403
    body = admin_client.get("/admin/checkout").text
    _heading(document_fromstring(body), "h1", "Device check-out")


def test_the_admin_summary_shows_saved_values_and_the_edit_page_has_one_form(client, admin_client):
    summary = admin_client.get("/admin/checkout").text
    assert not document_fromstring(summary).xpath("//main//form")
    assert 'href="/admin/checkout/edit"' in summary
    assert "Not set" in summary and "Off" in summary
    edit = document_fromstring(admin_client.get("/admin/checkout/edit").text)
    assert len(edit.xpath("//main//form")) == 1
    assert edit.xpath("//button[normalize-space()='Save changes']")
    assert edit.xpath("//a[@href='/admin/checkout'][normalize-space()='Cancel']")


def test_the_admin_page_has_the_terms_box_with_its_help(client, admin_client):
    body = admin_client.get("/admin/checkout/edit").text
    form = _post_form(document_fromstring(body), "/admin/checkout")
    terms = _field(form, "terms", "Terms and conditions", "textarea")
    assert terms.get("rows") == "14"
    assert terms.get("maxlength") == "20000"
    assert ("Shown to people when they accept a device. Saving changed text keeps the old version "
            "for the acceptances already given. Leave empty to ask people to accept the device only.") in body
    _checkbox(form, "acceptance_default", "Ask recipients to accept by default", checked=False)
    assert "Ask recipients to accept by default" in body


def test_saving_from_the_admin_page_stores_the_terms_and_the_default(client, admin_client, db):
    response = admin_client.post("/admin/checkout",
                                 data={"csrf_token": admin_client.csrf_token, "terms": TERMS,
                                       "acceptance_default": "on"})
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/checkout"
    assert co.current_terms(db).text == TERMS
    assert co.require_acceptance_default(db) is True
    body = admin_client.get("/admin/checkout").text
    assert "Look after the device." in body
    assert "Check-out settings saved." in body
    form = _post_form(document_fromstring(admin_client.get("/admin/checkout/edit").text), "/admin/checkout")
    _checkbox(form, "acceptance_default", "Ask recipients to accept by default", checked=True)


def test_the_admin_page_refuses_terms_over_the_limit_and_keeps_the_text(client, admin_client, db):
    long_text = "x" * 20001
    response = admin_client.post("/admin/checkout",
                                 data={"csrf_token": admin_client.csrf_token, "terms": long_text,
                                       "acceptance_default": "on"})
    assert response.status_code == 200
    assert "The terms and conditions must be at most 20000 characters." in response.text
    assert "x" * 200 in response.text
    form = _post_form(document_fromstring(response.text), "/admin/checkout")
    _checkbox(form, "acceptance_default", "Ask recipients to accept by default", checked=True)
    assert co.current_terms(db) is None


def test_the_admin_page_counts_the_versions_and_shows_the_newest_date(client, admin_client):
    admin_client.post("/admin/checkout", data={"csrf_token": admin_client.csrf_token, "terms": "First."})
    admin_client.post("/admin/checkout", data={"csrf_token": admin_client.csrf_token, "terms": "Second."})
    body = admin_client.get("/admin/checkout").text
    assert "Saved versions of the terms" in body
    assert re.search(r"2 \(newest: \d{1,2} [A-Za-z]{3} \d{4}\)", body)


def test_the_admin_page_prefills_the_current_terms(client, admin_client):
    admin_client.post("/admin/checkout", data={"csrf_token": admin_client.csrf_token, "terms": TERMS})
    assert "Look after the device." in admin_client.get("/admin/checkout").text


# ------------------------------------------------------------------ navigation, escaping and help
def test_the_navigation_links_are_where_the_spec_puts_them(client, people, admin_client):
    _sign_in(client, people["viewer"])
    body = client.get("/reports/checkouts").text  # Check-outs is in the Inventory panel.
    page = document_fromstring(body)
    _link(one(page.xpath("//nav[@id='panel-nav']"), "navigation panel"), "/reports/checkouts", "Check-outs")
    assert "Device check-outs" in body
    assert 'href="/admin/checkout"' not in body
    assert not page.xpath("//*[@href='/admin/checkout']")
    admin_body = admin_client.get("/admin/checkout").text
    admin = document_fromstring(admin_body)
    _link(one(admin.find_class("section-tabs"), "settings tabs"), "/admin/checkout", "Device check-out")
    assert "Device check-out" in admin_body
    _link(one(admin.xpath("//main"), "settings content"), "/reports/checkouts", "Device check-outs")


def test_script_text_in_names_notes_and_terms_is_escaped(client, make_asset, people, db):
    _set_terms(db, text="<script>terms</script>")
    asset = make_asset(name="<script>alert(1)</script>")
    _check_out(db, asset, people["alice"], people["editor"], notes="<script>notes</script>")
    _sign_in(client, people["alice"])
    my_body = client.get("/my-assets").text
    assert "&lt;script&gt;terms&lt;/script&gt;" in my_body
    assert "<script>terms</script>" not in my_body
    tab_body = _tab(client, asset).text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in tab_body
    assert "&lt;script&gt;notes&lt;/script&gt;" in tab_body
    assert "<script>alert(1)" not in tab_body
    assert "<script>notes" not in tab_body
    admin_client = _sign_in(client, _user(db, "boss@example.test", "admin"))
    terms_body = admin_client.get("/admin/checkout").text
    assert "&lt;script&gt;terms&lt;/script&gt;" in terms_body
    assert "<script>terms</script>" not in terms_body


def test_the_help_page_explains_checking_devices_out_and_back_in(client, people):
    _sign_in(client, people["viewer"])
    body = client.get("/help/lifecycle").text
    assert "<h2>Checking devices out and back in</h2>" in body
    assert "ISO/IEC 27002 control 5.11" in body
    assert "with a password or with Microsoft" in body
    assert "Device check-outs" in body


def test_date_fields_default_to_today_for_an_old_asset(admin_client, db, make_asset):
    """Review fix: the first version defaulted the check-out date to the asset's creation date and the
    return date to the check-out date, so an editor who kept the default backdated the record."""
    from datetime import date, datetime

    old = make_asset(name="Old laptop")
    old.created_at = datetime(2020, 1, 1)
    db.commit()
    page = admin_client.get(f"/assets/{old.id}?tab=checkout").text
    form = _post_form(document_fromstring(page), f"/assets/{old.id}/checkout")
    assert _field(form, "checked_out_on", "Check-out date", "date").get("value") == date.today().isoformat()
    assert "2020-01-01" not in page


def test_custom_role_checkout_tab_parity_respects_assets_edit_and_people_view(app, db, make_asset, people):
    """#467: custom roles with assets:edit get Check-out recipients only when people:view is also granted."""
    from fastapi.testclient import TestClient
    from app.models import CustomRole
    from app.platform.services import permissions

    def custom_client(areas, email):
        role = CustomRole(name=f"Role {email}", name_key=f"role {email}",
                          permissions=permissions.to_json(permissions.clean({"areas": areas, "actions": []})))
        db.add(role)
        db.flush()
        u = User(email=email, display_name="Custom", role="custom", custom_role_id=role.id, is_active=True)
        db.add(u)
        db.commit()
        c = TestClient(app, follow_redirects=False)
        _sign_in(c, u)
        return c

    asset = make_asset(name="Custom laptop")
    with_people = custom_client({"assets": "edit", "people": "view"}, "co.edit.people@example.test")
    body = _tab(with_people, asset).text
    action = f"/assets/{asset.id}/checkout"
    recipients = _field(_post_form(document_fromstring(body), action), "user_id", "To", "select")
    alice = one(recipients.xpath(".//option[@value=$id]", id=str(people["alice"].id)), "Alice")
    assert text(alice) == "Alice · alice@example.test"
    assert "Alice &middot; alice@example.test" in body

    without_people = custom_client({"assets": "edit"}, "co.edit.nopeople@example.test")
    body_no_people = _tab(without_people, asset).text
    _field(_post_form(document_fromstring(body_no_people), action), "user_id", "To", "select")
    assert "alice@example.test" not in body_no_people

    viewer = custom_client({"assets": "view", "people": "view"}, "co.view@example.test")
    viewer_body = _tab(viewer, asset).text
    assert 'name="user_id"' not in viewer_body
    _assert_absent(document_fromstring(viewer_body), "user_id", action)
