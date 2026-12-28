"""Register access (docs/PEOPLE-AREAS-SPEC.md design call 9, Task X1): the two tabs of the access list.

Register users (``/admin/users``) lists every person whose sign-in account role is not Staff; End users
(``/admin/users/end-users``) lists the Staff accounts. A person with no account is in neither. Admins only, each
row's name opens the person, and both pages are plain HTML (the tab links are anchors, no script needed).

Core's tests. Those that need ee/ are in ee/tests/test_register_access_pages.py.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring, tostring

from app.models import CustomRole, User, utcnow
from app.platform.services import permissions
from app.register.services import tags
from tests import paid_rows
from tests.html_query import one, text  # noqa: F401


REGISTER = "/admin/users"


END_USERS = "/admin/users/end-users"


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _person(db, name: str, role: str | None, **fields) -> User:
    if role is None:
        person = User(email=f"{name.lower().replace(' ', '.')}@access.test", display_name=name, sign_in=False,
                      is_active=True, **fields)
    else:
        person = User(email=f"{name.lower().replace(' ', '.')}@access.test", display_name=name, role=role,
                      is_active=True, **fields)
    db.add(person)
    db.commit()
    return person


@pytest.fixture()
def people(db):
    """One of each kind of sign-in, a Staff person, a person with no account, and a custom role."""
    desk = CustomRole(name="Asset desk", name_key="asset desk",
                      permissions=permissions.to_json(permissions.clean({"areas": {"assets": "edit"}})))
    db.add(desk)
    db.commit()
    office = tags.create_tag(db, "Access office", "test")
    db.commit()
    made = {
        "viewer": _person(db, "Vera Viewer", "viewer"),
        "editor": _person(db, "Ed Editor", "editor"),
        "admin": _person(db, "Ada Admin", "admin"),
        "owner": _person(db, "Olly Owner", "admin", is_owner=True),
        "custom": _person(db, "Cass Custom", "custom", custom_role_id=desk.id),
        "staff": _person(db, "Sam Staff", "staff"),
        "no_account": _person(db, "Nia Nosign", None),
        "limited": _person(db, "Lee Limited", "admin"),
    }
    paid_rows.set_limits(db, [office.id], "test", user=made["limited"])
    db.commit()
    made["custom_role"] = desk
    return made


def _section_nav(html: str):
    return one([nav for nav in document_fromstring(html).iter("nav")
                if {"tabs", "section-tabs"} <= nav.classes], "section tab strip")


def _person_links(html: str):
    """Check every person link, including any that leaked outside the users table."""
    doc = document_fromstring(html)
    table = one([t for t in doc.iter("table") if "users" in t.classes], "users table")
    links = {}
    for row in table.xpath("./tbody/tr[not(td[@colspan])]"):
        link = one(row.xpath("./td[1]//a"), "person link in the first cell")
        match = re.fullmatch(r"/people/(\d+)", link.get("href", ""))
        assert match and text(link) and match[1] not in links
        links[match[1]] = link
    assert list(links.values()) == [a for a in doc.iter("a") if re.fullmatch(r"/people/\d+", a.get("href", ""))]
    return links


def _rows(html: str) -> dict[str, str]:
    return {key: text(link) for key, link in _person_links(html).items()}


def _assert_person_and_edit(html, person_id, name):
    link = _person_links(html)[str(person_id)]
    assert text(link) == name
    row = one(link.xpath("ancestor::tr"), name)
    one(row.xpath(".//a[@href=$url]", url=f"/admin/users/{person_id}/edit"), f"edit {name}")


def _has_badge(root, colour, label):
    return any({"badge", colour} <= node.classes and text(node) == label for node in root.iter("*"))


def test_register_users_lists_every_sign_in_that_is_not_staff(app, admin_client, people):
    html = admin_client.get(REGISTER).text
    listed = _rows(html)
    for key in ("viewer", "editor", "admin", "owner", "custom", "limited"):
        assert str(people[key].id) in listed, key
    assert str(people["staff"].id) not in listed
    assert str(people["no_account"].id) not in listed


def test_end_users_lists_the_staff_person_only(app, admin_client, people):
    listed = _rows(admin_client.get(END_USERS).text)
    assert str(people["staff"].id) in listed
    for key in ("viewer", "editor", "admin", "owner", "custom", "limited", "no_account"):
        assert str(people[key].id) not in listed, key
    assert listed[str(people["staff"].id)] == "Sam Staff"


def test_a_person_without_a_sign_in_account_is_in_neither_list(app, admin_client, db, people):
    nobody = people["no_account"]
    assert nobody.account is None and nobody.role is None
    assert str(nobody.id) not in _rows(admin_client.get(REGISTER).text)
    assert str(nobody.id) not in _rows(admin_client.get(END_USERS).text)


def test_the_tab_links_are_plain_anchors_so_both_pages_work_without_script(app, admin_client):
    for path in (REGISTER, END_USERS):
        html = admin_client.get(path).text
        strip = _section_nav(html)
        assert strip.xpath(".//a[@href]") and not strip.xpath(".//button")
        assert "onclick" not in tostring(strip, encoding="unicode", with_tail=False)
        content = html.split('<div class="app">', 1)[-1].split("</main>", 1)[0]
        assert "onclick=" not in content and "onsubmit=" not in content and "<style" not in content


def test_each_row_name_links_to_the_person_and_the_edit_link_stays(app, admin_client, people):
    html = admin_client.get(REGISTER).text
    viewer = people["viewer"]
    _assert_person_and_edit(html, viewer.id, "Vera Viewer")
    staff_page = admin_client.get(END_USERS).text
    staff = people["staff"]
    _assert_person_and_edit(staff_page, staff.id, "Sam Staff")


def test_end_users_hides_the_authenticator_and_tag_limit_badges(app, admin_client, db, people):
    staff = people["staff"]
    staff.mfa_enabled_at = utcnow()  # an authenticator app, set on the account
    staff.mfa_secret = "placeholder"
    paid_rows.set_limits(db, [tags.create_tag(db, "Staff office", "test").id], "test", user=staff)
    db.commit()
    end_users = admin_client.get(END_USERS).text
    doc = document_fromstring(end_users)
    assert not _has_badge(doc, "info", "App")
    assert not _has_badge(doc, "warn", "Limited")
    register = admin_client.get(REGISTER).text
    limited = _person_links(register)[str(people["limited"].id)]
    assert _has_badge(one(limited.xpath("ancestor::tr"), "limited person"), "warn", "Limited")


def test_empty_states_say_what_to_do(app, admin_client, db, people):
    people["staff"].role = "viewer"  # the only Staff person becomes a viewer, so End users is empty
    db.commit()
    end = admin_client.get(END_USERS).text
    assert ("No end users yet. People get an end user sign-in when they first sign in with Microsoft, "
            "or when you add one.") in end
    assert "New user" not in end and "/admin/users/new" not in end
    assert "New user" in admin_client.get(REGISTER).text


def test_the_new_user_button_is_on_register_users_only(app, admin_client):
    doc = document_fromstring(admin_client.get(REGISTER).text)
    link = one(doc.xpath("//a[@href='/admin/users/new']"), "new user link")
    assert "btn" in link.classes and text(link) == "New user"
    assert "/admin/users/new" not in admin_client.get(END_USERS).text


def test_the_page_heads_and_ledes(app, admin_client):
    register = admin_client.get(REGISTER).text
    assert text(one(document_fromstring(register).xpath("//h1"), "register heading")) == "People and sign-in"
    assert ("People who sign in to the register: Viewers, Editors, Admins, the Owner and custom roles."
            in register)
    end = admin_client.get(END_USERS).text
    assert text(one(document_fromstring(end).xpath("//h1"), "end users heading")) == "People and sign-in"
    assert "People who sign in only to see and confirm their own items (My items)." in end


@pytest.mark.parametrize("path", [REGISTER, END_USERS])
def test_only_admins_reach_either_tab(app, db, path, people):
    editor = _client(app, people["editor"])
    viewer = _client(app, people["viewer"])
    staff = _client(app, people["staff"])
    custom = _client(app, people["custom"])
    limited = _client(app, people["limited"])
    for client in (editor, viewer, staff, custom, limited):
        assert client.get(path).status_code == 403, path
    admin = db.query(User).filter_by(email="admin@example.test").one()
    assert _client(app, admin).get(path).status_code == 200


def test_the_seeded_admin_is_on_register_users(admin_client, db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    assert str(admin.id) in _rows(admin_client.get(REGISTER).text)
