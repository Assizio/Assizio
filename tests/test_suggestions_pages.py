"""The Suggestions page, its dismiss, restore and send forms, and the Admins' thresholds (#97, docs/RECS-LABELS-SPEC.md
Task X1). The router is app/collaboration/routes/suggestions.py. Until the release owner adds ``suggestions`` to ROUTER_MODULES, the app
fixture here includes it, and the whole-app route rules from tests/test_route_security.py run over it too.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import AuditEvent, Company, CustomRole, SuggestionDismissal, User, today_utc, utcnow
from app.collaboration.routes import suggestions as suggestion_routes
from app.platform.services import permissions
from app.collaboration.services import service_desk
from app.register.services import tags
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
from tests import paid_rows

LICENCE_LABEL = "Unused licences before renewal"  # the licence check went in 3.6.0 (#418)


@pytest.fixture()
def app(settings):
    """The register app with this router included (until ROUTER_MODULES names it)."""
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
    """Records for every check, a tag-limited Editor and custom roles. Dates are relative to the real clock, because
    the page reads today_utc() and utcnow() itself."""
    today, now = today_utc(), utcnow()
    people = {"admin": db.query(User).filter_by(email="admin@example.test").one(),
              "editor": _user(db, "ed@example.test", "editor"), "viewer": _user(db, "vi@example.test", "viewer"),
              "staff": _user(db, "st@example.test", "staff"), "owner": _user(db, "owner@example.test", "viewer")}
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
    service_desk.add_address(db, "desk@example.org", "Service desk", ACTOR)  # the compose page needs one
    db.commit()
    return {"people": people, "assets": assets, "north": north, "acme": acme, "today": today, "now": now}


@pytest.fixture()
def clients(app, world):
    return {role: _client(app, person) for role, person in world["people"].items()}


def _ids(world, *names):
    return [str(world["assets"][n].id) for n in names]


def _assert_no_actions(html, *urls):
    targets = document_fromstring(html).xpath("//@action | //@formaction")
    links = document_fromstring(html).xpath("//a/@href")
    for url in urls:
        assert f'action="{url}"' not in html  # Keep the raw exclusion as well.
        assert url not in targets
        assert not [href for href in links if href.startswith(url + "?")]  # DDR-015: Dismiss is a link to a form page


def _asset_post(html, record_id, action, field):
    section = one(document_fromstring(html).xpath("//section[@aria-labelledby='sugg-list-title']"), "live checks")
    row = one(section.xpath(".//li[.//a[@href=$link]]", link=f"/assets/{record_id}"), "asset suggestion")
    if action == "/suggestions/dismiss":
        # DDR-015: Dismiss is a link to the form's own short page (the side sheet with script).
        link = one(row.xpath(".//a[@data-case-sheet and starts-with(@href, '/suggestions/dismiss?')]"), "dismiss link")
        assert f"{field}={record_id}&" in link.get("href") + "&"
        return link
    form = one(row.xpath(".//form[@method='post' and @action=$url]", url=action), action)
    control = one(form.xpath(".//*[@name=$name]", name=field), field)
    assert control.tag == "input" and control.get("value") == str(record_id)
    assert "disabled" not in control.attrib and "form" not in control.attrib
    return form


# ----------------------------------------------------------------------------- who sees the page

def test_the_page_lists_what_each_reader_may_see(world, clients):
    admin = clients["admin"]
    page = admin.get("/suggestions")
    assert page.status_code == 200
    for name in ("Laptop A", "Server B", "Tagged C", "Untagged D", "Old E", "Leaver laptop"):
        assert name in page.text
    assert LICENCE_LABEL not in page.text and "Microsoft 365 E3" not in page.text  # #418: no licence check
    viewer = clients["viewer"].get("/suggestions")
    assert viewer.status_code == 200 and "Laptop A" in viewer.text
    assert LICENCE_LABEL not in viewer.text
    _assert_no_actions(viewer.text, "/suggestions/dismiss", "/send", "/suggestions/restore")


def test_staff_see_no_page_and_cannot_post(world, clients):
    staff = clients["staff"]
    assert staff.get("/suggestions").status_code == 403
    assert staff.post("/suggestions/dismiss", data=_f(staff, check="warranty", kind="asset", record_id="1",
                                                       reason="No", mode="change", back="/suggestions")).status_code == 403


def test_a_viewer_cannot_post_a_dismissal_restore_or_threshold(world, clients):
    viewer = clients["viewer"]
    laptop = world["assets"]["laptop"]
    assert viewer.post("/suggestions/dismiss", data=_f(viewer, check="warranty", kind="asset",
                                                       record_id=str(laptop.id), reason="No", mode="change",
                                                       back="/suggestions")).status_code == 403
    assert viewer.post("/suggestions/restore", data=_f(viewer, dismissal_id="1", back="/suggestions")).status_code == 403
    assert viewer.get("/admin/suggestions").status_code == 403
    assert viewer.post("/admin/suggestions", data=_f(viewer, warranty="120")).status_code == 403


def test_an_editor_sees_the_dismiss_and_send_forms_but_not_the_thresholds(world, clients):
    editor = clients["editor"]
    page = editor.get("/suggestions")
    laptop_id = world["assets"]["laptop"].id
    _asset_post(page.text, laptop_id, "/suggestions/dismiss", "record_id")
    _asset_post(page.text, laptop_id, "/send", "ids")
    assert editor.get("/admin/suggestions").status_code == 403
    assert editor.post("/admin/suggestions", data=_f(editor, warranty="120")).status_code == 403


def test_the_admin_thresholds_page_is_admins_only_and_custom_roles_are_refused(world, clients):
    assert clients["custom_edit"].get("/admin/suggestions").status_code == 403
    assert clients["custom_send"].post("/admin/suggestions", data=_f(clients["custom_send"], warranty="120")).status_code == 403


def test_a_custom_role_with_assets_view_reads_but_cannot_dismiss(world, clients, db):
    view = clients["custom_view"]
    page = view.get("/suggestions")
    assert page.status_code == 200 and "Laptop A" in page.text
    assert LICENCE_LABEL not in page.text
    _assert_no_actions(page.text, "/suggestions/dismiss")
    laptop = world["assets"]["laptop"]
    refused = view.post("/suggestions/dismiss", data=_f(view, check="warranty", kind="asset", record_id=str(laptop.id),
                                                         reason="Nope", mode="change", back="/suggestions"))
    assert refused.status_code == 303
    assert "You cannot dismiss suggestions." in view.get("/suggestions").text
    db.expire_all()
    assert db.query(SuggestionDismissal).count() == 0


def test_a_custom_role_with_assets_edit_dismisses_and_sees_no_licence(world, clients, db):
    edit = clients["custom_edit"]
    page = edit.get("/suggestions")
    _asset_post(page.text, world["assets"]["laptop"].id, "/suggestions/dismiss", "record_id")
    assert LICENCE_LABEL not in page.text
    laptop = world["assets"]["laptop"]
    edit.post("/suggestions/dismiss", data=_f(edit, check="warranty", kind="asset", record_id=str(laptop.id),
                                               reason="Replacement ordered", mode="change", back="/suggestions"))
    db.expire_all()
    assert db.query(SuggestionDismissal).count() == 1


def test_a_custom_role_sees_the_send_form_only_with_send_records(world, clients):
    _asset_post(clients["custom_send"].get("/suggestions").text, world["assets"]["laptop"].id, "/send", "ids")
    _assert_no_actions(clients["custom_view"].get("/suggestions").text, "/send")


def test_a_tag_limited_editor_never_sees_or_dismisses_an_asset_outside_the_tag(world, clients, db):
    limited = clients["limited"]
    page = limited.get("/suggestions")
    assert "Tagged C" in page.text and "Untagged D" not in page.text and "Laptop A" not in page.text
    outside = world["assets"]["untagged"]
    refused = limited.post("/suggestions/dismiss", data=_f(limited, check="warranty", kind="asset",
                                                            record_id=str(outside.id), reason="No", mode="change",
                                                            back="/suggestions"))
    assert refused.status_code == 303
    assert "no longer current" in limited.get("/suggestions").text
    db.expire_all()
    assert db.query(SuggestionDismissal).count() == 0


# ----------------------------------------------------------------------------- filters

def test_the_counts_by_check_are_links_and_the_filters_narrow_the_list(world, clients):
    admin = clients["admin"]
    page = admin.get("/suggestions")
    strip = [node_text(a) for a in document_fromstring(page.text).xpath("//nav[@aria-label='Checks']//a")]
    assert "Warranty ending 4" in strip and "Not seen by any tool 1" in strip and "Held by a leaver 1" in strip
    assert "Microsoft 365 E3" not in page.text  # #418: licences are no longer suggested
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
    for query in ("check=nonsense", "owner=abc", "owner=999999999", "company=x", "team=Nowhere", "dismissed=yes",
                  "check=%00", "owner=" + "9" * 40):
        page = admin.get("/suggestions?" + query)
        assert page.status_code == 200, query
        assert "Old E" in page.text and "Laptop A" in page.text, query


def test_owner_team_and_company_filters_use_only_values_present(world, clients):
    admin = clients["admin"]
    owner = world["people"]["owner"]
    page = admin.get("/suggestions")
    doc = document_fromstring(page.text)
    # DDR-015: each filter is a menu of links that adds a Query ribbon pill.
    person = one(doc.xpath("//*[@id='pick-owner']//a[@href=$href]", href=f"/suggestions?owner={owner.id}"), "owner")
    assert node_text(person) == (owner.display_name or owner.email)
    team = one(doc.xpath("//*[@id='pick-team']//a[@href='/suggestions?team=Field']"), "team")
    assert node_text(team) == "Field"
    assert "Other company device" not in page.text
    assert all(node_text(a) != "Acme" for a in doc.xpath("//*[@id='pick-company']//a"))
    by_owner = admin.get(f"/suggestions?owner={owner.id}")
    assert "Laptop A" in by_owner.text and "Server B" not in by_owner.text and "Old E" not in by_owner.text
    by_team = admin.get("/suggestions?team=Office")
    assert "Server B" in by_team.text and "Laptop A" not in by_team.text
    by_company = admin.get(f"/suggestions?company={owner.company_id}")
    assert "Laptop A" in by_company.text and "Server B" in by_company.text
    assert "Other company device" not in by_company.text


@pytest.mark.parametrize("path", ["/", "/suggestions", "/suggestions/inbox"])
def test_invalid_asset_expression_pauses_the_view(world, clients, path):
    body = clients["admin"].get(path, params={"expr": "broken"}).text
    assert "Filters paused" in body and "Laptop A" not in body and "Other company device" not in body


# ----------------------------------------------------------------------------- dismissing, the list and bring back

def test_a_dismissal_moves_to_the_dismissed_list_with_who_when_why_and_until(world, clients, db):
    admin = clients["admin"]
    laptop = world["assets"]["laptop"]
    back = "/suggestions?check=warranty"
    response = admin.post("/suggestions/dismiss", data=_f(admin, check="warranty", kind="asset",
                                                           record_id=str(laptop.id), reason="Replacement ordered",
                                                           mode="30", back=back))
    assert response.status_code == 303 and response.headers["location"] == back
    assert "Snoozed until" in admin.get(back).text  # the flash
    current = admin.get("/suggestions").text
    assert "Laptop A" not in current
    dismissed = admin.get("/suggestions?dismissed=1").text
    assert "Laptop A" in dismissed and "Replacement ordered" in dismissed
    assert "admin@example.test" in dismissed and "Snoozed until" in dismissed
    db.expire_all()
    audit = db.query(AuditEvent).filter(AuditEvent.entity_id == laptop.id,
                                        AuditEvent.summary.like("Dismissed the suggestion%")).count()
    assert audit == 1


def test_bring_back_restores_the_suggestion_to_the_list(world, clients, db):
    admin = clients["admin"]
    laptop = world["assets"]["laptop"]
    admin.post("/suggestions/dismiss", data=_f(admin, check="warranty", kind="asset", record_id=str(laptop.id),
                                                reason="Away", mode="change", back="/suggestions"))
    db.expire_all()
    dismissal = db.query(SuggestionDismissal).one()
    assert "Bring back" in admin.get("/suggestions?dismissed=1").text
    back = "/suggestions?dismissed=1"
    response = admin.post("/suggestions/restore", data=_f(admin, dismissal_id=str(dismissal.id), back=back))
    assert response.status_code == 303 and response.headers["location"] == back
    assert "The suggestion is back on the list." in admin.get(back).text
    assert "Laptop A" in admin.get("/suggestions").text
    db.expire_all()
    assert db.query(SuggestionDismissal).count() == 0


def test_a_reason_with_script_shows_as_text(world, clients):
    admin = clients["admin"]
    laptop = world["assets"]["laptop"]
    payload = "<script>alert(1)</script>"
    admin.post("/suggestions/dismiss", data=_f(admin, check="warranty", kind="asset", record_id=str(laptop.id),
                                                reason=payload, mode="change", back="/suggestions"))
    dismissed = admin.get("/suggestions?dismissed=1").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in dismissed
    assert payload not in dismissed


def test_a_refused_dismissal_changes_nothing_and_says_why(world, clients, db):
    admin = clients["admin"]
    laptop = world["assets"]["laptop"]
    for reason, mode, words in (("", "change", "Say why you are dismissing it."),
                                ("Fine", "7", "Choose until something changes, or snooze for 30 or 90 days.")):
        response = admin.post("/suggestions/dismiss", data=_f(admin, check="warranty", kind="asset",
                                                               record_id=str(laptop.id), reason=reason, mode=mode,
                                                               back="/suggestions"))
        assert response.status_code == 303
        assert words in admin.get("/suggestions").text
    db.expire_all()
    assert db.query(SuggestionDismissal).count() == 0


def test_a_bad_back_goes_to_the_suggestions_page(world, clients):
    admin = clients["admin"]
    laptop = world["assets"]["laptop"]
    for back, expected in (("https://evil.example/", "/suggestions"), ("//evil.example", "/suggestions"),
                           ("/admin/suggestions", "/suggestions"), ("/suggestions/../admin", "/suggestions"),
                           ("\\\\evil", "/suggestions"), ("/assets/%d" % laptop.id, "/assets/%d" % laptop.id)):
        response = admin.post("/suggestions/dismiss", data=_f(admin, check="warranty", kind="asset",
                                                               record_id=str(laptop.id), reason="", mode="change",
                                                               back=back))
        assert response.status_code == 303 and response.headers["location"] == expected, back
    response = admin.post("/suggestions/restore", data=_f(admin, dismissal_id="999999", back="https://evil.example"))
    assert response.headers["location"] == "/suggestions"


def test_a_restore_of_an_unknown_dismissal_says_so(world, clients):
    admin = clients["admin"]
    admin.post("/suggestions/restore", data=_f(admin, dismissal_id="424242", back="/suggestions"))
    assert "That dismissal does not exist." in admin.get("/suggestions").text


# ----------------------------------------------------------------------------- send to the service desk

def _assert_send_form(html, record_id, template):
    form = _asset_post(html, record_id, "/send", "ids")
    for name, value in (("kind", "asset"), ("template", template)):
        control = one(form.xpath(".//input[@name=$name]", name=name), name)
        assert control.get("value") == value and "disabled" not in control.attrib
    assert one(form.xpath(".//input[@name='csrf_token']"), "send token").get("value")


def test_the_send_form_posts_kind_ids_template_and_the_csrf_token(world, clients):
    admin = clients["admin"]
    laptop = world["assets"]["laptop"]
    _assert_send_form(admin.get("/suggestions").text, laptop.id, "review")
    _assert_send_form(admin.get("/suggestions").text, world["assets"]["leaver"].id, "leaver")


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
    assert doc.xpath("//a[@href='/admin/suggestions' and normalize-space()='Cancel']")
    warranty = one(doc.xpath("//form[@method='post' and @action='/admin/suggestions']"
                             "//input[@type='number' and @name='warranty']"), "warranty threshold")
    assert warranty.get("min") == "7" and warranty.get("max") == "730"
    assert 'name="licence_unused"' not in page.text and 'name="licence"' not in page.text  # #418
    assert not doc.xpath("//*[@name='licence_unused' or @name='licence']")
    current = {k: str(v) for k, v in svc.thresholds(db).items()}
    saved = admin.post("/admin/suggestions", data=_f(admin, **(current | {"warranty": "120"})))
    assert saved.status_code == 303 and saved.headers["location"] == "/admin/suggestions"
    db.expire_all()
    assert svc.thresholds(db)["warranty"] == 120
    refused = admin.post("/admin/suggestions", data=_f(admin, **(current | {"warranty": "2", "unseen": "x"})))
    assert refused.status_code == 200
    assert "Warranty ends within (days): enter a whole number from 7 to 730." in refused.text
    doc = document_fromstring(refused.text)
    assert "Save changes" in refused.text and doc.xpath("//a[@href='/admin/suggestions' and normalize-space()='Cancel']")
    error = one(doc.xpath("//*[@role='alert']//a[@href='#unseen']"), "unseen threshold error")
    assert "Not seen for (days): enter a whole number" in node_text(error)
    target = one(doc.xpath("//*[@id='unseen']"), "unseen threshold")
    assert target.tag == "input" and target.get("name") == "unseen"
    db.expire_all()
    assert svc.thresholds(db)["warranty"] == 120 and svc.thresholds(db)["unseen"] == 30


def test_a_threshold_change_moves_the_warranty_line(world, clients, db):
    admin = clients["admin"]
    assert "Server B" in admin.get("/suggestions?check=warranty").text
    from app.collaboration.services import suggestions as svc

    current = {k: str(v) for k, v in svc.thresholds(db).items()}
    admin.post("/admin/suggestions", data=_f(admin, **(current | {"warranty": "7"})))
    assert "Laptop A" not in admin.get("/suggestions?check=warranty").text  # 30 days away is outside 7


# ----------------------------------------------------------------------------- script off

def test_the_pages_work_with_javascript_off(world, clients):
    admin = clients["admin"]
    page = admin.get("/suggestions").text
    assert ' style="' not in page and not re.search(r' on[a-z]+="', page)
    doc = document_fromstring(page)
    assert doc.xpath("//*[@id='pick-owner']//a[starts-with(@href, '/suggestions?owner=')]")
    link = one(doc.xpath("(//a[@data-case-sheet and starts-with(@href, '/suggestions/dismiss?')])[1]"), "first dismiss")
    form_page = admin.get(link.get("href")).text
    assert ' style="' not in form_page and not re.search(r' on[a-z]+="', form_page)
    reason = one(document_fromstring(form_page).xpath("//*[@id='reason']"), "reason")
    assert reason.tag == "input" and reason.get("type") == "text" and reason.get("name") == "reason"
    assert reason.get("maxlength") == "300" and "required" in reason.attrib
    form = one(reason.xpath("ancestor::form[@method='post' and @action='/suggestions/dismiss']"), "dismissal")
    label = one(form.xpath(".//label[@for='reason']"), "reason label")
    assert node_text(label) == "Why are you dismissing it?"
    for url in ("/admin/suggestions", "/admin/suggestions/thresholds", "/admin/suggestions/lifecycle"):
        settings_page = admin.get(url).text
        assert ' style="' not in settings_page and not re.search(r' on[a-z]+="', settings_page)


def test_unicode_digits_never_crash_suggestions_routes_or_service(world, clients, db):
    from app.collaboration.services import suggestions as svc

    admin = clients["admin"]
    assert admin.get("/suggestions?owner=%C2%B2&company=%C2%B2").status_code == 200
    for kind in ("asset", "identity"):
        resp = admin.post("/suggestions/dismiss",
                          data=_f(admin, check="warranty", kind=kind, record_id="²",
                                  reason="Test", mode="change", back="/suggestions"))
        assert resp.status_code == 303 and resp.headers["location"] == "/suggestions"
        assert "That suggestion does not exist." in admin.get("/suggestions").text
    restore_resp = admin.post("/suggestions/restore",
                              data=_f(admin, dismissal_id="²", back="/suggestions"))
    assert restore_resp.status_code == 303 and restore_resp.headers["location"] == "/suggestions"
    assert "That dismissal does not exist." in admin.get("/suggestions").text

    current = {k: str(v) for k, v in svc.thresholds(db).items()}
    bad_thresh = admin.post("/admin/suggestions", data=_f(admin, **(current | {"warranty": "²"})))
    assert bad_thresh.status_code == 200
    assert "Warranty ends within (days): enter a whole number from 7 to 730." in bad_thresh.text

    assert svc._audit_target("person:²") == ("directory", None)
    assert svc._audit_target("app:²") == ("directory", None)


def test_live_checks_are_paged_and_every_count_still_covers_the_whole_list(world, clients, monkeypatch):
    from app.collaboration.services import inbox_view

    monkeypatch.setattr(inbox_view, "PAGE_CAP", 2)
    admin = clients["admin"]

    def read(url):
        doc = document_fromstring(admin.get(url).text)
        rows = doc.xpath("//li[contains(@class, 'sugg-row')]")
        pager = doc.xpath("//div[@class='pager']")
        strip = [node_text(a) for a in doc.xpath("//nav[@aria-label='Checks']//a")]
        return doc, [row.get("id") for row in rows], pager, strip

    _, ids, pager, strip = read("/suggestions?check=warranty")
    assert ids == ["suggestion-1", "suggestion-2"] and "Warranty ending 4" in strip
    assert node_text(pager[0]) == "Page 1 of 2 Next"
    following = one(pager[0].xpath(".//a"), "next page").get("href")
    assert "check=warranty" in following and "page=2" in following
    doc, more, pager, strip_two = read(following)
    assert more == ["suggestion-3", "suggestion-4"] and strip_two == strip
    assert "page=1" in one(pager[0].xpath(".//a"), "previous page").get("href")
    # Dismissing or bringing back returns to this page, and a page past the end shows the last one.
    dismiss = doc.xpath("//a[starts-with(@href, '/suggestions/dismiss?')]")[0].get("href")
    assert "page%3D2" in dismiss
    assert read("/suggestions?check=warranty&page=99")[1] == more
    first = read("/suggestions?check=warranty")[0].xpath("//li[contains(@class, 'sugg-row')]//p/a/@href")
    second = doc.xpath("//li[contains(@class, 'sugg-row')]//p/a/@href")
    assert len(set(first + second)) == 4
