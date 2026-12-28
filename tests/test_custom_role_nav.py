"""The sidebar and palette keep to custom roles (2.47.0, issue #83; docs/TENANTS-ROLES-SPEC.md design call 12).

Core's tests. Those that need ee/ are in ee/tests/test_custom_role_nav.py.
"""

from __future__ import annotations

from app.models import CustomRole, User
from app.register.services.search_scope import scope_for


def test_search_finds_only_the_kinds_of_the_roles_areas(db):
    role = CustomRole(name="Asset readers", name_key="asset readers",
                      permissions={"areas": {"assets": "view", "suppliers": "edit"}})
    db.add(role)
    db.flush()
    user = User(email="reader@example.test", display_name="Reader", role="custom", custom_role_id=role.id,
                is_active=True)
    db.add(user)
    db.commit()
    scope = scope_for(user)
    assert scope.kinds() == ("asset", "supplier", "location")
    role.permissions = {"areas": {}}
    db.commit()
    assert scope_for(user).kinds() == ()
