"""The page a signed-in person sees when a page needs more access than they have (#131).

``RoleRefused`` is the 403 that ``app/deps.py`` raises. Its detail stays "Insufficient role", so the JSON API and
every other program caller get the same body and status as before. ``refusal_for`` turns it into the words for the
branded error page: what the page needs, what the person has and who can change it. Levels use the labels the
Account page uses (``constants.ROLE_LABELS``); an area refusal for a custom role names the area and the access.
"""
from __future__ import annotations

from fastapi import HTTPException, status

from app import constants
from app.platform.services import permissions

DETAIL = "Insufficient role"
# Where an Admin changes a person's access, named as the navigation names it (app/platform/services/nav.py).
WHERE = "Settings, then People and sign-in, then Register users"
WHERE_ROLES = "Settings, then People and sign-in, then Roles"


class RoleRefused(HTTPException):
    """403 "Insufficient role" that also carries what was needed, for the page (never for the JSON body)."""

    def __init__(self, needs: dict[str, str]):
        super().__init__(status.HTTP_403_FORBIDDEN, DETAIL)
        self.needs = needs


def level_needs(minimum: str) -> dict[str, str]:
    return {"kind": "level", "level": minimum}


def custom_needs(rule: tuple, minimum: str | None) -> dict[str, str]:
    """What a custom role lacks for a route: its area at an access, one action, or (built-in only) a level."""
    if rule[0] == "area":
        return {"kind": "area", "area": rule[1], "access": rule[2]}
    if rule[0] == "action":
        return {"kind": "action", "action": rule[1]}
    return level_needs(minimum or "admin")


def _needs_text(needs: dict[str, str] | None) -> str:
    if not needs:
        return "This page needs a higher access level than yours."
    kind = needs.get("kind")
    if kind == "area":
        name = permissions.AREAS.get(needs["area"], needs["area"])
        return f"This page needs {needs['access']} access to {name}."
    if kind == "action":
        name = permissions.ACTIONS.get(needs["action"], needs["action"])
        return f"This page needs the permission “{name}”."
    return f"This page needs the access level {constants.ROLE_LABELS.get(needs['level'], needs['level'])}."


def refusal_for(request, exc: HTTPException) -> dict[str, str] | None:
    """The words for a 403 about access, or None when the refusal is about something else (a limited access, a
    refused request). Works for the typed refusal and for the older routes that raise a bare "Insufficient role"."""
    user = getattr(request.state, "user", None)
    needs = getattr(exc, "needs", None)
    if exc.status_code != status.HTTP_403_FORBIDDEN or user is None:
        return None
    if needs is None and not str(exc.detail).startswith(DETAIL):
        return None
    has = constants.ROLE_LABELS.get(user.role, user.role)
    custom = user.role == "custom"
    if custom:
        from app.models import CustomRole

        db = getattr(request.state, "db", None)
        role = db.get(CustomRole, user.custom_role_id) if db is not None and user.custom_role_id else None
        has = f"Custom role{f' ({role.name})' if role else ''}"
    who = f"An Admin can change your access under {WHERE}."
    if custom:
        who = f"An Admin can change your access under {WHERE}, or what your custom role allows under {WHERE_ROLES}."
    return {"needs": _needs_text(needs), "has": f"Your access level is {has}.", "who": who}
