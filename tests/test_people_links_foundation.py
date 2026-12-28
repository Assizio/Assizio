"""Directory accounts linked to a person by hand (docs/PEOPLE-AREAS-SPEC.md, design calls 15 to 17): the Microsoft 365
import, licences and leavers read every linked account; Microsoft sign-in never does; a link is refused when the
account belongs to someone else; the previous release's downgrade is refused while links exist.

Core's tests. Those that need ee/ are in ee/tests/test_people_links_foundation.py.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.m365.services import licences
from app.models import AuditEvent, PersonDirectoryLink, User
from app.platform.services import sso
from app.register.services import people_links


T = "11111111-1111-1111-1111-111111111111"


MAIN = "aaaaaaaa-0000-0000-0000-000000000001"


ADM = "aaaaaaaa-0000-0000-0000-000000000002"


OTHER = "bbbbbbbb-0000-0000-0000-000000000003"


@pytest.fixture()
def ann(db):
    person = User(email="ann@example.org", display_name="Ann", role="staff", entra_tenant_id=T, entra_object_id=MAIN)
    db.add(person)
    db.commit()
    return person


def test_the_sign_in_identity_and_hand_links_both_map_to_the_person(db, ann):
    people_links.link(db, ann, T, ADM.upper(), "admin@x")
    db.commit()
    assert people_links.oid_people(db, T) == {MAIN: ann.id, ADM: ann.id}
    assert [p.id for p in people_links.people_for(db, T, [MAIN, ADM, OTHER])] == [ann.id]
    event = db.query(AuditEvent).filter(AuditEvent.entity_type == "user", AuditEvent.entity_id == ann.id).one()
    assert ADM in event.summary and event.actor == "admin@x"


@pytest.mark.parametrize("oid, message", [
    ("not-a-guid", "not a Microsoft Entra account id"),
    (MAIN, "already linked to this person"),
])
def test_a_bad_or_repeated_link_is_refused(db, ann, oid, message):
    with pytest.raises(people_links.LinkError, match=message):
        people_links.link(db, ann, T, oid, "admin@x")


def test_another_persons_account_cannot_be_linked(db, ann):
    bob = User(email="bob@example.org", display_name="Bob", role="admin", entra_tenant_id=T, entra_object_id=OTHER)
    db.add(bob)
    db.commit()
    with pytest.raises(people_links.LinkError, match="someone else"):
        people_links.link(db, ann, T, OTHER, "admin@x")  # Bob's sign-in identity
    people_links.link(db, bob, T, ADM, "admin@x")
    with pytest.raises(people_links.LinkError, match="someone else"):
        people_links.link(db, ann, T, ADM, "admin@x")  # linked to Bob already
    db.rollback()


def test_a_linked_admin_account_signs_nobody_in_as_the_person(db):
    owner = User(email="owner@example.org", display_name="Owner", role="admin", is_owner=True)
    db.add(owner)
    db.commit()
    people_links.link(db, owner, T, ADM, "admin@x")
    db.commit()
    assert sso.person_for_identity(db, T, ADM) is None  # sign-in reads the account's identity only
    assert owner.entra_object_id is None


def test_unlink_removes_only_a_hand_link_and_audits(db, ann):
    row = people_links.link(db, ann, T, ADM, "admin@x")
    db.commit()
    assert not people_links.unlink(db, ann, row.id + 999, "admin@x")
    assert people_links.unlink(db, ann, row.id, "admin@x")
    db.commit()
    assert people_links.oid_people(db, T) == {MAIN: ann.id}
    assert db.query(AuditEvent).filter(AuditEvent.summary.like("Unlinked directory account%")).count() == 1


def test_links_go_with_the_person(db, ann):
    people_links.link(db, ann, T, ADM, "admin@x")
    db.commit()
    db.execute(text("DELETE FROM users WHERE id = :i"), {"i": ann.id})
    db.commit()
    assert db.query(PersonDirectoryLink).count() == 0


def test_licences_count_a_linked_account_for_the_person_and_email_never_picks_a_linked_person(db, ann):
    people_links.link(db, ann, T, ADM, "admin@x")
    carol = User(email="carol@example.org", display_name="Carol", role="staff", sign_in=False)
    db.add(carol)
    db.flush()
    people_links.link(db, carol, T, "cccccccc-0000-0000-0000-000000000009", "admin@x")
    db.commit()
    acc = licences._Account
    out = licences._match(db, T, [acc(ADM, "adm-ann@example.org", "Adm Ann", False, True, {}),
                                  acc(OTHER, "carol@example.org", "Carol 2", False, True, {})])
    assert out == {ADM: ann.id}  # Carol is linked elsewhere, so her address does not match this account


def test_the_link_routes_stay_with_admins_even_for_a_custom_role_editing_people():
    from app.platform.services import permissions

    grants = permissions.Grants(areas={"people": "edit"}, actions=frozenset())
    for method, path in (("POST", "/people/{person_id}/directory/link"),
                         ("POST", "/people/{person_id}/directory/{link_id}/unlink")):
        assert not permissions.allows(grants, method, path, "admin"), path
    assert permissions.allows(grants, "POST", "/people/{person_id}/edit", "editor")  # the rest of People unchanged


def test_sign_in_needs_the_same_tenant_as_well_as_the_same_object_id(db, ann):
    assert sso.person_for_identity(db, T, MAIN).id == ann.id
    assert sso.person_for_identity(db, "22222222-2222-2222-2222-222222222222", MAIN) is None


def test_a_person_cannot_unlink_someone_elses_link(db, ann):
    bob = User(email="bob@example.org", display_name="Bob", role="staff")
    db.add(bob)
    db.commit()
    row = people_links.link(db, ann, T, ADM, "admin@x")
    db.commit()
    assert not people_links.unlink(db, bob, row.id, "admin@x")
    db.commit()
    assert people_links.oid_people(db, T)[ADM] == ann.id
