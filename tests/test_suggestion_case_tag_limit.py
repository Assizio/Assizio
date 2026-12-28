"""Suggestion cases keep to the reader's limit by tag, in the list and at a case's own address (#1009, Task 3.9).

A case's Update, Record ticket update and Dismiss pages print the case's title, reason and record name, so they must
refuse whatever the list leaves out, with the answer a case that does not exist gets."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.collaboration.services import inbox_view, relationship_decisions, suggestion_actions
from app.models import AssetTag, CaseEvent, Company, CustomRole, Suggestion, User
from app.register.services import tags
from tests import paid_rows

INBOX = "/suggestions/inbox"
SECRET = "Zanzibar"
# The repair rule's cases can be assigned, sent to the service desk and dismissed, so an editor has all three pages.
PAGES = ("update", "ticket", "dismiss")


def _case(db, asset, name, **fields):
    row = Suggestion(**{"company_id": asset.company_id, "tier": "deterministic", "rule_key": "repair_overdue",
                        "fingerprint": f"repair_overdue:asset:{asset.id}", "severity": "high", "entity_type": "asset",
                        "entity_id": asset.id, "title": f"Repair overdue for {name}", "rationale": f"{name} is away.",
                        "evidence_json": {"entity_label": name, "internal_url": f"/assets/{asset.id}"}, **fields})
    db.add(row)
    db.commit()
    return row


def _client(app, user):
    client = TestClient(app, follow_redirects=False)
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


@pytest.fixture
def world(app, db, make_asset):
    office, servers = tags.create_tag(db, "Office A", "test"), tags.create_tag(db, "Servers", "test")
    seen, hidden = make_asset(name="Visible laptop"), make_asset(name=f"{SECRET} server")
    untagged = make_asset(name=f"{SECRET} printer")
    db.add_all([AssetTag(asset_id=seen.id, tag_id=office.id), AssetTag(asset_id=hidden.id, tag_id=servers.id)])
    far = Company(name="Elsewhere", name_key="elsewhere")
    db.add(far)
    db.flush()
    abroad = make_asset(name=f"{SECRET} abroad", company_id=far.id)
    people = {}
    for name in ("limited", "open"):
        people[name] = User(email=f"{name}@example.test", display_name=name.title(), role="editor", is_active=True)
        db.add(people[name])
    db.flush()
    paid_rows.set_limits(db, [office.id], "test", user=people["limited"])
    db.commit()
    cases = {"seen": _case(db, seen, "Visible laptop"), "hidden": _case(db, hidden, f"{SECRET} server"),
             "untagged": _case(db, untagged, f"{SECRET} printer"), "abroad": _case(db, abroad, f"{SECRET} abroad"),
             # A case about the register as a whole, or about a record that carries no tags, is not theirs either.
             "business_app": _case(db, seen, f"{SECRET} service", entity_type="business_app", entity_id=1,
                                   fingerprint="repair_overdue:business_app:1"),
             # A connection between a permitted asset and a hidden one names the hidden one.
             "observed": _case(db, seen, f"{SECRET} link", rule_key="observed_connection",
                               fingerprint=f"observed_connection:asset:{seen.id}:to:{hidden.id}",
                               proposed_changes_json={"observed_link": {"target_asset_id": hidden.id}})}
    return {"cases": {k: v.id for k, v in cases.items()}, "limited": _client(app, people["limited"]),
            "open": _client(app, people["open"]), "people": people, "office": office, "hidden": hidden, "seen": seen}


HIDDEN = ("hidden", "untagged", "abroad", "business_app", "observed")


@pytest.mark.parametrize("address", ["/suggestions", INBOX, "/suggestions?view=critical",
                                     "/suggestions?check=repair_overdue"])
def test_the_list_holds_only_permitted_cases(world, address):
    page = world["limited"].get(address)
    assert page.status_code == 200 and "Visible laptop" in page.text and SECRET not in page.text
    assert f"{SECRET} server" in world["open"].get(address).text  # the same page without a limit does hold it


@pytest.mark.parametrize("page", PAGES)
@pytest.mark.parametrize("which", HIDDEN)
def test_a_hidden_case_answers_as_one_that_does_not_exist(world, which, page):
    hidden = world["limited"].get(f"{INBOX}/{world['cases'][which]}/{page}")
    missing = world["limited"].get(f"{INBOX}/999999/{page}")
    assert (hidden.status_code, missing.status_code) == (404, 404)
    assert SECRET not in hidden.text and "That suggestion does not exist." in hidden.text


@pytest.mark.parametrize("page", PAGES)
def test_a_permitted_case_still_opens(world, page):
    answer = world["limited"].get(f"{INBOX}/{world['cases']['seen']}/{page}")
    assert answer.status_code == 200 and "Repair overdue for Visible laptop" in answer.text
    control = world["open"].get(f"{INBOX}/{world['cases']['hidden']}/{page}")
    assert control.status_code == 200 and f"{SECRET} server" in control.text


@pytest.mark.parametrize("which", HIDDEN)
@pytest.mark.parametrize("action,fields", [
    ("case", {"action": "assign", "revision": "0", "reason": "Mine"}), ("dismiss", {"reason": "No", "case_revision": "0"}),
    ("snooze", {"days": "30", "case_revision": "0"}), ("accept", {})])
def test_a_hidden_case_cannot_be_changed(db, world, which, action, fields):
    client, ident = world["limited"], world["cases"][which]
    answer = client.post(f"{INBOX}/{ident}/{action}", data={"csrf_token": client.csrf_token, **fields})
    assert answer.status_code == 404 and SECRET not in answer.text
    db.expire_all()
    row = db.get(Suggestion, ident)
    assert (row.status, row.case_revision, row.case_owner_id) == ("pending", 0, None)
    assert not db.query(CaseEvent).count()


def test_the_limit_follows_the_tags_from_list_to_case_to_change(db, world):
    """The whole journey: hidden, then tagged, then listed, opened, assigned and still there on reload."""
    client, ident = world["limited"], world["cases"]["hidden"]
    assert client.get(f"{INBOX}/{ident}/update").status_code == 404
    case = db.get(Suggestion, ident)
    office = db.query(tags.Tag).filter_by(name="Office A").one()
    db.add(AssetTag(asset_id=case.entity_id, tag_id=office.id))
    db.commit()
    assert f"{SECRET} server" in client.get("/suggestions").text
    assert client.get(f"{INBOX}/{ident}/update").status_code == 200
    answer = client.post(f"{INBOX}/{ident}/case", data={"csrf_token": client.csrf_token, "action": "assign",
                                                        "revision": "0", "reason": "Mine now"})
    assert answer.status_code == 303
    db.expire_all()
    assert db.query(CaseEvent).filter_by(suggestion_id=ident).one().actor == "limited@example.test"
    assert "Mine now" in client.get("/suggestions").text


@pytest.fixture
def reader(app, db, world):
    """A custom role that sees assets but may not change them, limited to Office A."""
    role = CustomRole(name="Reader", name_key="reader", permissions={"areas": {"assets": "view"}, "actions": []})
    db.add(role)
    db.flush()
    user = User(email="reader@example.test", display_name="Reader", role="custom", custom_role_id=role.id, is_active=True)
    db.add(user)
    db.flush()
    paid_rows.set_limits(db, [world["office"].id], "test", user=user)
    db.commit()
    return user


@pytest.mark.parametrize("which", HIDDEN)
def test_someone_who_may_not_edit_learns_no_hidden_ids(app, db, world, reader, which):
    """Visibility is asked before the right to change, so "may not" is only ever said of a case they can see."""
    client = _client(app, reader)

    def change(ident):
        return client.post(f"{INBOX}/{ident}/case", data={"csrf_token": client.csrf_token, "action": "assign",
                                                          "revision": "0", "reason": "Mine"}).status_code

    assert (change(world["cases"][which]), change(999999), change(world["cases"]["seen"])) == (404, 404, 403)
    hidden, seen = world["cases"][which], world["cases"]["seen"]
    for act in (lambda i: suggestion_actions.dismiss_suggestion(db, i, reader),
                lambda i: relationship_decisions.decide_pair(db, reader, i, "exclude", "Probe", "x")):
        with pytest.raises(suggestion_actions.SuggestionNotFound):
            act(hidden)
        with pytest.raises(suggestion_actions.SuggestionForbidden):
            act(seen)


@pytest.mark.parametrize("which", HIDDEN)
def test_the_rule_holds_where_no_request_installed_the_limit(db, world, which):
    """A job's session carries no limit, so the rule must apply the person's own."""
    person = world["people"]["limited"]
    assert not inbox_view.visible(db, person, db.get(Suggestion, world["cases"][which]))
    assert inbox_view.visible(db, person, db.get(Suggestion, world["cases"]["seen"]))


def test_a_permitted_case_does_not_name_a_hidden_record(app, db, make_asset, world):
    """A certificate's case says which servers it secures; the names are for people who may see those servers."""
    cert = make_asset(name="Office certificate", category="certificate")
    db.add(AssetTag(asset_id=cert.id, tag_id=world["office"].id))

    def related(asset):
        return {"entity_type": "asset", "entity_id": asset.id, "relationship": "secures"}

    row = _case(db, cert, "Office certificate", rule_key="critical_cert_expiry", entity_type="certificate",
                fingerprint=f"critical_cert_expiry:certificate:{cert.id}",
                rationale=f"It secures Visible laptop, {SECRET} server.",
                evidence_json={"related": [related(world["seen"]), related(world["hidden"])]})
    for address in ("/suggestions", f"{INBOX}/{row.id}/update", f"{INBOX}/{row.id}/dismiss"):
        page = world["limited"].get(address)
        assert page.status_code == 200 and SECRET not in page.text and inbox_view.WITHHELD in page.text
        assert f"It secures Visible laptop, {SECRET} server." in world["open"].get(address).text
    row.evidence_json = {"related": [related(world["seen"])]}
    row.rationale = "It secures Visible laptop."
    db.commit()
    assert "It secures Visible laptop." in world["limited"].get(f"{INBOX}/{row.id}/update").text
