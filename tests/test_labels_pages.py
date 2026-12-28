"""QR labels and the short link (docs/RECS-LABELS-SPEC.md calls 8 to 12, Task X2): the short link signed out, as each
role, for a tag-limited editor and for Staff; the designer by ids, by filter and by one asset; the PDF; the register
address in the QR code; the remembered choice; the cap; Staff refused; and the pages with script off.

The router is app/register/routes/labels.py. Until the release owner adds ``labels`` to ROUTER_MODULES, the app fixture here
includes it, and the whole-app route rules from tests/test_route_security.py run over it too.
"""
from __future__ import annotations

import re
from html import unescape
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import Asset, AssetConfirmation, AuditEvent, LabelPreference, User, today_utc
from app.register.routes import labels as label_routes
from app.register.services import labels as label_service
from app.platform.services import site
from app.register.services import tags
from tests.conftest import _test_router
from tests.html_query import one, text
from tests.test_confirmation_foundation import ACTOR, _team, _user
from tests.test_route_security import (  # noqa: F401 - the whole-app rules, run over this router as well
    test_every_non_public_route_has_an_auth_dependency,
    test_every_protected_route_refuses_anonymous_callers,
    test_every_state_changing_route_has_the_csrf_dependency,
    test_every_state_changing_route_rejects_a_missing_csrf_token,
)
from tests.template_files import TemplateTree
from tests import paid_rows

BASE = "https://assets.example.org"
TEMPLATES = TemplateTree()


@pytest.fixture()
def app(settings):
    """The register app with this router included (until ROUTER_MODULES names it)."""
    from app.main import create_app

    application = create_app(settings)
    application.include_router(_test_router)
    application.include_router(label_routes.router)
    engine = application.state.engine
    yield application
    engine.dispose()


@pytest.fixture()
def world(db, make_asset):
    people = {role: _user(db, f"{role}@example.test", role) for role in ("viewer", "editor", "staff")}
    people["admin"] = db.query(User).filter_by(email="admin@example.test").one()  # the bootstrap Admin
    staff = people["staff"]
    _team(db, "Print team", staff)
    laptop = make_asset(name="Laptop <b>one</b>", category="hardware", owner_id=staff.id)
    teamed = make_asset(name="Team kit", category="hardware", owner_group="Print team")
    retired = make_asset(name="Old kit", category="hardware", owner_id=staff.id, lifecycle_stage="retired")
    stranger = make_asset(name="Not theirs", category="hardware")
    server = make_asset(name="Server two", category="hardware")
    servers = tags.create_tag(db, "Servers", ACTOR)
    db.commit()
    assert tags.apply_form_tags(db, server, "Servers") == []
    db.commit()
    limited = _user(db, "limited@example.test", "editor")
    paid_rows.set_limits(db, [servers.id], ACTOR, user=limited)
    db.commit()
    people["limited"] = limited
    return {"people": people, "laptop": laptop, "teamed": teamed, "retired": retired, "stranger": stranger,
            "server": server}


@pytest.fixture()
def clients(app, world):
    """Signed-in clients by role. Each carries its CSRF token as ``csrf_token``."""
    return {role: _client(app, person) for role, person in world["people"].items()}


def _client(app, person) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{person.id}")
    assert response.status_code == 200, response.text
    client.csrf_token = response.json()["csrf"]
    return client


def _f(client, **fields) -> dict:
    """A form with the client's CSRF token; list values stay lists."""
    return {**fields, "csrf_token": client.csrf_token}


def _capture_pdf(monkeypatch) -> list:
    """Replaces the PDF maker with a recorder so a test can see which labels a route built."""
    seen: list = []

    def fake(items, preset, start=1):
        seen.append({"items": items, "preset": preset, "start": start})
        return b"%PDF-1.4 recorded\n"

    monkeypatch.setattr(label_service, "pdf", fake)
    return seen


# ------------------------------------------------------------------ the short link

def test_signed_out_the_short_link_goes_to_sign_in_and_shows_nothing_of_the_asset(app, world):
    laptop = world["laptop"]
    anonymous = TestClient(app, follow_redirects=False)
    response = anonymous.get(f"/a/{laptop.asset_tag}")
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/login?") and "next=" in location
    page = anonymous.get(location)
    assert page.status_code == 200
    # The tag reaches the sign-in page only as the hidden ``next`` value the brief asks for, never as text.
    doc = document_fromstring(page.text)
    forms = doc.xpath("//form[@action='/login']")
    login = one([f for f in forms if f.get("method", "").lower() == "post"], "sign-in form")
    field = one(doc.xpath("//input[@name='next']"), "return path")
    assert field.xpath("ancestor::form") == [login] and field.get("type", "").lower() == "hidden"
    assert "form" not in field.attrib or field.get("form") == login.get("id")
    assert field.get("value") == f"/a/{laptop.asset_tag}"
    del field.attrib["value"]
    # Count the original source too. Parsing can discard comments or duplicate attributes.
    assert page.text.count(laptop.asset_tag) <= 1
    assert unescape(page.text).count(laptop.asset_tag) == 1
    assert laptop.asset_tag not in "".join(doc.xpath("//text()"))
    assert all(laptop.asset_tag not in value for value in doc.xpath("//@*"))
    assert "Laptop" not in page.text


def _same_but_for_the_tag(page, unknown_tag_page, tag: str, unknown: str) -> bool:
    """The generic 404 page echoes the path asked for in its report link; apart from that the pages are identical."""
    return page.text.replace(tag, "TAG") == unknown_tag_page.text.replace(unknown, "TAG")


def test_readers_who_can_see_the_asset_are_sent_to_its_page(clients, world):
    for role in ("viewer", "editor", "admin"):
        response = clients[role].get(f"/a/{world['laptop'].asset_tag.lower()}")  # the tag is case-insensitive
        assert response.status_code == 303, role
        assert response.headers["location"] == f"/assets/{world['laptop'].id}", role


def test_a_tag_limited_editor_gets_not_found_outside_the_tag_exactly_as_for_an_unknown_tag(clients, world):
    limited = clients["limited"]
    inside = limited.get(f"/a/{world['server'].asset_tag}")
    assert inside.status_code == 303 and inside.headers["location"] == f"/assets/{world['server'].id}"
    outside = limited.get(f"/a/{world['laptop'].asset_tag}")
    unknown = limited.get("/a/HW-999999")
    assert outside.status_code == 404 and unknown.status_code == 404
    assert _same_but_for_the_tag(outside, unknown, world["laptop"].asset_tag, "HW-999999")
    assert "Laptop" not in outside.text


def test_staff_owner_sees_the_confirmation_page_and_confirming_is_recorded_and_audited(clients, world, db):
    staff, laptop = clients["staff"], world["laptop"]
    page = staff.get(f"/a/{laptop.asset_tag}")
    assert page.status_code == 200
    assert "Do you have this device?" in page.text and laptop.asset_tag in page.text
    assert "Laptop &lt;b&gt;one&lt;/b&gt;" in page.text and "I have this device" in page.text
    response = staff.post(f"/a/{laptop.asset_tag}/confirm", data=_f(staff))
    assert response.status_code == 303 and response.headers["location"] == "/my-assets"
    db.expire_all()
    fresh = db.get(Asset, laptop.id)
    assert fresh.last_reviewed == today_utc() and fresh.next_review is not None
    rows = db.query(AssetConfirmation).filter_by(asset_id=laptop.id).all()
    assert [row.kind for row in rows] == ["owner"]
    events = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=laptop.id, action="review").all()
    assert any(event.actor == "staff@example.test" for event in events)
    flash = staff.get("/my-assets").text
    assert f"{laptop.asset_tag} confirmed" in flash


def test_staff_who_own_the_device_through_their_team_may_confirm_it(clients, world, db):
    staff, teamed = clients["staff"], world["teamed"]
    assert staff.get(f"/a/{teamed.asset_tag}").status_code == 200
    assert staff.post(f"/a/{teamed.asset_tag}/confirm", data=_f(staff)).status_code == 303
    rows = db.query(AssetConfirmation).filter_by(asset_id=teamed.id).all()
    assert [row.kind for row in rows] == ["owner"] and rows[0].team_id is not None


def test_staff_who_do_not_own_the_device_get_not_found_and_nothing_changes(clients, world, db):
    staff, stranger = clients["staff"], world["stranger"]
    page = staff.get(f"/a/{stranger.asset_tag}")
    unknown = staff.get("/a/HW-999999")
    assert page.status_code == 404 and _same_but_for_the_tag(page, unknown, stranger.asset_tag, "HW-999999")
    assert staff.post(f"/a/{stranger.asset_tag}/confirm", data=_f(staff)).status_code == 404
    assert db.query(AssetConfirmation).filter_by(asset_id=stranger.id).count() == 0


def test_only_staff_can_use_the_confirm_post(clients, world, db):
    viewer, laptop = clients["viewer"], world["laptop"]
    assert viewer.post(f"/a/{laptop.asset_tag}/confirm", data=_f(viewer)).status_code == 404
    assert db.query(AssetConfirmation).filter_by(asset_id=laptop.id).count() == 0


def test_a_retired_device_shows_no_form_and_its_confirm_says_why(clients, world, db):
    staff, retired = clients["staff"], world["retired"]
    page = staff.get(f"/a/{retired.asset_tag}")
    assert page.status_code == 200 and "is retired, so it is not confirmed" in page.text
    assert "I have this device" not in page.text
    response = staff.post(f"/a/{retired.asset_tag}/confirm", data=_f(staff))
    assert response.status_code == 303 and response.headers["location"] == "/my-assets"
    assert "is retired, so it is not confirmed" in staff.get("/my-assets").text
    assert db.query(AssetConfirmation).filter_by(asset_id=retired.id).count() == 0


# ------------------------------------------------------------------ the designer

def _assert_single_label(page):
    assert page.status_code == 200
    statuses = document_fromstring(page.text).xpath("//*[@role='status']")
    count = one([node for node in statuses if "label-count" in node.classes], "label count")
    assert text(count) == "1 label"


def _designer(page):
    return one(document_fromstring(page).xpath("//form[@method='get'][@action='/labels']"), "label designer")


def _field(form, value):
    return one(form.xpath(".//input[@type='checkbox'][@name='fields'][@value=$key]", key=value), value)


def test_the_designer_takes_ids_a_filter_or_one_asset(clients, world, db):
    viewer = clients["viewer"]
    laptop, server = world["laptop"], world["server"]
    both = viewer.get(f"/labels?ids={laptop.id}&ids={server.id}")
    assert both.status_code == 200 and "2 labels" in both.text
    _assert_single_label(viewer.get(f"/labels?asset={laptop.id}"))
    hardware = db.query(Asset).filter_by(category="hardware").count()
    by_filter = viewer.get("/labels?query=category%3Dhardware")
    assert by_filter.status_code == 200 and f"{hardware} labels" in by_filter.text


def test_hidden_ids_are_dropped_and_the_designer_says_so(clients, world):
    limited = clients["limited"]
    page = limited.get(f"/labels?ids={world['laptop'].id}&ids={world['server'].id}")
    _assert_single_label(page)
    assert "1 record you cannot see was left out" in page.text
    assert world["laptop"].asset_tag not in page.text


def test_a_filter_is_applied_for_the_reader_so_a_limited_editor_sees_only_their_tag(clients, world):
    page = clients["limited"].get("/labels?query=category%3Dhardware")
    _assert_single_label(page)


def test_the_designer_shows_each_presets_note_and_what_it_fits(clients, world):
    viewer, asset = clients["viewer"], world["laptop"]
    roll = viewer.get(f"/labels?asset={asset.id}&preset=dymo_99012")
    assert "Start position" not in roll.text
    smallest = viewer.get(f"/labels?asset={asset.id}&preset=avery_l7651")
    assert "Only the QR code and the tag fit on these labels." in smallest.text
    assert "disabled" in _field(_designer(smallest.text), "name").attrib
    sheet = viewer.get(f"/labels?asset={asset.id}&preset=avery_l7160")
    form = _designer(sheet.text)
    start = one(form.xpath(".//select[@name='start']"), "start position")
    assert start.get("id") and form.xpath("//*[@id=$key]", key=start.get("id")) == [start]
    label = one(form.xpath(".//label[@for=$key]", key=start.get("id")), "start position label")
    assert text(label) == "Start position"
    assert text(one(start.xpath(".//option[@value='21']"), "position 21")) == "21"
    for key, preset in label_service.PRESETS.items():
        assert preset.name in sheet.text, key


def test_over_the_cap_nothing_is_offered_for_printing_and_nothing_is_made(monkeypatch, clients, world):
    monkeypatch.setattr(label_service, "MAX_LABELS", 2)
    seen = _capture_pdf(monkeypatch)
    viewer = clients["viewer"]
    ids = [world["laptop"].id, world["server"].id, world["teamed"].id]
    page = viewer.get("/labels?" + "&".join(f"ids={i}" for i in ids))
    assert "More than 2 labels are chosen" in page.text
    assert "Download PDF" not in page.text and "Preview first sheet" not in page.text
    by_filter = viewer.get("/labels?query=category%3Dhardware")
    assert "More than 2 labels are chosen" in by_filter.text
    refused = viewer.post("/labels.pdf", data=_f(viewer, ids=[str(i) for i in ids]))
    assert refused.status_code == 303 and refused.headers["location"].startswith("/labels")
    assert "nothing is printed" in viewer.get(refused.headers["location"]).text
    preview = viewer.get("/labels/preview.pdf?" + "&".join(f"ids={i}" for i in ids))
    assert preview.status_code == 303
    assert seen == []


def test_no_visible_assets_sends_the_reader_back_with_a_message(clients, world):
    limited = clients["limited"]
    response = limited.post("/labels.pdf", data=_f(limited, ids=[str(world["laptop"].id)]))
    assert response.status_code == 303 and response.headers["location"].startswith("/labels")
    assert "There is nothing to print" in limited.get(response.headers["location"]).text


def test_staff_are_refused_the_designer_the_preview_and_the_download(clients, world):
    staff = clients["staff"]
    assert staff.get(f"/labels?asset={world['laptop'].id}").status_code == 403
    assert staff.get(f"/labels/preview.pdf?asset={world['laptop'].id}").status_code == 403
    assert staff.post("/labels.pdf", data=_f(staff, ids=[str(world["laptop"].id)])).status_code == 403


def test_the_designer_is_plain_forms_that_work_with_script_off(clients, world):
    viewer = clients["viewer"]
    page = viewer.get(f"/labels?asset={world['laptop'].id}")
    assert page.status_code == 200
    designer = _designer(page.text)
    download = one(designer.xpath("//form[@action='/labels.pdf'][@method='post']"), "PDF download")
    for form, caption in ((designer, "Update labels"), (download, "Download PDF")):
        assert text(one(form.xpath(".//button[@type='submit']"), caption)) == caption
    state = [(field.get("name"), field.get("value"))
             for field in download.xpath(".//input[@type='hidden'][@name!='csrf_token']")]
    assert ("asset", str(world["laptop"].id)) in state
    preview = one(designer.xpath("//a[@href=$url]", url="/labels/preview.pdf?" + urlencode(state)), "PDF preview")
    assert text(preview) == "Preview first sheet"
    for name in ("labels.html", "short_link_confirm.html"):
        source = (TEMPLATES / name).read_text(encoding="utf-8")
        assert 'style="' not in source and "<style" not in source
        assert not re.search(r"\son[a-z]+\s*=", source)  # no event handler attributes
        assert "\u2014" not in source and "\u2013" not in source  # no em or en dashes


# ------------------------------------------------------------------ the PDF

def test_the_preview_is_an_inline_pdf_of_the_first_sheet_and_nothing_is_saved(clients, world, db, make_asset,
                                                                              monkeypatch):
    seen = _capture_pdf(monkeypatch)
    for n in range(25):
        make_asset(name=f"Spare {n}", category="hardware")
    viewer = clients["viewer"]
    response = viewer.get("/labels/preview.pdf?query=category%3Dhardware&preset=avery_l7160")
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"].startswith("inline")
    assert response.headers["cache-control"] == "no-store"
    assert len(seen[-1]["items"]) == 21  # one sheet of the L7160
    assert viewer.get("/labels/preview.pdf?query=category%3Dhardware&preset=avery_l7160&start=5").status_code == 200
    assert len(seen[-1]["items"]) == 17 and seen[-1]["start"] == 5
    assert db.get(LabelPreference, world["people"]["viewer"].id) is None  # a preview saves no choice


def test_the_real_preview_and_download_are_pdfs_with_their_headers(clients, world):
    viewer = clients["viewer"]
    preview = viewer.get(f"/labels/preview.pdf?asset={world['laptop'].id}")
    assert preview.status_code == 200 and preview.content.startswith(b"%PDF-")
    assert preview.headers["cache-control"] == "no-store"
    download = viewer.post("/labels.pdf", data=_f(viewer, ids=[str(world["laptop"].id), str(world["server"].id)]))
    assert download.status_code == 200 and download.content.startswith(b"%PDF-")
    assert download.headers["content-type"] == "application/pdf"
    assert download.headers["content-disposition"].startswith('attachment; filename="labels-')
    assert download.headers["cache-control"] == "no-store"


def test_each_qr_code_holds_the_register_address_with_the_tag(clients, world, db, monkeypatch):
    seen = _capture_pdf(monkeypatch)
    site.save_register_address(db, BASE, False, ACTOR)
    db.commit()
    viewer, server = clients["viewer"], world["server"]
    assert viewer.post("/labels.pdf", data=_f(viewer, ids=[str(server.id)])).status_code == 200
    item = seen[-1]["items"][0]
    assert item.url == f"{BASE}/a/{server.asset_tag}"
    assert label_service.qr_svg(item.url) in label_service.sheet_html(seen[-1]["items"], seen[-1]["preset"])


def test_without_a_register_address_labels_carry_no_link(clients, world, db, monkeypatch):
    """The Host header is the sender's to choose, so it never becomes a printed link (#1008)."""
    seen = _capture_pdf(monkeypatch)
    site.save_register_address(db, "", False, ACTOR)
    db.commit()
    viewer, server = clients["viewer"], world["server"]
    assert viewer.post("/labels.pdf", data=_f(viewer, ids=[str(server.id)])).status_code == 200
    assert seen[-1]["items"][0].url == ""


def test_the_chosen_preset_and_fields_are_remembered_and_preselected(clients, world, db):
    viewer, laptop = clients["viewer"], world["laptop"]
    response = viewer.post("/labels.pdf", data=_f(viewer, ids=[str(laptop.id)], preset="dymo_99012",
                                                  start="1", fields=["serial", "name"]))
    assert response.status_code == 200 and response.content.startswith(b"%PDF-")
    row = db.get(LabelPreference, world["people"]["viewer"].id)
    assert row is not None and row.preset == "dymo_99012" and row.fields == ["name", "serial"]
    page = viewer.get(f"/labels?ids={laptop.id}")
    form = _designer(page.text)
    selected = one(form.xpath(".//select[@name='preset']//option[@selected]"), "selected preset")
    assert selected.get("value") == "dymo_99012"
    for key in ("serial", "name"):
        assert "checked" in _field(form, key).attrib
    assert "checked" not in _field(form, "organisation").attrib
    assert not form.xpath("//*[@value='organisation'][@checked]")


def test_a_preset_that_fits_no_field_keeps_none_in_the_saved_choice(clients, world, db):
    viewer, laptop = clients["viewer"], world["laptop"]
    assert viewer.post("/labels.pdf", data=_f(viewer, ids=[str(laptop.id)], preset="avery_l7651",
                                              fields=["name"])).status_code == 200
    row = db.get(LabelPreference, world["people"]["viewer"].id)
    assert row.preset == "avery_l7651" and row.fields == []  # the QR and the tag only: nothing else is saved
    assert label_service.preference(db, world["people"]["viewer"]) == ("avery_l7651", [])


def test_a_busy_pdf_renderer_answers_503_with_retry_after_for_labels(clients, world):
    from app.reporting.services import report_export

    viewer = clients["viewer"]
    held = [report_export._PDF_SLOTS.acquire(blocking=False) for _ in range(report_export.PDF_MAX_CONCURRENT)]
    try:
        busy = viewer.post("/labels.pdf", data=_f(viewer, ids=[str(world["laptop"].id)]))
        assert busy.status_code == 503 and busy.headers["retry-after"] == str(report_export.PDF_RETRY_AFTER_SECONDS)
        preview = viewer.get(f"/labels/preview.pdf?asset={world['laptop'].id}")
        assert preview.status_code == 503 and "Retry-After" in preview.headers
    finally:
        for _ in held:
            report_export._PDF_SLOTS.release()
    assert viewer.post("/labels.pdf", data=_f(viewer, ids=[str(world["laptop"].id)])).status_code == 200
