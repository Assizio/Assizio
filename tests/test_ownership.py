"""Transfer ownership and owner-recover (#1005, Task 2.4): app/platform/services/ownership.py, in Core."""
from __future__ import annotations

import io
import threading
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import cli, security
from app.models import AccessLimit, AuditEvent, Company, CustomRole, SignInAccount, Team, TeamMember, User, utcnow
from app.platform.services import local_mfa, ownership, sso
from app.register.services import tags
from tests import paid_rows

PATH = "/admin/users/owner"
PASSWORD = "seven lanterns over the quay"
POLICY = sso.SignInPolicy()


@pytest.fixture()
def person(db):
    def make(email: str, role: str = "admin", **fields) -> User:
        fields.setdefault("password_hash", "scrypt$unused")
        user = User(email=email, display_name=fields.pop("display_name", email.split("@")[0].title()), role=role, **fields)
        db.add(user)
        db.commit()
        return user
    return make


def _signed_in(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


def _post(client, target, email=None, **data):
    return client.post(PATH, data={"csrf_token": client.csrf_token, "owner_id": str(getattr(target, "id", target)),
                                   "confirm_email": target.email if email is None else email, **data})


def _owners(db) -> set[str]:
    db.expire_all()
    return {email for (email,) in db.query(User.email).join(SignInAccount, SignInAccount.person_id == User.id)
            .filter(SignInAccount.is_owner.is_(True))}


# ------------------------------------------------------------------ the page
def test_an_owner_hands_over_from_the_users_page_to_the_audit_log(admin_client, app, db, person):
    """The whole journey with plain links and form posts, no JavaScript."""
    new = person("new.owner@example.test", display_name="Nia Owner")
    users = document_fromstring(admin_client.get("/admin/users").text)
    assert users.xpath(f"//a[@href='{PATH}']")
    page = document_fromstring(admin_client.get(PATH).text)
    form = page.xpath(f"//form[@action='{PATH}'][@method='post']")[0]
    assert [o.get("value") for o in form.xpath(".//select[@name='owner_id']/option")] == ["", str(new.id)]
    assert form.xpath(".//input[@name='after'][@value='admin'][@checked]")
    response = _post(admin_client, new, email=" NEW.owner@example.test ", after="admin")
    assert (response.status_code, response.headers["location"]) == (303, "/admin/users")
    assert _owners(db) == {new.email}
    listed = admin_client.get("/admin/users")
    assert "Nia Owner is now the Owner. You are an Admin." in listed.text
    assert PATH not in listed.text and admin_client.get(PATH).status_code == 403  # no longer theirs to give
    assert db.query(User).filter_by(email="admin@example.test").one().role == "admin"
    said = [e.summary for e in db.query(AuditEvent).filter_by(actor="admin@example.test", entity_type="user")
            .order_by(AuditEvent.id)]
    assert said[-2:] == ["Made new.owner@example.test an Owner", "Removed admin@example.test as an Owner"]
    assert _signed_in(app, new).get(PATH).status_code == 200


def test_an_owner_can_stay_an_owner(admin_client, db, person):
    new = person("second@example.test")
    assert _post(admin_client, new, after="stay").status_code == 303
    assert _owners(db) == {"admin@example.test", new.email}


@pytest.mark.parametrize("role", ["admin", "limited", "editor", "viewer", "staff", "custom"])
def test_nobody_but_an_owner_can_open_or_send_it(app, db, person, role):
    target = person("target@example.test")
    fields = {}
    if role == "custom":
        custom = CustomRole(name="Desk", name_key="desk", permissions={})
        db.add(custom)
        db.flush()
        fields["custom_role_id"] = custom.id
    caller = person("caller@example.test", "admin" if role == "limited" else role, **fields)
    if role == "limited":
        paid_rows.set_limits(db, [tags.create_tag(db, "Office A", "test").id], "test", user=caller)
        db.commit()
    client = _signed_in(app, caller)
    assert client.get(PATH).status_code == 403
    assert _post(client, target).status_code == 403
    assert _post(client, caller).status_code == 403  # nor make themselves the Owner
    assert _owners(db) == {"admin@example.test"}


def test_signed_out_or_without_the_token_it_does_nothing(app, admin_client, db, person):
    target = person("target@example.test")
    data = {"owner_id": str(target.id), "confirm_email": target.email}
    assert admin_client.post(PATH, data=data).status_code == 403
    out = TestClient(app, follow_redirects=False)
    assert out.get(PATH).status_code in (303, 401) and out.post(PATH, data=data).status_code in (303, 401, 403)
    assert _owners(db) == {"admin@example.test"}


def test_only_an_active_admin_who_can_sign_in_can_be_chosen(admin_client, db, person):
    refused = [person("viewer@example.test", "viewer"), person("off@example.test", is_active=False),
               person("invited@example.test", password_hash=None),
               db.query(User).filter_by(email="admin@example.test").one()]
    page = admin_client.get(PATH).text
    assert "No other Admin to choose" in page and 'name="owner_id"' not in page
    for target in refused:
        assert _post(admin_client, target).status_code == 200
    for bad in ("", "0", "999999", "one", "²"):
        assert admin_client.post(PATH, data={"csrf_token": admin_client.csrf_token, "owner_id": bad}).status_code == 200
    assert _owners(db) == {"admin@example.test"}


def test_a_wrong_address_changes_nothing_and_keeps_the_choices(admin_client, db, person):
    person("other@example.test")
    target = person("target@example.test")
    response = _post(admin_client, target, email="other@example.test", after="stay")
    page = document_fromstring(response.text)
    assert response.status_code == 200 and "exactly as shown" in response.text
    assert page.xpath("//input[@id='confirm_email'][@aria-invalid='true']")
    assert page.xpath("//select[@name='owner_id']/option[@selected]/@value") == [str(target.id)]
    assert page.xpath("//input[@name='after'][@checked]/@value") == ["stay"]
    assert _owners(db) == {"admin@example.test"}


def test_an_admin_of_another_company_can_be_chosen_and_is_told_apart(admin_client, db, person):
    """An Owner already administers the people of every company (docs/ACCOUNT-POLICY.md)."""
    other = Company(name="Company B", name_key="company b")
    db.add(other)
    db.commit()
    target = person("b.admin@example.test", company_id=other.id)
    assert "b.admin@example.test), Company B" in admin_client.get(PATH).text
    assert _post(admin_client, target).status_code == 303
    assert _owners(db) == {target.email}


def test_a_new_owner_loses_their_limits_by_tag(admin_client, db, person):
    target = person("limited@example.test")
    paid_rows.set_limits(db, [tags.create_tag(db, "Office A", "test").id], "test", user=target)
    db.commit()
    _post(admin_client, target)
    assert db.query(AccessLimit).filter_by(user_id=target.id).count() == 0


def test_names_are_escaped_and_the_page_has_no_inline_script_or_style(admin_client, person):
    person("x@example.test", display_name="<script>alert(1)</script>")
    response = admin_client.get(PATH)
    main = document_fromstring(response.text).xpath("//main")[0]
    assert not main.xpath(".//script | .//style | .//*[@style] | .//@onclick")
    assert "script-src 'self'" in response.headers["content-security-policy"]


def test_the_page_costs_the_same_however_many_admins_there_are(admin_client, app, person):
    from sqlalchemy import event

    def cost() -> int:
        seen: list[str] = []

        def note(_c, _cur, statement, *_rest):
            seen.append(statement)

        event.listen(app.state.engine, "before_cursor_execute", note)
        try:
            assert admin_client.get(PATH).status_code == 200
        finally:
            event.remove(app.state.engine, "before_cursor_execute", note)
        return len(seen)

    person("a0@example.test")
    cost()  # the first request fills the caches
    few = min(cost() for _ in range(3))  # a request now and then also renews something kept for a while
    for n in range(1, 12):
        person(f"a{n}@example.test")
    assert min(cost() for _ in range(3)) == few


def test_two_owners_leaving_at_once_never_leave_the_register_without_one(app, db, person):
    """Each hands over to the other's victim: the second waits for the first, then reads the accounts again."""
    first = db.query(User).filter_by(email="admin@example.test").one()
    heirs = [person("heir1@example.test"), person("heir2@example.test")]
    ids, barrier, outcomes = (first.id, [(h.id, h.email) for h in heirs]), threading.Barrier(2), []

    def hand_over(heir):
        with app.state.session_factory() as own:
            actor = own.get(User, ids[0])
            assert actor.is_owner
            barrier.wait()
            try:
                ownership.transfer(own, actor, heir[0], heir[1], False, POLICY)
                own.commit()
                outcomes.append("done")
            except ownership.OwnershipError as exc:
                own.rollback()
                outcomes.append(str(exc))

    threads = [threading.Thread(target=hand_over, args=(heir,)) for heir in ids[1]]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(outcomes) == ["Only an Owner can transfer ownership.", "done"]
    assert len(_owners(db)) == 1


@pytest.mark.parametrize("path, form", [
    ("/admin/users/{}/deactivate", {}),
    ("/admin/users/{}/edit", {"display_name": "Heir", "role": "viewer", "is_active": "on"}),
    ("/admin/users/{}/edit", {"display_name": "Heir", "role": "admin"}),
])
def test_another_admin_cannot_switch_off_or_demote_the_new_owner_while_it_is_handed_over(app, db, person, path, form):
    """The other Admin's request reads the heir as a plain Admin, then waits: it must look again once they are the Owner."""
    heir, client = person("heir@example.test"), _signed_in(app, person("other@example.test"))
    owner_id, heir_id = db.query(User.id).filter_by(email="admin@example.test").scalar(), heir.id
    db.commit()
    answers: list[int] = []
    data = {"csrf_token": client.csrf_token, **form}
    request = threading.Thread(target=lambda: answers.append(client.post(path.format(heir_id), data=data).status_code))
    with app.state.session_factory() as handing_over:
        ownership.transfer(handing_over, handing_over.get(User, owner_id), heir_id, "heir@example.test", False, POLICY)
        request.start()
        deadline = time.monotonic() + 30
        while not db.scalar(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND database = "
                                 "(SELECT oid FROM pg_database WHERE datname = current_database())")):
            assert time.monotonic() < deadline and not answers, "the request never waited for the hand-over"
            time.sleep(0.05)
        handing_over.commit()
    request.join(60)
    assert answers == [403]
    assert _owners(db) == {"heir@example.test"}
    new_owner = db.get(User, heir_id)
    assert new_owner.is_active and new_owner.role == "admin"


def test_an_owner_whose_team_is_limited_is_warned_and_lands_on_a_page_they_can_open(admin_client, db, person):
    heir = person("heir@example.test")
    assert "limit by tag applies to you" not in admin_client.get(PATH).text
    team = Team(name="Field", name_key="field")
    db.add(team)
    db.flush()
    db.add(TeamMember(team_id=team.id, user_id=db.query(User.id).filter_by(email="admin@example.test").scalar()))
    paid_rows.set_limits(db, [tags.create_tag(db, "Offshore", "test").id], "test", team=team)
    db.commit()
    assert "limit by tag applies to you" in admin_client.get(PATH).text
    answer = _post(admin_client, heir)
    assert answer.status_code == 303 and _owners(db) == {"heir@example.test"}
    landed = admin_client.get(answer.headers["location"])
    assert landed.status_code == 200 and "Heir is now the Owner. You are an Admin." in landed.text


# ------------------------------------------------------------------ owner-recover
def _recover(app, monkeypatch, *argv, password=None) -> int:
    if password is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(password + "\n"))
        argv = (*argv, "--set-password")
    return cli.main(["owner-recover", *argv], app=app)


def test_recovery_makes_an_admin_the_owner_and_the_lost_one_an_admin(app, db, person, monkeypatch, capsys):
    person("next@example.test")
    assert _recover(app, monkeypatch, "NEXT@example.test") == 0
    out = capsys.readouterr().out
    assert "next@example.test is the Owner" in out and "admin@example.test is no longer an Owner" in out
    assert _owners(db) == {"next@example.test"}
    assert {e.actor for e in db.query(AuditEvent).filter(AuditEvent.summary.contains("Owner"))} == {"cli"}


def test_recovery_creates_the_account_when_nobody_is_left(app, db, monkeypatch, capsys):
    db.query(User).filter_by(email="admin@example.test").one().is_active = False
    db.commit()
    assert _recover(app, monkeypatch, "fresh@example.test") == 1
    assert "--set-password" in capsys.readouterr().out and _owners(db) == {"admin@example.test"}
    assert _recover(app, monkeypatch, "fresh@example.test", "--name", "Fay  Fresh", password=PASSWORD) == 0
    assert PASSWORD not in capsys.readouterr().out
    assert _owners(db) == {"fresh@example.test"}
    fresh = db.query(User).filter_by(email="fresh@example.test").one()
    assert (fresh.display_name, fresh.role) == ("Fay Fresh", "admin")
    client = TestClient(app, follow_redirects=False)
    token = document_fromstring(client.get("/login").text).xpath("//input[@name='csrf_token']/@value")[0]
    signed_in = client.post("/login", data={"csrf_token": token, "email": fresh.email, "password": PASSWORD})
    assert signed_in.status_code == 303


def test_recovery_can_give_the_same_owner_a_new_password(app, db, monkeypatch):
    owner = db.query(User).filter_by(email="admin@example.test").one()
    owner.failed_logins = 9
    db.commit()
    assert _recover(app, monkeypatch, owner.email, password=PASSWORD) == 0
    assert _owners(db) == {owner.email}
    assert security.verify_password(PASSWORD, owner.password_hash) and owner.failed_logins == 0


def test_recovery_promotes_whoever_is_named_and_can_keep_the_owners(app, db, person, monkeypatch, capsys):
    person("viewer@example.test", "viewer")
    assert _recover(app, monkeypatch, "viewer@example.test", "--keep-owners") == 0
    assert "their role was viewer" in capsys.readouterr().out
    assert _owners(db) == {"admin@example.test", "viewer@example.test"}


def test_recovery_gives_a_person_without_an_account_one(app, db, monkeypatch):
    db.add(User(email="plain@example.test", display_name="Pat Plain", sign_in=False))
    db.commit()
    assert _recover(app, monkeypatch, "plain@example.test") == 1  # no way to sign in
    assert db.query(User).filter_by(email="plain@example.test").one().account is None
    assert _recover(app, monkeypatch, "plain@example.test", password=PASSWORD) == 0
    assert _owners(db) == {"plain@example.test"}


@pytest.mark.parametrize("password, said", [("password1234", "too common"), ("short", "at least"), ("", "at least")])
def test_recovery_refuses_a_weak_password_and_changes_nothing(app, db, monkeypatch, capsys, password, said):
    assert _recover(app, monkeypatch, "fresh@example.test", password=password) == 1
    assert said in capsys.readouterr().out
    assert db.query(User).count() == 1 and _owners(db) == {"admin@example.test"}


def test_recovery_refuses_a_bad_address_and_an_account_switched_off(app, db, person, monkeypatch, capsys):
    person("off@example.test", is_active=False)
    assert _recover(app, monkeypatch, "not an address", password=PASSWORD) == 1
    assert _recover(app, monkeypatch, "off@example.test", password=PASSWORD) == 1
    assert "that account is switched off" in capsys.readouterr().out
    assert _owners(db) == {"admin@example.test"}


@pytest.mark.parametrize("wrong_codes, said", [(0, "if it is lost"), (local_mfa.MAX_FAILURES, "locked after too many wrong codes")])
def test_recovery_says_when_the_authenticator_app_stands_in_the_way(app, person, monkeypatch, capsys, wrong_codes, said):
    person("next@example.test", mfa_secret="unused", mfa_enabled_at=utcnow(), mfa_failures=wrong_codes)
    assert _recover(app, monkeypatch, "next@example.test") == 0
    out = capsys.readouterr().out
    assert said in out and "mfa-reset next@example.test" in out


def test_recovery_works_when_password_sign_in_is_off(db, person):
    policy = replace(POLICY, sso_enabled=True, password_sign_in=False)
    user = person("local@example.test")
    with pytest.raises(ownership.OwnershipError, match="no way to sign in"):
        ownership.recover(db, user.email, password=None, name="", keep_owners=False, policy=policy, minimum=12)
    db.rollback()
    done = ownership.recover(db, user.email, password=PASSWORD, name="", keep_owners=False, policy=policy, minimum=12)
    db.commit()
    assert user.is_break_glass and any("break-glass" in note for note in done.notes)
    assert _owners(db) == {user.email}


def test_last_active_owner_cannot_be_demoted_or_deactivated_even_with_other_admins(app, db, person):
    """#1005: an inactive/demoted Owner fails _guard_owner and the last active Owner cannot be removed."""
    from fastapi import HTTPException
    from app.platform.routes import admin as admin_routes

    person("other-admin@example.test", role="admin")
    sole_owner = db.query(User).filter_by(email="admin@example.test").one()
    inactive_owner = person("inactive-owner@example.test", role="admin", is_owner=True, is_active=False)
    db.commit()

    with pytest.raises(HTTPException) as exc:
        admin_routes._guard_owner(inactive_owner, sole_owner)
    assert exc.value.status_code == 403

    assert admin_routes._would_remove_last_owner(db, sole_owner, "editor", True) is True
    assert admin_routes._would_remove_last_owner(db, sole_owner, "admin", False) is True
    assert admin_routes._would_remove_last_owner(db, sole_owner, "admin", True) is False

    with pytest.raises(tags.TagError, match="only Owner"):
        tags.set_owner(db, sole_owner, sole_owner, False)
