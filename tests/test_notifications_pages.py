"""The notification centre pages (#268, Task X2; docs/NOTES-NOTIFY-SPEC.md calls 11 to 15): who sees what, hidden
records, mark read, channels, the organisation's defaults, the count and panel, the record drawn from its current
name and escaped, and the pages with script off.

The routes are registered by the release owner. Until then the ``app`` fixture here includes the router itself.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest
from lxml.html import document_fromstring, tostring
from fastapi.testclient import TestClient

from tests.html_query import one, text
from app.models import CustomRole, Notification, User
from app.collaboration.routes import notifications as notif_routes
from app.collaboration.services import notifications
from app.platform.services import entitlements, permissions
from app.register.services import tags
from tests.test_confirmation_foundation import ACTOR, _user
from tests.test_route_security import _app_routes, _dependency_calls
from app import security
from tests import paid_rows

NOW = datetime(2026, 12, 5, 12, 0)
PAGES = ("/notifications", "/notifications/count", "/notifications/panel", "/notifications/read",
         "/account/notifications", "/admin/notifications")


@pytest.fixture()
def app(app):
    """Include the notification router on the app, unless the release owner has registered it already."""
    if not any(route.path == "/notifications" for _m, route in _app_routes(app)):
        app.include_router(notif_routes.router)
    return app


def _signed_in(app, person: User) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{person.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _custom(db, name, grants):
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
    people = {
        "viewer": _user(db, "viewer@example.test", "viewer"),
        "editor": _user(db, "editor@example.test", "editor"),
        "admin": _user(db, "boss@example.test", "admin"),
        "staff": _user(db, "staff@example.test", "staff"),
        "other": _user(db, "other@example.test", "editor"),
        "custom": _custom(db, "Asset viewer", {"areas": {"assets": "view"}}),
    }
    asset = make_asset(name="Laptop <b>one</b>")
    other = make_asset(name="Desk two")
    db.commit()
    return {"people": people, "asset": asset, "other": other}


def _emit(db, users, kind, event, record=None, actor=None, now=NOW):
    made = notifications.emit(db, [u.id for u in users], kind, event, record, actor=actor, now=now)
    db.commit()
    return made


def _ids_on_page(html: str) -> set[int]:
    doc = document_fromstring(html)
    rows = doc.find_class("notif-row")
    assert rows == doc.xpath("//*[starts-with(@id, 'notification-')]")
    ids = []
    for row in rows:
        match = re.fullmatch(r"notification-(\d+)", row.get("id", ""))
        assert match, row.get("id")
        ids.append(int(match[1]))
    assert len(ids) == len(set(ids))
    # Keep the original raw disclosure check, including IDs hidden in comments.
    assert {int(i) for i in re.findall(r'id="notification-(\d+)"', html)} <= set(ids)
    return set(ids)


def _filters(html):
    return one(document_fromstring(html).xpath("//nav[@aria-label='Filter notifications']"), "notification filters")


def _assert_filter(nav, kind, label):
    # The kind links keep Unread only when it is on (?kind=x&unread=1).
    link = one(nav.xpath(".//a[@href=$url or starts-with(@href, $url2)]", url=f"/notifications?kind={kind}",
                         url2=f"/notifications?kind={kind}&"), kind)
    assert text(link) == label


def _assert_no_filter(html, kind, label):
    doc = document_fromstring(html)
    assert f">{label}</a>" not in html
    assert not any(text(a) == label for a in doc.iter("a"))
    assert not doc.xpath("//a[@href=$url or starts-with(@href, $url2)]", url=f"/notifications?kind={kind}",
                         url2=f"/notifications?kind={kind}&")


def _read_form(region):
    return one(region.xpath(".//form[@method='post' and @action='/notifications/read']"), "mark read form")


def _clear_button(form):
    button = one(form.xpath(".//button[@type='submit']"), "clear button")
    assert text(button) == "Clear"
    return button


def _row_link(html, url):
    links = [link for row in document_fromstring(html).find_class("notif-row")
             for link in row.xpath(".//a[@href=$url]", url=url)]
    return one(links, f"notification link to {url}")


def _channel(html, name, label, action="/account/notifications"):
    doc = document_fromstring(html)
    form = one(doc.xpath("//form[@method='post' and @action=$url]", url=action), action)
    field = one(form.xpath(".//select[@name=$name]", name=name), name)
    assert field.get("id") == name
    assert text(one(form.xpath(".//label[@for=$name]", name=name), f"{name} label")) == label
    return field


def _mine(db, person) -> set[int]:
    return {n.id for n in db.query(Notification).filter_by(user_id=person.id)}


def _hide_asset_from(db, person):
    """Limit the person to a tag the asset does not carry, so the asset is no longer visible to them."""
    tag = tags.create_tag(db, "Elsewhere", ACTOR)
    db.commit()
    paid_rows.set_limits(db, [tag.id], ACTOR, user=person)
    db.commit()


# --------------------------------------------------------------------------- who sees what (calls 11 to 15)

def test_each_reader_sees_only_their_own_notifications(app, db, world):
    p, asset, other = world["people"], world["asset"], world["other"]
    _emit(db, [p["viewer"], p["editor"], p["admin"], p["custom"]], "mention", "mentioned", ("asset", asset.id),
          actor=p["other"])
    _emit(db, [p["editor"]], "mention", "mentioned", ("asset", other.id), actor=p["other"])
    asset.assigned_user_id = p["staff"].id
    db.commit()
    _emit(db, [p["staff"]], "owner_confirmation", "due", ("asset", asset.id))
    _emit(db, [p["staff"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])  # not for Staff

    for role in ("viewer", "editor", "admin", "custom"):
        client = _signed_in(app, p[role])
        response = client.get("/notifications")
        assert response.status_code == 200, role
        assert _ids_on_page(response.text) == _mine(db, p[role]), role
    staff_html = _signed_in(app, p["staff"]).get("/notifications").text
    assert _ids_on_page(staff_html) == _mine(db, p["staff"]) and len(_mine(db, p["staff"])) == 1
    filters = _filters(staff_html)
    assert "Mentions" not in text(filters)
    assert "Mentions" not in tostring(filters, encoding="unicode", with_tail=False)


def test_a_notification_whose_record_the_reader_cannot_see_is_neither_listed_nor_counted(app, db, world):
    p, asset = world["people"], world["asset"]
    _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    client = _signed_in(app, p["viewer"])
    assert len(_ids_on_page(client.get("/notifications").text)) == 1
    assert client.get("/notifications/count").json() == {"unread": 1}
    _hide_asset_from(db, p["viewer"])
    listed = client.get("/notifications").text
    assert _ids_on_page(listed) == set() and "No notifications yet" in listed
    assert client.get("/notifications/count").json() == {"unread": 0}
    panel = client.get("/notifications/panel").text
    assert _ids_on_page(panel) == set()
    assert not document_fromstring(panel).find_class("notif-panel__item")
    assert "You have no notifications." in panel


# --------------------------------------------------------------------------- mark read

def test_mark_read_touches_only_the_readers_own(app, db, world):
    p, asset = world["people"], world["asset"]
    _emit(db, [p["viewer"], p["admin"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    mine, theirs = _mine(db, p["viewer"]), _mine(db, p["admin"])
    viewer = _signed_in(app, p["viewer"])
    response = viewer.post("/notifications/read", data={"csrf_token": viewer.csrf_token, "ids": str(next(iter(theirs))),
                                                        "back": "/notifications"})
    assert response.status_code == 303 and response.headers["location"] == "/notifications"
    assert db.query(Notification).filter(Notification.id.in_(theirs), Notification.read_at.is_(None)).count() == 1
    assert _signed_in(app, p["viewer"]).get("/notifications/count").json() == {"unread": 1}

    response = viewer.post("/notifications/read", data={"csrf_token": viewer.csrf_token, "all": "1",
                                                        "back": "/notifications?kind=mention&unread=1"})
    assert response.status_code == 303 and response.headers["location"] == "/notifications?kind=mention&unread=1"
    db.expire_all()
    assert db.query(Notification).filter(Notification.id.in_(mine), Notification.read_at.is_(None)).count() == 0
    assert db.query(Notification).filter(Notification.id.in_(theirs), Notification.read_at.is_(None)).count() == 1


def test_mark_read_refuses_other_forms_without_a_500_and_a_bad_back_goes_home(app, db, world):
    p, asset = world["people"], world["asset"]
    _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    viewer = _signed_in(app, p["viewer"])
    bare = viewer.post("/notifications/read", data={"csrf_token": viewer.csrf_token, "ids": "x,99999999999999999999",
                                                    "back": "https://evil.test/"})
    assert bare.status_code == 303 and bare.headers["location"] == "/notifications"
    assert viewer.get("/notifications/count").json() == {"unread": 1}
    refused = TestClient(app, follow_redirects=False)
    refused.post(f"/test/sign-in/{p['viewer'].id}")
    assert refused.post("/notifications/read", data={"all": "1"}).status_code == 403


# --------------------------------------------------------------------------- filters, count and panel

def test_filters_show_one_kind_or_unread_only(app, db, world):
    p, asset, other = world["people"], world["asset"], world["other"]
    _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    _emit(db, [p["viewer"]], "followed", "commented", ("asset", other.id), actor=p["other"])
    viewer = _signed_in(app, p["viewer"])
    both = _mine(db, p["viewer"])
    mention_id = db.query(Notification).filter_by(user_id=p["viewer"].id, kind="mention").one().id
    assert _ids_on_page(viewer.get("/notifications?kind=mention").text) == {mention_id}
    assert _ids_on_page(viewer.get("/notifications?kind=connector_failure").text) == both  # not offered: no filter
    read = db.query(Notification).filter_by(user_id=p["viewer"].id, kind="followed").one()
    notifications.mark_read(db, p["viewer"], [read.id])
    db.commit()
    assert _ids_on_page(viewer.get("/notifications?unread=1").text) == {mention_id}
    nav = _filters(viewer.get("/notifications?unread=1").text)
    unread = one(nav.xpath(".//a[@href='/notifications' and @aria-current='true']"), "unread filter")
    assert text(unread) == "Unread only"


def test_the_count_is_json_and_never_cached(app, db, world):
    p, asset = world["people"], world["asset"]
    _emit(db, [p["viewer"], p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    viewer = _signed_in(app, p["viewer"])
    response = viewer.get("/notifications/count")
    assert response.status_code == 200 and response.json() == {"unread": 1}  # de-duplicated: one per person
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("application/json")
    assert _signed_in(app, p["admin"]).get("/notifications/count").json() == {"unread": 0}


def test_the_panel_is_a_fragment_with_the_latest_ten(app, db, world):
    p, asset = world["people"], world["asset"]
    for n in range(12):
        _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"],
              now=NOW + timedelta(minutes=n))
    response = _signed_in(app, p["viewer"]).get("/notifications/panel")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    doc = document_fromstring(response.text)
    listing = one(doc.find_class("notif-panel__list"), "panel list")
    items = doc.find_class("notif-panel__item")
    assert len(items) == 10 and items == listing.find_class("notif-panel__item")
    assert "12 unread" in response.text and "<html" not in response.text and "sidebar" not in response.text


def test_the_panel_footer_clears_and_links_to_every_notification(app, db, world):
    """#318: the footer holds Clear (mark every notification read, with the CSRF token) and All notifications."""
    p, asset = world["people"], world["asset"]
    _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    viewer = _signed_in(app, p["viewer"])
    html = viewer.get("/notifications/panel").text
    doc = document_fromstring(html)
    foot = one(doc.find_class("notif-panel__foot"), "panel footer")
    form = _read_form(foot)
    assert one(form.xpath(".//input[@type='hidden' and @name='all']"), "all flag").get("value") == "1"
    token = one(form.xpath(".//input[@type='hidden' and @name='csrf_token']"), "CSRF token")
    assert token.get("value") == viewer.csrf_token
    assert "disabled" not in _clear_button(form).attrib
    assert text(one(foot.xpath(".//a[@href='/notifications']"), "all link")) == "All notifications"
    listing = one(doc.find_class("notif-panel__list"), "panel list")
    assert listing in foot.xpath("preceding::*")  # the list scrolls above the footer
    response = viewer.post("/notifications/read", data={"all": "1", "csrf_token": viewer.csrf_token})
    assert response.status_code == 303
    assert viewer.get("/notifications/count").json() == {"unread": 0}
    cleared = document_fromstring(viewer.get("/notifications/panel").text)
    foot = one(cleared.find_class("notif-panel__foot"), "panel footer")
    assert "disabled" in _clear_button(_read_form(foot)).attrib


# --------------------------------------------------------------------------- record name, escaping, script off

def test_the_record_name_is_drawn_from_the_current_record_and_escaped(app, db, world):
    p, asset = world["people"], world["asset"]
    _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    viewer = _signed_in(app, p["viewer"])
    html = viewer.get("/notifications").text
    assert "Laptop &lt;b&gt;one&lt;/b&gt;" in html and "<b>one</b>" not in html
    asset.name = "Laptop renamed"
    db.commit()
    html = viewer.get("/notifications").text
    assert "Laptop renamed" in html and "Laptop &lt;b&gt;one" not in html


def test_each_notification_reads_as_a_sentence_with_or_without_a_record(app, db, world):
    admin, editor, asset = world["people"]["admin"], world["people"]["editor"], world["asset"]
    _emit(db, [admin], "connector_failure", "failed", None, actor=editor)
    _emit(db, [admin], "whats_new", "released")
    _emit(db, [admin], "warranty", "due", ("asset", asset.id), actor=editor)
    _emit(db, [admin], "mention", "mentioned", ("asset", asset.id), actor=editor)
    page = _signed_in(app, admin).get("/notifications").text
    rows = document_fromstring(page).find_class("notif-row")
    failure = one([row for row in rows if row.xpath(".//a[@href='/integrations']")], "connector notification")
    assert "A connector sync or Microsoft 365 import failed." in text(failure)
    # #429: an older What's new notification names the release of its day, with the release's summary
    release = one([row for row in rows if row.xpath(".//a[starts-with(@href, '/whats-new')]")], "release")
    if _alerts(app):
        assert "is available. " in text(release) and release.xpath(".//a[starts-with(@href, '/whats-new#v')]")
    else:  # Core lists only the releases written for it, and none is as old as this notification (#1006)
        assert "A new version is available. See what is new." in text(release)
    assert "needs attention." in page and "needs attention:" not in page  # the register speaks, not the actor
    assert f"{editor.display_name} mentioned you on" in page
    assert "failed:" not in page


def test_a_staff_notification_links_to_my_items_not_the_asset_page(app, db, world, make_asset):
    staff = world["people"]["staff"]
    mine = make_asset(name="Staff phone", owner_id=staff.id)
    _emit(db, [staff], "checkout", "due", ("asset", mine.id), actor=world["people"]["editor"])
    page = _signed_in(app, staff).get("/notifications").text
    assert "Staff phone" in text(_row_link(page, "/my-assets"))
    assert f'href="/assets/{mine.id}' not in page
    assert not any(href.startswith(f"/assets/{mine.id}") for href in document_fromstring(page).xpath("//@href"))


def test_the_pages_work_with_script_off(app, db, world):
    p, asset = world["people"], world["asset"]
    _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    viewer = _signed_in(app, p["viewer"])
    html = viewer.get("/notifications").text
    _assert_filter(_filters(html), "mention", "Mentions")
    row = one(document_fromstring(html).find_class("notif-row"), "mention")
    form = _read_form(row)
    token = one(form.xpath(".//input[@type='hidden' and @name='csrf_token']"), "CSRF token")
    assert token.get("value") == viewer.csrf_token
    ident = one(form.xpath(".//input[@name='ids']"), "notification ID").get("value")
    assert ident and row.get("id") == f"notification-{ident}"
    button = one(form.xpath(".//button[@type='submit']"), "mark as read")
    assert {"btn", "secondary", "small"}.issubset(button.classes)
    assert text(button).startswith("Mark as read")
    assert row.xpath(".//a[@href=$url]", url=f"/assets/{asset.id}")
    entry = app.state.templates.get_template("_notifications_entry.html").render()
    doc = document_fromstring(entry)
    link = one(doc.xpath("//a[@href='/notifications']"), "notification entry")
    badge = one(link.xpath(".//*[@data-notif-count]"), "unread badge")
    assert badge.get("aria-label") == "0 unread"
    script = one(doc.xpath("//script[starts-with(@src, '/static/js/notifications.js?')]"), "notification script")
    assert re.fullmatch(r"/static/js/notifications\.js\?v=[0-9a-f]{12}", script.get("src"))
    assert "defer" in script.attrib
    assert "style=" not in entry and not re.search(r"\son[a-z]+=", entry)


# --------------------------------------------------------------------------- channels (call 13)
def _alerts(app):
    """Whether the register has the alerts of Assizio Intelligence, which send some kinds (#1006). The public Core does not."""
    return entitlements.current(app).can_read("intelligence")


def _channels(db, person, channel="app", **overrides):
    kinds = [k for k in notifications.KINDS if notifications.may_receive(db, person, k)]
    data = {f"channel_{k}": channel for k in kinds}
    data.update({f"channel_{k}": v for k, v in overrides.items()})
    return data


def test_preferences_save_and_change_what_emit_does(app, db, world):
    p, asset = world["people"], world["asset"]
    viewer = _signed_in(app, p["viewer"])
    page = viewer.get("/account/notifications")
    assert page.status_code == 200
    _channel(page.text, "channel_mention", "Mentions")
    if _alerts(app):
        _channel(page.text, "channel_leaver", "Leavers still holding assets")
    else:
        assert not document_fromstring(page.text).xpath("//*[@name='channel_leaver']")
    assert 'name="channel_connector_failure"' not in page.text  # Admins only
    assert not document_fromstring(page.text).xpath("//*[@name='channel_connector_failure']")

    data = _channels(db, p["viewer"], mention="off")
    data["csrf_token"] = viewer.csrf_token
    response = viewer.post("/account/notifications", data=data)
    assert response.status_code == 303 and response.headers["location"] == "/account/notifications"
    _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    assert _mine(db, p["viewer"]) == set()

    data = _channels(db, p["viewer"], mention="digest")
    data["csrf_token"] = viewer.csrf_token
    assert viewer.post("/account/notifications", data=data).status_code == 303
    _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    row = db.query(Notification).filter_by(user_id=p["viewer"].id).one()
    assert row.digest is True
    mention = _channel(viewer.get("/account/notifications").text, "channel_mention", "Mentions")
    assert one(mention.xpath(".//option[@selected]"), "saved channel").get("value") == "digest"


def test_a_bad_channel_is_a_field_error_and_saves_nothing(app, db, world):
    p = world["people"]
    viewer = _signed_in(app, p["viewer"])
    before = notifications.preferences(db, p["viewer"])["mention"]
    data = _channels(db, p["viewer"], mention="loud")
    data["csrf_token"] = viewer.csrf_token
    response = viewer.post("/account/notifications", data=data)
    assert response.status_code == 200
    assert "Choose a channel from the list for mentions." in response.text
    mention = _channel(response.text, "channel_mention", "Mentions")
    assert mention.get("aria-invalid") == "true"
    assert "err-channel_mention" in mention.get("aria-describedby", "").split()
    error = one(mention.xpath("ancestor::form//*[@id='err-channel_mention']"), "mention error")
    assert text(error) == "Choose a channel from the list for mentions."
    db.expire_all()
    assert notifications.preferences(db, p["viewer"])["mention"] == before
    assert viewer.post("/account/notifications", data=_channels(db, p["viewer"])).status_code == 403


# --------------------------------------------------------------------------- organisation defaults (Admins)

def test_admin_defaults_are_admins_only_and_change_new_choices(app, db, world):
    p, asset = world["people"], world["asset"]
    editor = _signed_in(app, p["editor"])
    assert editor.get("/admin/notifications").status_code == 403
    assert _signed_in(app, p["custom"]).get("/admin/notifications").status_code == 403
    admin = _signed_in(app, p["admin"])
    summary = admin.get("/admin/notifications")
    assert summary.status_code == 200 and "Not set" not in summary.text
    assert 'href="/admin/notifications/edit"' in summary.text
    page = admin.get("/admin/notifications/edit")
    assert page.status_code == 200 and "Save changes" in page.text
    assert 'href="/admin/notifications"' in page.text
    _channel(page.text, "channel_connector_failure", "Connector failures", "/admin/notifications")

    data = {f"channel_{k}": info.default for k, info in notifications.KINDS.items()}
    data["channel_mention"] = "off"
    data["csrf_token"] = admin.csrf_token
    assert admin.post("/admin/notifications", data=data).status_code == 303
    assert notifications.defaults(db)["mention"] == "off"
    _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    assert _mine(db, p["viewer"]) == set()  # a person with no choice of their own gets the new default

    bad = dict(data, channel_mention="loud")
    response = admin.post("/admin/notifications", data=bad)
    assert response.status_code == 200 and "Choose a channel from the list for mentions." in response.text and "Save changes" in response.text
    assert notifications.defaults(db)["mention"] == "off"
    assert editor.post("/admin/notifications", data=data).status_code == 403


# --------------------------------------------------------------------------- who is offered what

def test_each_reader_is_offered_only_the_kinds_they_may_receive(app, db, world):
    # DDR-019: with no notifications at all the page shows only the "nothing yet" panel, so read the kinds with
    # Unread only on, which keeps them.
    p = world["people"]
    viewer_page = _signed_in(app, p["viewer"]).get("/notifications?unread=1").text
    viewer_filters = _filters(viewer_page)
    _assert_filter(viewer_filters, "mention", "Mentions")
    _assert_no_filter(viewer_page, "connector_failure", "Connector failures")
    _assert_filter(viewer_filters, "checkout", "Check-outs")  # Staff kinds are open to everyone above Staff too
    admin_page = _signed_in(app, p["admin"]).get("/notifications?unread=1").text
    _assert_filter(_filters(admin_page), "connector_failure", "Connector failures")
    staff_page = _signed_in(app, p["staff"]).get("/notifications?unread=1").text
    staff_filters = _filters(staff_page)
    if _alerts(app):
        _assert_filter(staff_filters, "owner_confirmation", "Owner confirmations due")
    else:
        _assert_no_filter(staff_page, "owner_confirmation", "Owner confirmations due")
    _assert_no_filter(staff_page, "mention", "Mentions")
    _assert_filter(staff_filters, "checkout", "Check-outs")


# --------------------------------------------------------------------------- route security (the walker)

def test_the_new_routes_keep_the_security_rules(app):
    ours = [(m, r) for m, r in _app_routes(app) if r.path in (
        "/notifications", "/notifications/count", "/notifications/panel", "/notifications/read",
        "/account/notifications", "/admin/notifications", "/admin/notifications/edit")]
    assert {(m, r.path) for m, r in ours} >= {("GET", "/notifications"), ("POST", "/notifications/read"),
                                              ("GET", "/account/notifications"), ("POST", "/account/notifications"),
                                              ("GET", "/admin/notifications"), ("POST", "/admin/notifications")}
    for method, route in ours:
        calls = _dependency_calls(route.dependant)
        assert security.current_user in calls or any(getattr(c, "minimum_role", None) for c in calls), route.path
        if method == "POST":
            assert security.require_csrf in calls, route.path
        minimums = {getattr(c, "minimum_role") for c in calls if hasattr(c, "minimum_role")}
        expected = "admin" if route.path.startswith("/admin/notifications") else "staff"
        assert minimums == {expected}, (route.path, minimums)


def test_mark_read_ignores_unicode_digits_and_invalid_ids(app, db, world):
    p, asset = world["people"], world["asset"]
    made = _emit(db, [p["viewer"]], "mention", "mentioned", ("asset", asset.id), actor=p["other"])
    viewer = _signed_in(app, p["viewer"])
    bad = viewer.post("/notifications/read",
                      data={"csrf_token": viewer.csrf_token, "ids": ["²", "0", "-1", "99999999999999"],
                            "back": "/notifications"})
    assert bad.status_code == 303 and bad.headers["location"] == "/notifications"
    assert viewer.get("/notifications/count").json() == {"unread": 1}
    mixed = viewer.post("/notifications/read",
                        data={"csrf_token": viewer.csrf_token, "ids": ["²", str(made[0].id)],
                              "back": "/notifications"})
    assert mixed.status_code == 303
    assert viewer.get("/notifications/count").json() == {"unread": 0}


def test_staff_team_member_receives_and_sees_owner_confirmation_notifications(app, db, world, make_asset):
    from app.models import Team, TeamMember

    staff = world["people"]["staff"]
    team = Team(name="Platform Ops", name_key="platform ops", source="manual")
    db.add(team)
    db.flush()
    db.add(TeamMember(team_id=team.id, user_id=staff.id))
    team_asset = make_asset(name="Team laptop", owner_group="  platform ops  ")
    other_asset = make_asset(name="Other team laptop", owner_group="Finance")
    db.commit()

    made = _emit(db, [staff], "owner_confirmation", "due", ("asset", team_asset.id))
    ignored = _emit(db, [staff], "owner_confirmation", "due", ("asset", other_asset.id))
    assert len(made) == 1 and ignored == []

    client = _signed_in(app, staff)
    assert client.get("/notifications/count").json() == {"unread": 1}
    page = client.get("/notifications").text
    assert _ids_on_page(page) == {made[0].id}
    assert "Team laptop" in text(_row_link(page, "/my-assets"))
    assert "Team laptop" in client.get("/notifications/panel").text

