"""Custom roles: list them and give one to a person (2.47.0, issue #83; docs/TENANTS-ROLES-SPEC.md design calls 11,
13, 16 to 18). FINAL.

Making, changing and deleting a role is paid: ee/intelligence/platform/services/role_admin.py (#1007). A role that
exists keeps its permissions, and can be given or taken away, whichever edition runs.

- A role is a name (unique ignoring case) and its permissions (app/platform/services/permissions.py: areas at none, view or edit,
  and actions).
- Giving a person a custom role sets ``role = 'custom'`` and the role; giving a built-in role clears it. The Owner
  and admins stay admins here: a custom role is never given to the Owner (the Owner is always an admin).
- Every change to who holds a role is audited (design call 18).
- Only Admins and the Owner reach these: the roles page and the users page map to built-in roles only, so a custom
  role can never grant itself more (design call 13).
"""
from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import CustomRole, User
from app.platform.services import audit


class RoleError(ValueError):
    """A change refused, with a message for the page."""


def all_roles(db: Session) -> list[CustomRole]:
    return db.query(CustomRole).order_by(func.lower(CustomRole.name), CustomRole.id).all()


def assign(db: Session, user: User, role: str, custom_role_id: int | None, actor: str) -> None:
    """Give ``user`` a built-in role (``role`` one of constants.ROLES, ``custom_role_id`` None) or a custom role
    (``role`` "custom" and the role's id). Audited; takes effect on the person's next request."""
    from app.constants import ROLES

    new: tuple[str, int | None]
    if role == "custom":
        found = db.get(CustomRole, custom_role_id) if isinstance(custom_role_id, int) else None
        if found is None:
            raise RoleError("Choose a role from the list.")
        if user.is_owner:
            raise RoleError("The Owner is always an Admin.")
        new = (role, found.id)
    elif role in ROLES:
        new = (role, None)
    else:
        raise RoleError("Choose a role from the list.")
    old = (user.role or "", user.custom_role_id)
    if old == new:
        return
    user.role, user.custom_role_id = new
    db.flush()
    audit.record(db, actor, "role_change", "user", user.id,
                 f"Changed the role of {user.email} to {_label(db, *new)}",
                 {"role": [_label(db, *old), _label(db, *new)]})


def _label(db: Session, role: str, custom_role_id: int | None) -> str:
    if role == "custom":
        found = db.get(CustomRole, custom_role_id) if custom_role_id else None
        return f"custom role {found.name}" if found else "custom role"
    return role
