"""Shared FastAPI dependencies for route modules."""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app import security
from app.constants import ROLES
from app.models import User
from app.platform.services import access, permissions
from app.platform.services.access_refusal import RoleRefused, custom_needs, level_needs


def get_db(request: Request) -> Session:
    """The per-request database session, stashed on request.state by the app middleware."""
    return request.state.db


async def form_fields(request: Request) -> dict[str, str]:
    """The submitted form as strings: the first value per key; an UploadFile under a field is dropped."""
    form = await request.form()  # Starlette caches this, so require_csrf's read is reused
    fields: dict[str, str] = {}
    for key, value in form.multi_items():
        if isinstance(value, str) and key not in fields:
            fields[key] = value
    return fields


async def form_values(request: Request) -> dict[str, list[str]]:
    """Every string value per key in submission order (for checkbox groups); file uploads are dropped."""
    form = await request.form()  # Starlette caches this, so require_csrf's read is reused
    values: dict[str, list[str]] = {}
    for key, value in form.multi_items():
        if isinstance(value, str):
            values.setdefault(key, []).append(value)
    return values


MAX_FORM_FILE_BYTES = 5 * 1024 * 1024  # the largest upload any form takes (a CSV import)


async def form_files(request: Request) -> dict[str, bytes]:
    """Uploaded files by field name: at most MAX_FORM_FILE_BYTES + 1 bytes each, so a service
    can tell an oversized file from one at the limit. Empty file inputs and text fields are dropped.
    """
    form = await request.form()
    files: dict[str, bytes] = {}
    for key, value in form.multi_items():
        if isinstance(value, str) or key in files:
            continue
        data = await value.read(MAX_FORM_FILE_BYTES + 1)
        if data:
            files[key] = data
    return files


LIMITED_REFUSAL = "Your access is limited to part of the register, so this page is not available to you"


def user_dep(minimum: str = "viewer", unlimited: bool | None = None):
    """Dependency factory: signed-in user with at least `minimum` role, sets request.state.user.

    2.44.0 (docs/TAG-ACCESS-SPEC.md design call 6): ``unlimited`` refuses people whose access is limited by tag,
    whatever their role. It defaults to True for admin routes (whole-register tools) and False otherwise; the few
    admin actions on one asset a limited admin can see pass ``unlimited=False``. Kept on the dependency as
    ``unlimited_only`` so tests/test_tag_access_routes.py can read what each route enforces.

    2.20.0: "staff" is below "viewer", so every route asking for "viewer" or above refuses staff accounts.
    Only the portal pages ask for "staff" (tests/test_portal_foundation.py keeps the list). The minimum is kept
    on the dependency as ``minimum_role`` so that test can read what each route enforces.
    """
    if minimum not in ROLES:
        raise ValueError(minimum)
    refuse_limited = (minimum == "admin") if unlimited is None else bool(unlimited)

    def _dep(request: Request, user: User = Depends(security.current_user)) -> User:
        # Set before the check (2.20.0) so a 403 page knows who is signed in: staff get a link to their portal.
        request.state.user = user
        if user.role == "custom":
            # 2.47.0 (docs/TENANTS-ROLES-SPEC.md design calls 12 and 16): the route's one rule, against the role read
            # from the database for this request.
            if not custom_role_allows(request, user, minimum):
                route = request.scope.get("route")
                rule = permissions.rule_for(request.method, getattr(route, "path", "") or "", minimum)
                raise RoleRefused(custom_needs(rule, minimum))
        elif user.role not in ROLES or ROLES.index(user.role) < ROLES.index(minimum):
            raise RoleRefused(level_needs(minimum))
        if refuse_limited and access.current(request.state.db) is not None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, LIMITED_REFUSAL)
        return user

    _dep.minimum_role = minimum  # type: ignore[attr-defined]
    _dep.unlimited_only = refuse_limited  # type: ignore[attr-defined]
    return _dep


def custom_role_allows(request: Request, user: User, minimum: str | None) -> bool:
    """Does the custom role of ``user`` reach the route being served? The rule comes from the matched route's own
    method and path pattern (never the requested URL), through app/platform/services/permissions.py."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if not path:
        return False
    grants = permissions.grants_of(request.state.db, user)
    return grants is not None and permissions.allows(grants, request.method, path, minimum)


def _refused(request: Request, reason: str, token: str | None, token_id: int | None = None) -> None:
    """Record a refused API bearer token (3.7.0, security_events). ``token`` is only used to find its stored row."""
    from app.platform.services import security_events

    db = request.state.db
    if token_id is not None:
        security_events.record(db, "bearer_refused", family=security_events.API, reason=reason,
                               actor=security_events.ACTOR_UNAUTHENTICATED, entity_type="api_token",
                               entity_id=token_id, once=True, summary=f"An API request was refused: {reason}")
        db.commit()
    else:
        security_events.refuse_bearer(db, security_events.API, reason, token)


def _bearer_user(request: Request, token: str | None):
    """The usable token and who it acts as, or a refusal already recorded (3.13.0, #540): (row, user) or None.

    An expired token is refused with the reason "expired" (and its end is audited once), a token of a disabled
    service account with "service account disabled". Both are structured ``bearer_refused`` security events."""
    from app.models import resolve_token
    from app.platform.services import api_tokens

    row, who, why = resolve_token(request.state.db, token or "")
    if who is not None:
        return row, who
    if row is not None and why:
        if why == "expired":
            api_tokens.note_expired(request.state.db, row)
        _refused(request, why, None, row.id)
    else:
        _refused(request, "Invalid or missing API token", token)
    return None


def api_user(request: Request) -> User:
    """Dependency for the read-only JSON API: a bearer token or the normal session cookie.

    Every method that could change data is refused with 405 before any credential is
    looked at, so the read-only promise is enforced in code, not just in routing.
    A bearer header, if present, is the only credential checked (no fallback to the
    cookie), so a bad token always fails with 401.
    """
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        raise HTTPException(status.HTTP_405_METHOD_NOT_ALLOWED, "The API is read-only")
    header = request.headers.get("authorization", "")
    if header:
        scheme, _, token = header.partition(" ")
        if scheme.lower() == "bearer":
            found = _bearer_user(request, token.strip())
        else:
            found = None
            _refused(request, "Invalid or missing API token", None)
        if found is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing API token")
        row, user = found
        if not row.allows("read"):  # 2.23.0: a token made only to make changes cannot read
            _refused(request, "token not allowed to read", None, row.id)
            raise HTTPException(status.HTTP_403_FORBIDDEN, "This token is not allowed to read")
        request.state.api_token = row
        access.install(request.state.db, user)  # 2.44.0: a token keeps to its owner's limit, read at each call
    else:
        user = security.current_user(request)
    if user.role == "custom":
        # 2.47.0 design call 15: a token follows its owner's custom role, read at each call.
        if not custom_role_allows(request, user, "viewer"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
    elif user.role not in ROLES or ROLES.index(user.role) < ROLES.index("viewer"):
        # 2.20.0: staff accounts see only their own items, never the register through the API.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
    request.state.user = user
    return user


def api_query_reader(request: Request) -> User:
    """Dependency for read-only POST query endpoints under /api/v1 (Wave 4, #631).

    Takes a Bearer API token with ``read`` permission only — refuses session cookies with 401 so a
    cross-site browser page cannot trigger it without a CSRF token (same boundary as ``api_writer``).
    Enforces the token owner's active status, role/custom-role, and tag access limit on every call.
    """
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if not header or scheme.lower() != "bearer":
        _refused(request, "no bearer token on API query endpoint", None)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "API query execution requires a Bearer API token")
    found = _bearer_user(request, token.strip())
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing API token")
    row, user = found
    if not row.allows("read"):
        _refused(request, "query token not allowed to read", None, row.id)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This token is not allowed to read")
    if user.role == "custom":
        if not custom_role_allows(request, user, minimum="viewer"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
    elif user.role not in ROLES or ROLES.index(user.role) < 1:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
    access.install(request.state.db, user)
    request.state.api_token = row
    request.state.user = user
    return user


api_query_reader.minimum_role = "viewer"  # type: ignore[attr-defined]
api_query_reader.unlimited_only = False  # type: ignore[attr-defined]


def api_writer(scope: str):
    """Dependency factory for the API routes that make changes (2.23.0, FINAL).

    - A bearer token is the only credential. A session cookie is refused with 401, so a page on another
      site cannot make a signed-in browser change the register (these routes carry no CSRF token).
    - The token must be active, its creator active, and the token must hold ``scope``.
    - The creator must be an editor or admin at the time of the call: a token never does more than the
      person who made it could do now.
    The token row is kept on request.state.api_token, for the audit actor (api_actor). ``minimum_role`` and
    ``api_scope`` let the route tests read what each route enforces.
    """
    from app.models import SCOPES

    if scope not in SCOPES or scope == "read":
        raise ValueError(scope)

    def _dep(request: Request) -> User:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if not header or scheme.lower() != "bearer":
            _refused(request, "no bearer token on a route that makes changes", None)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Changes need an API token")
        found = _bearer_user(request, token.strip())
        if found is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing API token")
        row, user = found
        if not row.allows(scope):
            _refused(request, f"token lacks the {scope} permission", None, row.id)
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"This token is not allowed to: {SCOPES[scope].lower()}")
        if row.service_account_id is not None:
            # 3.13.0 (#540): a service account's token acts with the account's own role, not a person's. Only an
            # "editor" account may make changes; nobody's creator is consulted.
            if user.role != "editor":
                raise HTTPException(status.HTTP_403_FORBIDDEN, "The service account's role cannot make changes")
        elif user.role == "custom":
            if not custom_role_allows(request, user, "editor"):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "The token's owner can no longer make changes")
        elif user.role not in ROLES or ROLES.index(user.role) < ROLES.index("editor"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "The token's owner can no longer make changes")
        access.install(request.state.db, user)  # 2.44.0: changes keep to the owner's limit too
        request.state.user = user
        request.state.api_token = row
        return user

    _dep.minimum_role = "editor"  # type: ignore[attr-defined]
    # A token keeps to its owner's tag limit (access.install above) rather than being refused for it (#312: every
    # gate states which it does, for tests/test_tag_access_routes.py).
    _dep.unlimited_only = False  # type: ignore[attr-defined]
    _dep.api_scope = scope  # type: ignore[attr-defined]
    return _dep


def api_actor(request: Request) -> str:
    """The audit actor for a change made with an API token: the token's name and its owner."""
    row, user = request.state.api_token, request.state.user
    if row.service_account_id is not None:
        return f"api token {row.name} (service account {user.display_name})"[:254]
    return f"api token {row.name} ({user.email})"[:254]
