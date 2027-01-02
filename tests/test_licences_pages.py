"""Licences pages (2.38.0, task L1 of docs/M365-LICENCES-SPEC.md; read-only since 3.6.0, issue #418): the licences
list with the leavers who still hold one, the product page, navigation, help, the alert wording, the seed and the
smoke. Prices, costs, counts, renewals and the reclaim CSV are gone."""
from __future__ import annotations

import py_compile
import re
import subprocess
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from lxml.html import document_fromstring, tostring

from app.models import AppSetting, Company, CompanyTenant, CustomRole, LicenceHolder, LicenceProduct, User
from app.platform.services import entitlements, permissions
from tests.html_query import one, text

ROOT = Path(__file__).resolve().parent.parent
TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT_ID = "66666666-7777-8888-9999-000000000000"
E3 = "05e9a617-0261-4cee-bb44-138d3ef5d965"
VISIO = "c5928f49-12ba-48f7-ada3-0d743a3601d5"
STORE = "6470687e-a428-4b7a-bef2-8a291ad947c9"
GONE = "925d32ab-bfa9-499e-92f9-8da5a2edfda4"
NOW = datetime(2026, 11, 26, 7, 30)
PURPOSE_LIST = "Microsoft 365 licences: each product, who holds it, and people who have left but still hold one."
PURPOSE_PAGE = "Who holds this Microsoft 365 licence."
LEAVERS = "Leavers who still hold a licence"


def _heading(doc, title):
    return one([h for h in doc.iter("h2") if text(h) == title], title)


def _rows(doc, title, columns):
    table = one(_heading(doc, title).xpath("following-sibling::*/descendant-or-self::table"), title)
    headers = [text(h) for h in table.xpath("./thead/tr/th[@scope='col']")]
    assert headers == columns
    # DDR-018: card_cells adds two cells (chip, summary) after the columns; they are hidden on desktop.
    return [dict(zip(headers, row.findall("td")[:len(headers)], strict=True)) for row in table.xpath("./tbody/tr")]


def _person(rows, email):
    matches = [row for row in rows if any(email in text(n).split() for n in row["Person"].xpath(".//*"))]
    return one(matches, email)


def _badge(cell, value, *, warn=True):
    badge = one([n for n in cell.xpath(".//*") if "badge" in n.classes and text(n) == value], value)
    assert ("warn" in badge.classes) is warn


def _first_import(doc):
    forms = doc.xpath("//form[@action='/licences/import']")
    assert len(forms) == 1 and forms[0].get("method") == "post"
    return forms[0]


def _user(db, email, role="viewer", **kw):
    user = User(email=email, display_name=kw.pop("display_name", email.split("@")[0].title()), role=role,
                is_active=kw.pop("is_active", True), **kw)
    db.add(user)
    db.commit()
    return user


def _sign_in(client, user):
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


@pytest.fixture
def editor(db):
    return _user(db, "ed@example.test", "editor")


@pytest.fixture
def editor_client(client, editor):
    return _sign_in(client, editor)


def _connect(db):
    """The People import's Entra connection, so the licences pages count as connected."""
    db.add(AppSetting(key="entra_directory", value={"tenant_id": TENANT, "client_id": CLIENT_ID}))
    db.add(AppSetting(key="entra_directory.client_secret", value="not-a-real-fernet-token"))
    db.commit()


def _product(db, sku_id, part, name="", **kw):
    product = LicenceProduct(tenant_id=TENANT, sku_id=sku_id, sku_part_number=part, product_name=name,
                             applies_to=kw.pop("applies_to", "User"),
                             capability_status=kw.pop("capability_status", "Enabled"),
                             gone_at=NOW - timedelta(days=4) if kw.pop("gone", False) else None)
    db.add(product)
    db.commit()
    return product


def _holder(db, product, oid, display_name, email, **kw):
    holder = LicenceHolder(product_id=product.id, entra_object_id=oid, display_name=display_name, email=email,
                           user_id=kw.pop("user_id", None), is_guest=kw.pop("is_guest", False),
                           account_enabled=kw.pop("account_enabled", True), via_group=kw.pop("via_group", False))
    db.add(holder)
    db.commit()
    return holder


def _last_import(db, ok=True, message="Read 4 products and 9 accounts.", at="2026-11-26T07:30:00"):
    db.add(AppSetting(key="licences.last_import", value={"at": at, "ok": ok, "message": message}))
    db.commit()


def _setup(db):
    """Connected, with E3, Visio and a Company SKU."""
    _connect(db)
    e3 = _product(db, E3, "SPE_E3", "Microsoft 365 E3")
    visio = _product(db, VISIO, "VISIOCLIENT", "Visio Plan 2")
    store = _product(db, STORE, "WINDOWS_STORE", "Windows Store for Business", applies_to="Company")
    return e3, visio, store


# ------------------------------------------------------------------ access
@pytest.mark.parametrize("role", ["staff", "viewer"])
@pytest.mark.parametrize("page", ["list", "product"])
def test_staff_and_viewers_are_refused(client, db, role, page):
    _setup(db)
    e3, _, _ = _product_of(db)
    _sign_in(client, _user(db, f"{role}.x@example.test", role))
    path = "/licences" if page == "list" else f"/licences/{e3.id}"
    assert client.get(path).status_code == 403


def _product_of(db):
    e3 = db.query(LicenceProduct).filter_by(sku_id=E3).one()
    visio = db.query(LicenceProduct).filter_by(sku_id=VISIO).one()
    store = db.query(LicenceProduct).filter_by(sku_id=STORE).one()
    return e3, visio, store


def test_anonymous_is_sent_to_sign_in(client):
    response = client.get("/licences")
    assert response.status_code == 303 and response.headers["location"].startswith("/login")


def test_editors_and_admins_read_both_pages(editor_client, admin_client, db):
    _setup(db)
    e3, _, _ = _product_of(db)
    assert editor_client.get("/licences").status_code == 200
    assert admin_client.get("/licences").status_code == 200
    assert editor_client.get(f"/licences/{e3.id}").status_code == 200
    assert admin_client.get(f"/licences/{e3.id}").status_code == 200


def test_an_unknown_product_is_a_404(editor_client, db):
    _connect(db)
    assert editor_client.get("/licences/abc").status_code == 404


# ------------------------------------------------------------------ the page head
@pytest.mark.parametrize("page,purpose", [("list", PURPOSE_LIST), ("product", PURPOSE_PAGE)])
def test_title_and_purpose_lines(admin_client, db, page, purpose):
    _setup(db)
    e3, _, _ = _product_of(db)
    text = admin_client.get("/licences" if page == "list" else f"/licences/{e3.id}").text
    assert purpose in text
    assert "Download CSV" not in admin_client.get("/licences").text
    assert not document_fromstring(admin_client.get("/licences").text).xpath("//*[@href='/licences.csv']")
    assert "Back to licences" in admin_client.get(f"/licences/{e3.id}").text


# ------------------------------------------------------------------ connection and imports
def test_not_connected_notice(admin_client, editor_client, db):
    admin_page = admin_client.get("/licences").text
    editor_page = editor_client.get("/licences").text
    assert "Licences come from the Microsoft 365 tenant the People import reads. Set up its Entra connection first." in admin_page
    assert document_fromstring(admin_page).xpath(
        "//a[@href='/admin/people-import'][normalize-space(.)='Set up the People import']"
    )
    assert not document_fromstring(editor_page).xpath("//*[@href='/admin/people-import']")


def test_connected_but_never_imported(admin_client, db):
    _connect(db)
    assert "Licences have not been imported yet." in admin_client.get("/licences").text


def test_last_import_line(admin_client, db):
    _connect(db)
    _last_import(db)
    assert "Last import 26 Nov 2026, 07:30 UTC: Read 4 products and 9 accounts." in \
        admin_client.get("/licences").text


def test_last_import_failed_badge(admin_client, db):
    _connect(db)
    _last_import(db, ok=False, message="The token was refused.")
    page = admin_client.get("/licences").text
    line = one([n for n in document_fromstring(page).iter() if "last-import" in n.classes], "last import")
    _badge(line, "Failed")
    assert "Last import 26 Nov 2026, 07:30 UTC:" in page and "The token was refused." in page


@pytest.mark.parametrize("missing", ["tenant_id", "client_id", "secret", "all"])
def test_no_import_action_until_entra_is_configured(admin_client, db, missing):
    if missing != "all":
        config = {"tenant_id": TENANT, "client_id": CLIENT_ID}
        config.pop(missing, None)
        db.add(AppSetting(key="entra_directory", value=config))
        if missing != "secret":
            db.add(AppSetting(key="entra_directory.client_secret", value="test-secret"))
        db.commit()
    for previous in (False, True):
        if previous:
            _last_import(db)
        doc = document_fromstring(admin_client.get("/licences").text)
        assert not doc.xpath("//*[@action='/licences/import']")
        assert doc.xpath("//a[@href='/admin/people-import']")


@pytest.mark.parametrize("allowed", [False, True])
def test_licence_import_respects_custom_role_action(client, db, allowed):
    role = CustomRole(name="Reader", name_key="reader", permissions=permissions.to_json(permissions.clean(
        {"areas": {"licences": "view"}, "actions": ["run_connectors"] if allowed else []})))
    db.add(role)
    db.flush()
    _sign_in(client, _user(db, "reader@example.test", "custom", custom_role_id=role.id))
    assert not document_fromstring(client.get("/licences").text).xpath("//form[@action='/licences/import']")
    _connect(db)
    response = client.get("/licences")
    assert response.status_code == 200
    assert len(document_fromstring(response.text).xpath("//form[@action='/licences/import']")) == int(allowed)


def test_import_form_below_the_never_imported_line(admin_client, db):
    _connect(db)
    page = admin_client.get("/licences").text
    form = _first_import(document_fromstring(page))
    assert any(text(n) == "Licences have not been imported yet." for n in form.xpath("preceding::*"))


# ------------------------------------------------------------------ leavers who still hold a licence
def test_leavers_table(admin_client, db):
    e3, _, _ = _setup(db)
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000001", "Pat Left", "pat.left@example.test",
            account_enabled=False)
    page = admin_client.get("/licences").text
    rows = _rows(document_fromstring(page), LEAVERS, ["Person", "Product", "Reason"])
    row = _person(rows, "pat.left@example.test")
    assert "Pat Left" in text(row["Person"])
    link = one(row["Product"].xpath(".//a[@href=$url]", url=f"/licences/{e3.id}"), "leaver product")
    assert text(link) == "Microsoft 365 E3"
    _badge(row["Reason"], "Entra account switched off")
    assert "GBP" not in page and "36.00" not in page


@pytest.mark.parametrize("state,inactive,label", [
    ("disabled", False, "Entra account switched off"),
    ("not_found", False, "Entra account not found in the last people import"),
    ("enabled", True, "Deactivated in this register")])
def test_reason_labels_on_the_leavers_table(admin_client, db, state, inactive, label):
    e3, _, _ = _setup(db)
    person = _user(db, f"{state}@example.test", is_active=not inactive,
                   entra_account_state=state, entra_state_since=NOW if state != "enabled" else None)
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000002", person.display_name, person.email, user_id=person.id)
    page = admin_client.get("/licences").text
    rows = _rows(document_fromstring(page), LEAVERS, ["Person", "Product", "Reason"])
    _badge(_person(rows, person.email)["Reason"], label)


def test_not_in_register_on_the_leavers_table(admin_client, db):
    e3, _, _ = _setup(db)
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000003", "Pat Unknown", "pat.unknown@example.test",
            account_enabled=False)
    page = admin_client.get("/licences").text
    assert "not in the register" in page and "Pat Unknown" in page


def test_leavers_follow_authorised_products_across_pages_and_filters(admin_client, db):
    _connect(db)
    far = Company(name="Elsewhere", name_key="elsewhere")
    db.add(far)
    db.flush()
    db.add(CompanyTenant(company_id=far.id, tenant_id=CLIENT_ID))
    other = _user(db, "other@example.test", company_id=far.id)
    products = [LicenceProduct(tenant_id=TENANT, sku_id=f"sku-{i}", product_name=f"Product {i:02}")
                for i in range(51)]
    foreign = LicenceProduct(tenant_id=CLIENT_ID, sku_id=VISIO, product_name="Private product")
    db.add_all([*products, foreign])
    db.flush()
    last = products[-1]
    _holder(db, last, "left", "Former holder", "left@example.test", account_enabled=False)
    _holder(db, last, "other", "Other company", other.email, user_id=other.id, account_enabled=False)
    _holder(db, foreign, "hidden", "Hidden holder", "hidden@example.test", account_enabled=False)
    for suffix, count in [("", 50), ("?page=2", 1), ("?q=Product+00", 1), ("?q=absent", 0)]:
        response = admin_client.get("/licences" + suffix)
        assert response.status_code == 200
        doc = document_fromstring(response.text)
        rows = _rows(doc, LEAVERS, ["Person", "Product", "Reason"])
        assert len(rows) == 1 and "Former holder" in text(rows[0]["Person"])
        assert rows[0]["Product"].xpath("./a/@href") == [f"/licences/{last.id}"]
        assert "Nobody who has left" not in response.text and "Private product" not in response.text
        if suffix in ("", "?page=2"):
            assert "51 total" in text(one(doc.find_class("pager"), "product pages"))
        if count:
            page = _rows(doc, "Products", ["Product", "Part number", "Status"])
            assert len(page) == count
            assert ("Product 50" in [text(r["Product"]) for r in page]) == (suffix == "?page=2")
        else:
            assert doc.find_class("no-matches")
    assert admin_client.get(f"/licences/{last.id}").status_code == 200
    assert admin_client.get(f"/licences/{foreign.id}").status_code == 404


def test_no_leavers(admin_client, db):
    _setup(db)
    page = admin_client.get("/licences").text
    assert "Nobody who has left holds a licence." in page
    assert "Nothing to reclaim" not in page and "reclaim" not in page.lower()


# ------------------------------------------------------------------ the products table
def test_products_table_has_no_counts_prices_or_renewals(admin_client, db):
    _setup(db)
    page = admin_client.get("/licences").text
    doc = document_fromstring(page)
    _rows(doc, "Products", ["Product", "Part number", "Status"])
    # Keep the page-wide disclosure checks as well as the scoped table checks.
    for cell in doc.xpath("//th | //td"):
        assert text(cell) not in {"Bought", "Assigned", "Not assigned", "Renews", "Price each month", "25", "21", "4"}
    for banned in (">Bought<", ">Assigned<", ">Not assigned<", ">Renews<", ">Price each month<", "Not counted",
                   "16 Dec 2026", "36.00", ">25<", ">21<", ">4<", "10000"):
        assert banned not in page, banned
    assert "Windows Store for Business" in page and "WINDOWS_STORE" in page


def test_gone_card(admin_client, db):
    _setup(db)
    _product(db, GONE, "OLDSKU", "Old product", gone=True)
    _product(db, "77777777-8888-9999-0000-111111111111", "LEGACYSKU", gone=True)
    page = admin_client.get("/licences").text
    _heading(document_fromstring(page), "No longer listed by Microsoft")
    assert "Kept with their description and notes. They come back if Microsoft lists them again." in page
    assert "Old product" in page and "LEGACYSKU" in page  # names, part numbers where there is no name
    assert "prices" not in page


# ------------------------------------------------------------------ the admin card
def test_import_card_only_for_admins_and_no_prices_setting(admin_client, editor_client, db):
    _setup(db)
    page = admin_client.get("/licences").text
    doc = document_fromstring(page)
    assert _first_import(doc) in _heading(doc, "Import").xpath("following-sibling::form[@action='/licences/import']")
    assert "Import and prices" not in [text(h) for h in doc.iter("h2")]
    assert "The register also runs the import every day at 02:10 in your organisation's time zone." in page
    assert not doc.xpath("//*[@action='/licences/settings' or @name='prices']")
    assert "Show licence prices and costs" not in page
    editor = document_fromstring(editor_client.get("/licences").text)
    assert "Import" not in [text(h) for h in editor.iter("h2")]
    assert not editor.xpath("//*[@action='/licences/import']")


# ------------------------------------------------------------------ the product page
@pytest.mark.parametrize("name", ["Plans & <services>", ""])
def test_product_path_keeps_parent_and_names_current_record(admin_client, db, name):
    _connect(db)
    item = _product(db, VISIO, "VISIOCLIENT", name)
    doc = document_fromstring(admin_client.get(f"/licences/{item.id}").text)
    path = one(doc.xpath("//nav[@aria-label='You are here']"), "shared path")
    record = one(path.xpath("./ol/li[last()]/span[@aria-current='page']"), "current product")
    assert text(record) == (name or "VISIOCLIENT") == text(one(doc.xpath("//h1"), "heading"))
    parent = one(record.xpath("../preceding-sibling::li[1]//summary/span[1]"), "parent page")
    assert text(parent) == "Licences"
    assert not path.xpath(".//*[@aria-current='location']")
    assert not record.xpath(".//* | @tabindex")
    assert doc.xpath("//a[@href='/licences'][normalize-space(.)='Back to licences']")


def test_product_page_facts(admin_client, db):
    e3, _, _ = _setup(db)
    page = admin_client.get(f"/licences/{e3.id}").text
    doc = document_fromstring(page)
    for name, value in (("Part number", "SPE_E3"), ("Status", "Enabled")):
        fact = one(doc.xpath("//dt[normalize-space(.)=$name]/following-sibling::*[1][self::dd]", name=name), name)
        assert text(fact) == value
    assert not doc.xpath("//*[@action=$url]", url=f"/licences/{e3.id}/price")
    assert "Assigned" not in [text(n) for n in doc.xpath("//dt | //th | //td")]
    for banned in ("Bought", ">Assigned<", "Not assigned", "Suspended", "Counts towards reclaiming", "Subscriptions",
                   "Renews", "16 Dec 2026", "Price", "36.00", "GBP", f'action="/licences/{e3.id}/price"'):
        assert banned not in page, banned


def test_a_gone_product_says_so(admin_client, db):
    _setup(db)
    gone = _product(db, GONE, "OLDSKU", "Old product", gone=True)
    assert "No longer listed since 22 Nov 2026" in admin_client.get(f"/licences/{gone.id}").text


def test_holders_table(admin_client, db):
    e3, _, _ = _setup(db)
    person = _user(db, "pat.active@example.test", display_name="Pat Active")
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000010", "Pat Active", "pat.active@example.test",
            user_id=person.id)
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000011", "Pat Unknown", "pat.unknown@example.test")
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000012", "Gayle Guest", "gayle@home.test", is_guest=True)
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000013", "Gwen Group", "gwen@example.test", via_group=True)
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000014", "Pat Off", "pat.off@example.test",
            account_enabled=False)
    page = admin_client.get(f"/licences/{e3.id}").text
    doc = document_fromstring(page)
    rows = _rows(doc, "Who holds it", ["Person", "Assigned through", "Account", "Left"])
    active = _person(rows, person.email)
    link = one(active["Person"].xpath(".//a[@href='/people?q=pat.active%40example.test']"), "matched holder")
    assert text(link) == "Pat Active"
    assert not doc.xpath("//*[@href='/people?q=pat.unknown%40example.test']")
    assert "not in the register" in text(_person(rows, "pat.unknown@example.test")["Person"])
    _badge(_person(rows, "gayle@home.test")["Person"], "Guest", warn=False)
    assignments = [text(row["Assigned through"]) for row in rows]
    for value, count in (("A group", 1), ("Directly", 4)):
        assert assignments.count(value) == count
        assert len(doc.xpath("//*[normalize-space(.)=$value and not(*[normalize-space(.)=$value])]",
                             value=value)) == count
    assert text(_person(rows, "gwen@example.test")["Assigned through"]) == "A group"
    assert text(active["Account"]) == "On"
    off = _person(rows, "pat.off@example.test")
    _badge(off["Account"], "Switched off")
    _badge(off["Left"], "Entra account switched off")
    assert page.count("not in the register") == 4  # the three unmatched plus the guest and the switched-off one


def test_people_link_only_when_the_holder_is_matched(admin_client, db):
    e3, _, _ = _setup(db)
    person = _user(db, "pat.active@example.test", display_name="Pat Active")
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000015", "Pat Active", "pat.active@example.test",
            user_id=person.id)
    page = admin_client.get(f"/licences/{e3.id}").text
    # Left shows only when some holder has a reason (here, none has).
    rows = _rows(document_fromstring(page), "Who holds it", ["Person", "Assigned through", "Account"])
    cell = _person(rows, person.email)["Person"]
    assert cell.xpath(".//a[@href='/people?q=pat.active%40example.test'][normalize-space(.)='Pat Active']")
    assert "not in the register" not in page


def test_no_holders(admin_client, db):
    e3, _, _ = _setup(db)
    assert "Nobody holds this licence." in admin_client.get(f"/licences/{e3.id}").text


# ------------------------------------------------------------------ escaping
def test_names_are_escaped_on_both_pages(admin_client, db):
    e3, _, _ = _setup(db)
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000020", "Sam Gone <b>x</b>", "sam.gone@example.test",
            account_enabled=False)
    licences_page = admin_client.get("/licences").text
    product_page = admin_client.get(f"/licences/{e3.id}").text
    for page in (licences_page, product_page):
        assert "<b>x</b>" not in page and "&lt;b&gt;x&lt;/b&gt;" in page


# ------------------------------------------------------------------ navigation
@pytest.mark.parametrize("role,shown", [("editor", True), ("admin", True), ("viewer", False), ("staff", False)])
def test_the_licences_nav_link(client, db, role, shown):
    user = db.query(User).filter_by(email="admin@example.test").one() if role == "admin" \
        else _user(db, f"nav.{role}@example.test", role)
    _sign_in(client, user)
    response = client.get("/")
    if not shown:
        # Preserve the original exclusion even in markup the parser discards.
        assert 'href="/licences"' not in response.text
    if role == "staff":
        # Home redirects staff to My items. Check both the redirect and the navigation they see.
        assert response.status_code == 303 and response.headers["location"] == "/my-assets"
        if response.text.strip():
            assert not document_fromstring(response.text).xpath("//*[@href='/licences']")
        response = client.get("/my-assets")

    assert response.status_code == 200
    doc = document_fromstring(response.text)
    current = "/my-assets" if role == "staff" else "/"
    assert doc.xpath(
        "//nav[@aria-label='Main']//a[@href=$path][@aria-current='page' or @aria-current='true']", path=current
    )
    if shown:
        one(doc.xpath("//*[@data-palette-group='pages']//a[@role='option' and @href='/licences']"),
            "Licences in the page palette")
    else:
        assert not doc.xpath("//*[@href='/licences']")


# ------------------------------------------------------------------ help and wording elsewhere
def test_help_ownership_gains_a_licences_section(admin_client):
    page = admin_client.get("/help/ownership").text
    doc = document_fromstring(page)
    heading = _heading(doc, "Licences from Microsoft 365")
    if entitlements.current(admin_client.app).can_read("intelligence"):  # #1006: the Leavers list comes with Intelligence
        assert _heading(doc, "Leavers and joiners") in heading.xpath("preceding::h2")
    end = _heading(doc, "Classification")
    assert end in heading.xpath("following::h2")
    start = one(heading.xpath("ancestor::section[1]"), "licences help")
    stop = one(end.xpath("ancestor::section[1]"), "classification help")
    siblings = list(start.itersiblings())
    sections = [start, *siblings[:siblings.index(stop)]]
    assert "LicenseAssignment.Read.All" in page and "Organization.Read.All is no longer needed for licences" in page
    assert "grant admin consent again" in page and "leavers who still hold a licence" in page
    for banned in ("reclaim", "price per licence", "Show licence prices", "renewal date passed", "each subscription"):
        for section in sections:
            assert banned not in text(section) and banned not in tostring(section, encoding="unicode")


def test_help_email_names_the_licence_kind(admin_client):
    page = admin_client.get("/help/email").text
    if not entitlements.current(admin_client.app).can_read("intelligence"):
        assert "warranty ending" not in page and "alert list" not in page  # #1006: Core has no email alerts
        return
    assert "(warranty ending, support ending, end of life, contract renewals, supplier reviews due, " \
        "missed owner confirmations and leavers who still hold a Microsoft 365 licence)" in page
    assert "licences to reclaim" not in page and "Microsoft 365 renewals" not in page
    assert "supplier reviews and licences go to the addresses and people the list names" in page


def test_the_email_alert_pages_name_the_licence_kind(admin_client):
    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("Email alerts require Assizio Intelligence")
    assert "leavers who still hold a Microsoft 365 licence" in admin_client.get("/admin/email-alerts").text
    form = admin_client.get("/admin/email-alerts/new").text
    assert "Leavers who still hold a licence" in form
    assert "Licences to reclaim" not in form and "Microsoft 365 renewals" not in form
    assert "Supplier reviews and licences go only to the addresses and people above." in form


def test_the_people_import_page_points_at_licences(admin_client):
    page = admin_client.get("/admin/people-import").text
    assert "The same app registration imports Microsoft 365 licences under" in page
    assert "once it also has LicenseAssignment.Read.All, with admin consent" in page
    assert "Organization.Read.All" not in page
    assert document_fromstring(page).xpath(
        "//p[contains(., 'The same app registration imports Microsoft 365 licences under')]"
        "//a[@href='/licences'][normalize-space(.)='Licences']"
    )


# ------------------------------------------------------------------ the seed and the smoke
def test_the_seed_script_compiles():
    seed = ROOT / "dev/probes/seed_licences.py"
    if not seed.is_file():
        pytest.skip("Internal seed script is not part of the public Core export")
    py_compile.compile(str(seed), doraise=True)


def test_the_seed_uses_the_shared_app_registration():
    seed = ROOT / "dev/probes/seed_licences.py"
    if not seed.is_file():
        pytest.skip("Internal seed script is not part of the public Core export")
    source = seed.read_text(encoding="utf-8")
    assert "teams.save_directory" in source and "licences.last_import" in source
    assert "LicenceProduct" in source and "LicenceHolder" in source
    assert "LicenceSubscription" not in source and "price" not in source


def test_the_smoke_script_passes_bash_n():
    smoke = ROOT / "scripts/smoke-licences.sh"
    if not smoke.is_file():
        pytest.skip("Internal smoke script is not part of the public Core export")
    assert smoke.exists()
    assert subprocess.run(["bash", "-n", str(smoke)], capture_output=True).returncode == 0


def test_the_smoke_checks_the_removed_parts_are_gone():
    smoke_path = ROOT / "scripts/smoke-licences.sh"
    if not smoke_path.is_file():
        pytest.skip("Internal smoke script is not part of the public Core export")
    smoke = smoke_path.read_text(encoding="utf-8")
    assert "/licences.csv" in smoke and "404" in smoke and "prices=on" not in smoke
    assert "/licences/abc" in smoke and "Leavers who still hold a licence" in smoke


def test_the_smoke_runner_lists_the_new_smoke_last():
    runner = ROOT / "dev/probes/run-smokes.sh"
    if not runner.is_file():
        pytest.skip("Internal smoke runner is not part of the public Core export")
    names = re.search(r"for s in ([^;]+); do",
                      runner.read_text(encoding="utf-8")).group(1).split()
    assert names[-1] == "smoke-tenants-roles.sh"


# ------------------------------------------------------------------ DDR-018: the phone cards
def _card_table(doc, title):
    table = one(_heading(doc, title).xpath("following-sibling::*/descendant-or-self::table"), title)
    assert "is-cards" in table.classes and "list" in table.classes
    return table


def test_leavers_cards_show_the_product_and_the_entra_warning(admin_client, db):
    e3, _, _ = _setup(db)
    _holder(db, e3, "aaaaaaaa-0000-0000-0000-000000000009", "Pat Left", "pat.left@example.test",
            account_enabled=False)
    table = _card_table(document_fromstring(admin_client.get("/licences").text), LEAVERS)
    row = one(table.xpath("./tbody/tr"), "leaver row")
    assert "Pat Left" in text(one(row.xpath("./td[@data-card='title']"), "title cell"))
    summary = one(row.xpath("./td[contains(@class,'card-summary')]"), "summary")
    assert text(one(summary.find_class("card-sub"), "sub")).startswith("pat.left@example.test")
    assert text(one(summary.find_class("card-facts"), "facts")) == "Microsoft 365 E3"
    assert text(one(row.xpath("./td[contains(@class,'card-chip')]"), "chip")) == "Entra account switched off"


def test_product_cards_show_the_part_number_and_a_chip_only_when_not_enabled(admin_client, db):
    _setup(db)
    _product(db, "bbbbbbbb-0000-0000-0000-00000000000b", "SUSPENDED_PLAN", "Suspended plan", capability_status="Suspended")
    table = _card_table(document_fromstring(admin_client.get("/licences").text), "Products")
    rows = table.xpath("./tbody/tr")
    assert len(rows) == len(table.xpath("./tbody/tr/td[@data-card='title']")) == 4
    by_summary = {text(r.xpath("./td[contains(@class,'card-summary')]")[0]): text(r.xpath("./td[contains(@class,'card-chip')]")[0])
                  for r in rows}
    assert by_summary["SPE_E3"] == "" and by_summary["VISIOCLIENT"] == ""
    assert by_summary["SUSPENDED_PLAN"] == "Suspended"
