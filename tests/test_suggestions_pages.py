"""Unified Governance Inbox pages (Wave 17, Item 15; DDR-039): access, filters, dual Option A / Option C layouts,
dismiss/snooze/reopen/recheck/assign, send to service desk, and Admins' thresholds.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.collaboration.routes import suggestions as suggestion_routes
from app.collaboration.services import operational_cases, service_desk, suggestion_inbox
from app.models import AuditEvent, Company, CustomRole, Suggestion, User, today_utc, utcnow
from app.platform.services import permissions
from app.register.services import tags
from tests import paid_rows
from tests.conftest import _test_router
from tests.html_query import one, text as node_text
from tests.test_confirmation_foundation import ACTOR, _user
from tests.test_licences_pages import _connect, _product
from tests.test_route_security import (  # noqa: F401 - the whole-app rules, run over this router as well
    test_every_non_public_route_has_an_auth_dependency,
    test_every_protected_route_refuses_anonymous_callers,
    test_every_state_changing_route_has_the_csrf_dependency,
    test_every_state_changing_route_rejects_a_missing_csrf_token,
)

LICENCE_LABEL = "Unused licences before renewal"  # removed in 3.6.0 (#418)


@pytest.fixture()
def app(settings):
    from app.main import create_app

    application = create_app(settings)
    application.include_router(_test_router)
    application.include_router(suggestion_routes.router)
    engine = application.state.engine
    yield application
    engine.dispose()


def _client(app, person: User) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{person.id}")
    assert response.status_code == 200, response.text
    client.csrf_token = response.json()["csrf"]
    return client


def _f(client, **fields) -> dict:
    return {**fields, "csrf_token": client.csrf_token}


def _custom(db, name: str, grants: dict) -> User:
    role = CustomRole(name=name, name_key=name.lower(), permissions=permissions.to_json(permissions.clean(grants)))
    db.add(role)
    db.commit()
    user = User(email=f"{name.lower().replace(' ', '.')}@example.test", display_name=name, role="custom",
                custom_role_id=role.id, is_active=True)
    db.add(user)
    db.commit()
    return user


@pytest.fixture()
def world(db, make_asset):
    """Records for every check, evaluated into unified stored Suggestion rows."""
    today, now = today_utc(), utcnow()
    people = {
        "admin": db.query(User).filter_by(email="admin@example.test").one(),
        "editor": _user(db, "ed@example.test", "editor"),
        "viewer": _user(db, "vi@example.test", "viewer"),
        "staff": _user(db, "st@example.test", "staff"),
        "owner": _user(db, "owner@example.test", "editor"),
    }
    gone = _user(db, "gone@example.test", "viewer")
    gone.is_active = False
    db.commit()
    acme = Company(name="Acme", name_key="acme")
    db.add(acme)
    db.commit()
    north = tags.create_tag(db, "North", ACTOR)
    db.commit()
    assets = {
        "laptop": make_asset(name="Laptop A", warranty_end=today + timedelta(days=30), owner_id=people["owner"].id,
                             owner_group="Field"),
        "hidden": make_asset(name="Other company device", warranty_end=today, company_id=acme.id),
        "server": make_asset(name="Server B", warranty_end=today - timedelta(days=5), owner_group="Office"),
        "tagged": make_asset(name="Tagged C", warranty_end=today + timedelta(days=20)),
        "untagged": make_asset(name="Untagged D", warranty_end=today + timedelta(days=20)),
        "old": make_asset(name="Old E", last_seen=now - timedelta(days=60)),
        "leaver": make_asset(name="Leaver laptop", owner_id=gone.id, assigned_user_id=gone.id),
    }
    assert tags.apply_form_tags(db, assets["tagged"], "North") == []
    db.commit()
    limited = _user(db, "lim@example.test", "editor")
    paid_rows.set_limits(db, [north.id], ACTOR, user=limited)
    db.commit()
    people["limited"] = limited
    people["custom_view"] = _custom(db, "Assets viewer", {"areas": {"assets": "view"}})
    people["custom_edit"] = _custom(db, "Assets editor", {"areas": {"assets": "edit"}})
    people["custom_send"] = _custom(db, "Sender", {"areas": {"assets": "view"}, "actions": ["send_records"]})
    _connect(db)
    _product(db, "sku-1", "SPE_E3", "Microsoft 365 E3")
    service_desk.add_address(db, "desk@example.org", "Service desk", ACTOR)
    db.commit()

    suggestion_inbox.evaluate(db, today=today, now=now, rule_keys=["leaver", "warranty", "unseen", "end_of_support"])
    db.commit()
    # Assign the laptop's warranty case to people["owner"] so the Owner filter has a case owner to pick
    laptop_case = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=assets["laptop"].id).one()
    operational_cases.change(
        db, people["admin"], laptop_case.id, "assign",
        revision=laptop_case.case_revision, reason="Initial owner", owner_id=people["owner"].id,
    )
    db.commit()
    return {"people": people, "assets": assets, "north": north, "acme": acme, "today": today, "now": now,
            "laptop_case": laptop_case}


@pytest.fixture()
def clients(app, world):
    return {role: _client(app, person) for role, person in world["people"].items()}


def _row_id(db, rule_key: str, asset_id: int) -> int:
    return db.query(Suggestion).filter_by(rule_key=rule_key, entity_id=asset_id).one().id


def _assert_no_actions(html, *urls):
    targets = document_fromstring(html).xpath("//@action | //@formaction")
    for url in urls:
        assert f'action="{url}"' not in html
        assert url not in targets


# ----------------------------------------------------------------------------- who sees the page

def test_the_page_lists_what_each_reader_may_see(world, clients):
    admin = clients["admin"]
    page = admin.get("/suggestions")
    assert page.status_code == 200
    for name in ("Laptop A", "Server B", "Tagged C", "Untagged D", "Old E", "Leaver laptop"):
        assert name in page.text
    assert LICENCE_LABEL not in page.text and "Microsoft 365 E3" not in page.text
    assert "Other company device" not in page.text
    # DDR-039: both Option A (Detailed list) and Option C (Compact triage) are available via toggle
    assert "Detailed list" in page.text and "Compact triage" in page.text
    split_page = admin.get("/suggestions?layout=split")
    assert split_page.status_code == 200 and 'id="case-inspector"' in split_page.text

    viewer = clients["viewer"].get("/suggestions")
    assert viewer.status_code == 200 and "Laptop A" in viewer.text
    _assert_no_actions(viewer.text, "/send", "/suggestions/refresh")


def test_staff_see_no_page_and_cannot_post(world, clients):
    staff = clients["staff"]
    cid = world["laptop_case"].id
    assert staff.get("/suggestions").status_code == 403
    assert staff.post(f"/suggestions/inbox/{cid}/dismiss", data=_f(staff, reason="No")).status_code == 403
    assert staff.post(f"/suggestions/inbox/{cid}/recheck", data=_f(staff)).status_code == 403
    assert staff.post("/suggestions/refresh", data=_f(staff)).status_code == 403


def test_a_viewer_cannot_post_a_dismissal_recheck_refresh_or_threshold(world, clients):
    viewer = clients["viewer"]
    cid = world["laptop_case"].id
    assert viewer.post(f"/suggestions/inbox/{cid}/dismiss", data=_f(viewer, reason="No")).status_code == 403
    assert viewer.post(f"/suggestions/inbox/{cid}/snooze", data=_f(viewer, days="30")).status_code == 403
    assert viewer.post(f"/suggestions/inbox/{cid}/recheck", data=_f(viewer)).status_code == 403
    assert viewer.post("/suggestions/refresh", data=_f(viewer)).status_code == 403
    assert viewer.get("/admin/suggestions").status_code == 403
    assert viewer.post("/admin/suggestions", data=_f(viewer, warranty="120")).status_code == 403


def test_an_editor_sees_case_actions_recheck_and_send_but_not_thresholds(world, clients):
    editor = clients["editor"]
    cid = world["laptop_case"].id
    page = editor.get("/suggestions")
    assert f"/suggestions/inbox/{cid}/update" in page.text
    assert f"/suggestions/inbox/{cid}/recheck" in page.text
    assert 'action="/send"' in page.text
    assert editor.get("/admin/suggestions").status_code == 403
    assert editor.post("/admin/suggestions", data=_f(editor, warranty="120")).status_code == 403


def test_the_admin_thresholds_page_is_admins_only_and_custom_roles_are_refused(world, clients):
    assert clients["custom_edit"].get("/admin/suggestions").status_code == 403
    assert clients["custom_send"].post("/admin/suggestions", data=_f(clients["custom_send"], warranty="120")).status_code == 403


def test_a_custom_role_with_assets_view_reads_but_cannot_dismiss(world, clients, db):
    view = clients["custom_view"]
    cid = world["laptop_case"].id
    page = view.get("/suggestions")
    assert page.status_code == 200 and "Laptop A" in page.text
    assert f"/suggestions/inbox/{cid}/dismiss" not in page.text
    assert view.post(f"/suggestions/inbox/{cid}/dismiss", data=_f(view, reason="Nope")).status_code == 403
    db.expire_all()
    assert db.get(Suggestion, cid).status == "pending"


def test_a_custom_role_with_assets_edit_can_dismiss(world, clients, db):
    edit = clients["custom_edit"]
    cid = world["laptop_case"].id
    rev = str(db.get(Suggestion, cid).case_revision)
    resp = edit.post(f"/suggestions/inbox/{cid}/dismiss", data=_f(edit, reason="Replacement ordered", case_revision=rev))
    assert resp.status_code == 303
    db.expire_all()
    assert db.get(Suggestion, cid).status == "dismissed"


def test_a_custom_role_sees_the_send_form_only_with_send_records(world, clients):
    assert 'action="/send"' in clients["custom_send"].get("/suggestions").text
    _assert_no_actions(clients["custom_view"].get("/suggestions").text, "/send")


def test_a_tag_limited_editor_never_sees_or_acts_on_an_asset_outside_the_tag(world, clients, db):
    limited = clients["limited"]
    page = limited.get("/suggestions")
    assert "Tagged C" in page.text and "Untagged D" not in page.text and "Laptop A" not in page.text
    # Tag-limited editor cannot trigger company-wide refresh
    assert "/suggestions/refresh" not in page.text
    assert limited.post("/suggestions/refresh", data=_f(limited)).status_code == 403
    outside_id = _row_id(db, "warranty", world["assets"]["untagged"].id)
    assert limited.post(f"/suggestions/inbox/{outside_id}/dismiss", data=_f(limited, reason="No")).status_code == 404
    assert limited.post(f"/suggestions/inbox/{outside_id}/recheck", data=_f(limited)).status_code == 404
    db.expire_all()
    assert db.get(Suggestion, outside_id).status == "pending"


# ----------------------------------------------------------------------------- filters

def test_the_counts_by_check_are_links_and_the_filters_narrow_the_list(world, clients):
    admin = clients["admin"]
    page = admin.get("/suggestions")
    strip = [node_text(a) for a in document_fromstring(page.text).xpath("//nav[@aria-label='Checks']//a")]
    assert "Warranty ending 4" in strip and "Not seen by any tool 1" in strip and "Held by a leaver 1" in strip
    warranty = admin.get("/suggestions?check=warranty")
    assert "Laptop A" in warranty.text and "Old E" not in warranty.text and "Leaver laptop" not in warranty.text
    doc = document_fromstring(warranty.text)
    current = one(doc.xpath("//nav[@aria-label='Checks']//a[@aria-current='true']"), "current check")
    assert current.get("href") == "/suggestions?check=warranty" and node_text(current) == "Warranty ending 4"
    pill = one(doc.xpath("//*[contains(@class, 'qry-pill')][.//a[@href='/suggestions']]"), "check pill")
    assert node_text(pill).startswith("Check is Warranty ending")
    unseen = admin.get("/suggestions?check=unseen")
    assert "Old E" in unseen.text and "Laptop A" not in unseen.text


def test_unknown_filter_values_are_ignored_and_never_an_error(world, clients):
    admin = clients["admin"]
    for query in ("check=nonsense", "owner=abc", "owner=999999999", "team=Nowhere", "dismissed=yes",
                  "feed=bogus", "layout=bogus", "check=%00", "owner=" + "9" * 40):
        page = admin.get("/suggestions?" + query)
        assert page.status_code == 200, query
        assert "Old E" in page.text and "Laptop A" in page.text, query


def test_owner_and_team_filters_use_only_values_present(world, clients):
    admin = clients["admin"]
    owner = world["people"]["owner"]
    page = admin.get("/suggestions")
    doc = document_fromstring(page.text)
    person = one(doc.xpath("//*[@id='pick-owner']//a[@href=$href]", href=f"/suggestions?owner={owner.id}"), "owner")
    assert node_text(person) == (owner.display_name or owner.email)
    team = one(doc.xpath("//*[@id='pick-team']//a[@href='/suggestions?team=Field']"), "team")
    assert node_text(team) == "Field"
    assert "Other company device" not in page.text
    assert not doc.xpath("//*[@id='pick-company']")  # Wave 11/17: no multi-company picker
    by_owner = admin.get(f"/suggestions?owner={owner.id}")
    assert "Laptop A" in by_owner.text and "Server B" not in by_owner.text and "Old E" not in by_owner.text
    by_team = admin.get("/suggestions?team=Office")
    assert "Server B" in by_team.text and "Laptop A" not in by_team.text


@pytest.mark.parametrize("path", ["/", "/suggestions", "/suggestions/inbox"])
def test_invalid_asset_expression_pauses_the_view(world, clients, path):
    body = clients["admin"].get(path, params={"expr": "broken"}).text
    assert "Filters paused" in body and "Laptop A" not in body and "Other company device" not in body


# ----------------------------------------------------------------------------- dismissing, snoozing, reopening

def test_snooze_and_dismiss_and_reopen_through_unified_inbox(world, clients, db):
    admin = clients["admin"]
    cid = world["laptop_case"].id
    rev = str(db.get(Suggestion, cid).case_revision)

    # Snooze 30 days
    resp = admin.post(f"/suggestions/inbox/{cid}/snooze", data=_f(admin, days="30", case_revision=rev, view="open"))
    assert resp.status_code == 303
    assert "Laptop A" not in admin.get("/suggestions").text
    assert "Laptop A" in admin.get("/suggestions?view=snoozed").text

    # Dismiss with XSS payload -> rendered escaped
    db.expire_all()
    payload = "<script>alert(1)</script>"
    rev2 = str(db.get(Suggestion, cid).case_revision)
    resp2 = admin.post(f"/suggestions/inbox/{cid}/dismiss", data=_f(admin, reason=payload, case_revision=rev2))
    assert resp2.status_code == 303
    dismissed = admin.get("/suggestions?view=dismissed").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in dismissed
    assert payload not in dismissed

    # Reopen via case action brings it back to open
    db.expire_all()
    rev3 = str(db.get(Suggestion, cid).case_revision)
    resp3 = admin.post(f"/suggestions/inbox/{cid}/case", data=_f(admin, action="reopen", revision=rev3, reason="Still active"))
    assert resp3.status_code == 303
    assert "Laptop A" in admin.get("/suggestions").text


# ----------------------------------------------------------------------------- send to the service desk

def test_the_compose_page_reads_the_template_the_form_posts(world, clients):
    admin = clients["admin"]
    laptop = world["assets"]["laptop"]
    page = admin.post("/send", data=_f(admin, kind="asset", ids=str(laptop.id), template="review"))
    assert page.status_code == 200
    selected = one(document_fromstring(page.text).xpath(
        "//form[@method='post' and @action='/send/preview']//select[@name='template']//option[@selected]"
    ), "selected message template")
    assert selected.get("value") == "review" and "Laptop A" in page.text


def test_viewers_and_plain_custom_roles_get_no_send_form(world, clients):
    for role in ("viewer", "custom_view", "staff"):
        _assert_no_actions(clients[role].get("/suggestions").text, "/send")


# ----------------------------------------------------------------------------- the Admins' thresholds

def test_the_thresholds_save_and_refuse_bad_numbers_without_saving(world, clients, db):
    from app.collaboration.services import suggestions as svc

    admin = clients["admin"]
    summary = admin.get("/admin/suggestions")
    assert summary.status_code == 200
    sdoc = document_fromstring(summary.text)
    assert not sdoc.xpath("//form[@method='post' and not(ancestor::header) and contains(@action, 'suggestions')]")
    assert "Warranty ends within (days)" in summary.text and "days" in summary.text
    assert any(a.get("href") == "/admin/suggestions/thresholds" for a in sdoc.xpath("//a"))
    page = admin.get("/admin/suggestions/thresholds")
    assert page.status_code == 200
    doc = document_fromstring(page.text)
    edit_forms = doc.xpath("//main//form[@method='post' and @action='/admin/suggestions']")
    assert len(edit_forms) == 1 and "Save changes" in node_text(edit_forms[0])
    warranty = one(doc.xpath("//form[@method='post' and @action='/admin/suggestions']"
                             "//input[@type='number' and @name='warranty']"), "warranty threshold")
    assert warranty.get("min") == "7" and warranty.get("max") == "730"
    current = {k: str(v) for k, v in svc.thresholds(db).items()}
    saved = admin.post("/admin/suggestions", data=_f(admin, **(current | {"warranty": "120"})))
    assert saved.status_code == 303 and saved.headers["location"] == "/admin/suggestions"
    db.expire_all()
    assert svc.thresholds(db)["warranty"] == 120
    refused = admin.post("/admin/suggestions", data=_f(admin, **(current | {"warranty": "2", "unseen": "x"})))
    assert refused.status_code == 200
    assert "Warranty ends within (days): enter a whole number from 7 to 730." in refused.text
    db.expire_all()
    assert svc.thresholds(db)["warranty"] == 120 and svc.thresholds(db)["unseen"] == 30


def test_a_threshold_change_and_refresh_updates_stored_warranty_findings(world, clients, db):
    from app.collaboration.services import suggestions as svc

    admin = clients["admin"]
    assert "Laptop A" in admin.get("/suggestions?check=warranty").text
    current = {k: str(v) for k, v in svc.thresholds(db).items()}
    admin.post("/admin/suggestions", data=_f(admin, **(current | {"warranty": "7"})))
    resp = admin.post("/suggestions/refresh", data=_f(admin))
    assert resp.status_code == 303
    assert "Laptop A" not in admin.get("/suggestions?check=warranty").text


# ----------------------------------------------------------------------------- script off & unicode safety

def test_the_pages_work_with_javascript_off(world, clients):
    admin = clients["admin"]
    cid = world["laptop_case"].id
    for url in ("/suggestions", "/suggestions?layout=split", f"/suggestions/inbox/{cid}/update",
                f"/suggestions/inbox/{cid}/dismiss", "/admin/suggestions",
                "/admin/suggestions/thresholds", "/admin/suggestions/lifecycle"):
        html = admin.get(url).text
        assert ' style="' not in html and not re.search(r' on[a-z]+="', html), url


def test_unicode_digits_never_crash_suggestions_routes_or_service(world, clients, db):
    from app.collaboration.services import suggestions as svc

    admin = clients["admin"]
    assert admin.get("/suggestions?owner=%C2%B2&selected=%C2%B2").status_code == 200
    current = {k: str(v) for k, v in svc.thresholds(db).items()}
    bad_thresh = admin.post("/admin/suggestions", data=_f(admin, **(current | {"warranty": "²"})))
    assert bad_thresh.status_code == 200
    assert "Warranty ends within (days): enter a whole number from 7 to 730." in bad_thresh.text
