"""Custom roles as data (2.47.0, issue #83; docs/TENANTS-ROLES-SPEC.md design calls 11, 13, 16 to 19)."""
from __future__ import annotations

import pytest

from app.models import AuditEvent, CustomRole, User
from app.platform.services import custom_roles, permissions
from app.register.services.search_scope import scope_for
from tests import paid_rows


def _role(db, name="Asset desk", **form) -> CustomRole:
    role = paid_rows.create_role(db, name, {key.removeprefix("area_"): level for key, level in form.items()})
    db.commit()
    return role


def _person(db, email="desk@example.test", role="viewer") -> User:
    user = User(email=email, display_name="Desk", role=role, is_active=True)
    db.add(user)
    db.commit()
    return user


def test_stored_junk_reads_as_nothing():
    grants = permissions.clean({"areas": {"assets": "edit", "users": "edit", "people": "owner"},
                                "actions": ["see_reports", "manage_users"], "role": "admin"})
    assert grants.areas == {"assets": "edit"} and grants.actions == {"see_reports"}
    assert permissions.clean(None).areas == {} and permissions.clean("x").actions == frozenset()


def test_giving_and_taking_a_role_is_audited_and_the_owner_stays_admin(db):
    role = _role(db, area_assets="view")
    person = _person(db)
    custom_roles.assign(db, person, "custom", role.id, "admin@example.test")
    db.commit()
    assert (person.role, person.custom_role_id) == ("custom", role.id)
    custom_roles.assign(db, person, "viewer", None, "admin@example.test")
    db.commit()
    assert (person.role, person.custom_role_id) == ("viewer", None)
    assert db.query(AuditEvent).filter_by(action="role_change", entity_id=person.id).count() == 2
    owner = db.query(User).filter_by(email="admin@example.test").one()
    owner.is_owner = True
    db.commit()
    with pytest.raises(custom_roles.RoleError, match="Owner"):
        custom_roles.assign(db, owner, "custom", role.id, "admin@example.test")
    with pytest.raises(custom_roles.RoleError):
        custom_roles.assign(db, person, "custom", 999999, "admin@example.test")


def test_the_tag_limit_applies_on_top_of_a_custom_role(db):
    from app.register.services import tags

    role = _role(db, area_assets="view")
    person = _person(db)
    custom_roles.assign(db, person, "custom", role.id, "admin@example.test")
    tag = tags.create_tag(db, "Office A", "test")
    db.commit()
    paid_rows.set_limits(db, [tag.id], "admin@example.test", user=person)
    db.commit()
    scope = scope_for(person)
    assert scope.kinds() == ("asset", "location")
    assert scope.tag_limit == frozenset({tag.id})  # design call 19: the limit by tag on top
