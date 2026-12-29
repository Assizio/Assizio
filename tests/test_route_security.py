"""Whole-app security invariants checked over every registered route, so a new route cannot skip them.

Two layers: a structural check of each route's dependency tree, and a black-box check that
calls every route. FastAPI 0.16x keeps included routers as private `_IncludedRouter` wrappers,
so the route walker recurses into `original_router`; a minimum-count guard stops the tests
passing vacuously if that internal changes.
"""
from __future__ import annotations

import re

from fastapi.routing import APIRoute

from app import security
try:
    from ee.intelligence.connectors.routes import collector_api
except ModuleNotFoundError:
    collector_api = None  # type: ignore[assignment]
from app import deps

# (GET /healthz was added by G1 item 8: the container health probe — DB-backed, session-less.)
# (1.2.0: the generated stylesheet and branding files, which the sign-in page needs.)
PUBLIC = {
    ("GET", "/login"), ("POST", "/login"), ("GET", "/healthz"), ("GET", "/readyz"),
    ("GET", "/branding.css"), ("GET", "/branding/files/{name}"),
}
# (2.2.0: Microsoft sign-in. Entra posts the callback from another site, so it cannot carry the
# session's CSRF token; MSAL's state, nonce and PKCE plus the encrypted flow cookie protect it,
# tested in tests/test_sso_foundation.py.)
PUBLIC |= {("GET", "/auth/entra/start"), ("POST", "/auth/entra/callback")}
PUBLIC |= {("GET", "/invite/{token}"), ("POST", "/invite/{token}")}  # 2.16.0: invitation links
# 2.18.0: the authenticator code step and set-up at sign-in. They answer only a half-signed-in session
# (security.pending_user), never a signed-in one, and the POSTs keep the CSRF check (tests/test_local_mfa_foundation.py).
PUBLIC |= {("GET", "/login/code"), ("POST", "/login/code"), ("GET", "/login/enrol"), ("POST", "/login/enrol")}
# 2.19.0: password reset. The request form and the emailed link need no sign-in; both POSTs keep CSRF.
PUBLIC |= {("GET", "/password/forgot"), ("POST", "/password/forgot"),
           ("GET", "/password/reset/{token}"), ("POST", "/password/reset/{token}")}
CSRF_EXEMPT = {("POST", "/auth/entra/callback")}
# 2.23.0: the API routes that make changes take a bearer API token only and refuse a session cookie
# (deps.api_writer), so another site cannot make a signed-in browser call them; a CSRF token has no role.
API_WRITE = {("POST", "/api/v1/assets"), ("PATCH", "/api/v1/assets/{asset_id}"),
             ("POST", "/api/v1/assets/{asset_id}/retire"), ("POST", "/api/v1/requests")}
# Wave 4 (#631): read-only POST query execution takes a Bearer API token with read scope only (deps.api_query_reader)
# and refuses session cookies with 401, so a CSRF token has no role.
API_QUERY_READ = {("POST", "/api/v1/queries/run")}
CSRF_EXEMPT |= API_WRITE
# 2.55.0: the on-site collector's API takes a bearer collector token only (collector_api.collector_auth) and refuses
# API tokens and session cookies; its registration takes a one-time code instead of any credential.
COLLECTOR_REGISTER = {("POST", "/api/v1/collector/register")}
COLLECTOR_API = {("POST", "/api/v1/collector/heartbeat"), ("POST", "/api/v1/collector/token"),
                 ("GET", "/api/v1/collector/config"), ("POST", "/api/v1/collector/uploads"),
                 ("POST", "/api/v1/collector/uploads/{run_key}/pages"),
                 ("POST", "/api/v1/collector/uploads/{run_key}/finish"),
                 ("POST", "/api/v1/collector/uploads/{run_key}/fail")}
CSRF_EXEMPT |= COLLECTOR_REGISTER | {(m, p) for m, p in COLLECTOR_API if m != "GET"}
# 2.36.0: support access. Its pages need a support session (support_access.current_operator), which is never a
# register session; its sign-in and sign-out need only the install setting (support_access.require_enabled). Every
# one answers 404 while SUPPORT_ACCESS is off; the POSTs keep CSRF (tests/test_support_access.py).
SUPPORT_SIGN_IN = {("GET", "/support/login"), ("POST", "/support/login"), ("POST", "/support/logout")}
SUPPORT_PAGES = {("GET", "/support"), ("GET", "/support/reports"), ("GET", "/support/reports/{report_id}"),
                 ("POST", "/support/reports/{report_id}/reply"), ("POST", "/support/reports/{report_id}/status"),
                 # 2.51.0: the telemetry page and its CSV (docs/HOSTED-SERVICE-SPEC.md, design call 23).
                 ("GET", "/support/telemetry"), ("GET", "/support/telemetry.csv")}
SUPPORT_DRAFT_PAGES = {
                 # 2.59.0: quick answer drafts on a report (ee/intelligence/ai/routes/support_drafts.py).
                 ("POST", "/support/reports/{report_id}/draft"),
                 ("POST", "/support/reports/{report_id}/draft/{draft_id}/send"),
                 ("POST", "/support/reports/{report_id}/draft/{draft_id}/discard")}
# Issue #271: the Exchange worker's two endpoints take only the worker's own bearer token (routes/exchange_worker
# .require_worker), never a session, so a CSRF token has no role; they answer 404 while EXCHANGE_WORKER_TOKEN is unset
# (tests/test_mailboxes_foundation.py).
WORKER = {("POST", "/api/worker/exchange/claim"), ("POST", "/api/worker/exchange/jobs/{job_id}/result")}
CSRF_EXEMPT |= WORKER
# 2.59.0 (docs/AI-ACCESS-SPEC.md design calls 1 to 10): the MCP server and its OAuth authorisation server. The
# metadata is public; /mcp, /oauth/token and /oauth/revoke take a bearer token or a public client's form post and
# never read a cookie, so a CSRF token has no role; /oauth/authorize sends a visitor to sign in and needs a register
# session to approve, and its POST keeps the CSRF check. Every one answers 404 while assistants are switched off
# (tests/test_ai_access_foundation.py).
AI_PUBLIC = {("GET", "/.well-known/oauth-protected-resource"), ("GET", "/.well-known/oauth-protected-resource/mcp"),
             ("GET", "/.well-known/oauth-authorization-server"), ("GET", "/mcp"), ("DELETE", "/mcp")}
AI_BEARER = {("POST", "/mcp"), ("POST", "/oauth/token"), ("POST", "/oauth/revoke")}
AI_SIGN_IN = {("GET", "/oauth/authorize"), ("POST", "/oauth/authorize")}
CSRF_EXEMPT |= AI_BEARER | {("DELETE", "/mcp")}
# Sign-out must work even with an expired session; it is still CSRF-protected (checked below).
AUTH_EXEMPT = PUBLIC | {("POST", "/logout")} | SUPPORT_SIGN_IN | SUPPORT_PAGES | SUPPORT_DRAFT_PAGES | WORKER \
    | COLLECTOR_REGISTER | AI_PUBLIC | AI_BEARER | AI_SIGN_IN
STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}
MIN_ROUTES = 60  # the app has well over this many; fewer means the walker broke


def _iter_api_routes(routes):
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _iter_api_routes(route.original_router.routes)


def _app_routes(app) -> list[tuple[str, APIRoute]]:
    found = [
        (method, route)
        for route in _iter_api_routes(app.routes)
        if not route.path.startswith("/test/")
        for method in sorted(route.methods)
    ]
    assert len(found) >= MIN_ROUTES, f"route walker found only {len(found)} routes"
    return found


def _dependency_calls(dependant) -> set:
    found, stack = set(), list(dependant.dependencies)
    while stack:
        dep = stack.pop()
        if dep.call is not None:
            found.add(dep.call)
        stack.extend(dep.dependencies)
    return found


def _concrete(path: str) -> str:
    """Fill path parameters with plausible values."""
    path = path.replace("{kind}", "intune")
    return re.sub(r"\{[^}]+\}", "1", path)


def _expected_csrf_exempt(app) -> set[tuple[str, str]]:
    exempt = {("POST", "/auth/entra/callback")} | API_WRITE
    if app.state.extensions.has("ee.intelligence"):
        exempt |= COLLECTOR_REGISTER | {(m, p) for m, p in COLLECTOR_API if m != "GET"}
        exempt |= AI_BEARER | {("DELETE", "/mcp")} | API_QUERY_READ
    if app.state.extensions.has("ee.identity"):
        exempt |= WORKER
    return exempt


# ------------------------------------------------------------- structural
def test_every_state_changing_route_has_the_csrf_dependency(app):
    expected_exempt = _expected_csrf_exempt(app)
    missing = [f"{m} {r.path}" for m, r in _app_routes(app)
               if m in STATE_CHANGING and (m, r.path) not in expected_exempt
               and security.require_csrf not in _dependency_calls(r.dependant)]
    assert missing == []
    assert expected_exempt <= {(m, r.path) for m, r in _app_routes(app)}  # no stale exemption


def _api_writer_scope(route) -> str | None:
    """The scope an api_writer dependency on the route asks for, or None."""
    scopes = [getattr(c, "api_scope") for c in _dependency_calls(route.dependant) if hasattr(c, "api_scope")]
    return scopes[0] if scopes else None


def _collector_auth(route) -> bool:
    return any(getattr(c, "collector_api", False) for c in _dependency_calls(route.dependant))


def test_every_non_public_route_has_an_auth_dependency(app):
    auth = {security.current_user, deps.api_user, deps.api_query_reader}
    if collector_api is not None:
        auth.add(collector_api.collector_auth)
    missing = [f"{m} {r.path}" for m, r in _app_routes(app)
               if (m, r.path) not in AUTH_EXEMPT and not (_dependency_calls(r.dependant) & auth)
               and _api_writer_scope(r) is None]
    assert missing == []


def test_api_routes_read_with_api_auth_and_only_listed_routes_write(app):
    api = [(m, r) for m, r in _app_routes(app) if r.path.startswith("/api/")
           and not r.path.startswith("/api/v1/collector/")]
    assert api
    query_reads = API_QUERY_READ if app.state.extensions.has("ee.intelligence") else set()
    writes = {(m, r.path): _api_writer_scope(r) for m, r in api
              if m != "GET" and (m, r.path) not in WORKER and (m, r.path) not in query_reads}
    assert set(writes) == API_WRITE
    assert writes == {("POST", "/api/v1/assets"): "assets:create", ("PATCH", "/api/v1/assets/{asset_id}"): "assets:update",
                      ("POST", "/api/v1/assets/{asset_id}/retire"): "assets:retire",
                      ("POST", "/api/v1/requests"): "requests:create"}
    for method, route in api:
        if method == "GET":
            assert deps.api_user in _dependency_calls(route.dependant), route.path
        elif (method, route.path) in query_reads:
            assert deps.api_query_reader in _dependency_calls(route.dependant), route.path


def test_collector_routes_are_exactly_the_listed_ones_and_take_the_collector_token(app):
    found = {(m, r.path): r for m, r in _app_routes(app) if r.path.startswith("/api/v1/collector/")}
    if not app.state.extensions.has("ee.intelligence"):
        assert found == {}
        return
    assert set(found) == COLLECTOR_API | COLLECTOR_REGISTER
    for key, route in found.items():
        assert _collector_auth(route) == (key in COLLECTOR_API), key
        assert deps.api_user not in _dependency_calls(route.dependant)
        assert security.current_user not in _dependency_calls(route.dependant)


# -------------------------------------------------------------- black box
def test_every_state_changing_route_rejects_a_missing_csrf_token(app, admin_client):
    expected_exempt = _expected_csrf_exempt(app)
    wrong = []
    for method, route in _app_routes(app):
        if method not in STATE_CHANGING or (method, route.path) in expected_exempt:
            continue
        response = admin_client.request(method, _concrete(route.path), data={"x": "1"})
        if response.status_code != 403:
            wrong.append(f"{method} {route.path} -> {response.status_code}")
    assert wrong == []


def test_every_protected_route_refuses_anonymous_callers(app, client):
    wrong = []
    all_support = SUPPORT_SIGN_IN | SUPPORT_PAGES | SUPPORT_DRAFT_PAGES
    for method, route in _app_routes(app):
        if (method, route.path) in PUBLIC | COLLECTOR_REGISTER or (method, route.path) in all_support:
            continue  # support routes: tests/test_support_access.py and below
        response = client.request(method, _concrete(route.path))
        expected = {404} if (method, route.path) in WORKER | AI_PUBLIC | AI_BEARER else {403, 404} \
            if (method, route.path) in AI_SIGN_IN else {401} if route.path.startswith("/api/") else {303, 403}
        if response.status_code not in expected:
            wrong.append(f"{method} {route.path} -> {response.status_code}")
        if response.status_code == 303:
            assert response.headers["location"].startswith("/login"), route.path
    assert wrong == []


def test_the_worker_routes_are_exactly_the_listed_ones_and_carry_their_guard(app):
    found = {(m, r.path): _dependency_calls(r.dependant) for m, r in _app_routes(app) if r.path.startswith("/api/worker")}
    if not app.state.extensions.has("ee.identity"):
        assert found == {}
        return
    from ee.identity.routes import exchange_worker

    assert set(found) == WORKER
    for key, calls in found.items():
        assert exchange_worker.require_worker in calls and security.current_user not in calls, key


def test_support_routes_are_exactly_the_listed_ones_and_carry_their_guards(app):
    from app.platform.services import support_access

    expected_pages = SUPPORT_PAGES | (SUPPORT_DRAFT_PAGES if app.state.extensions.has("ee.intelligence") else set())
    found = {(m, r.path): _dependency_calls(r.dependant) for m, r in _app_routes(app) if r.path.startswith("/support")}
    assert set(found) == SUPPORT_SIGN_IN | expected_pages
    for key in expected_pages:
        assert support_access.current_operator in found[key], key
        assert security.current_user not in found[key], key
    for key in SUPPORT_SIGN_IN:
        assert support_access.require_enabled in found[key], key


def test_support_routes_answer_404_when_off_and_send_anonymous_callers_to_the_support_sign_in(app, client):
    from dataclasses import replace

    expected_pages = SUPPORT_PAGES | (SUPPORT_DRAFT_PAGES if app.state.extensions.has("ee.intelligence") else set())
    for method, path in sorted(SUPPORT_SIGN_IN | expected_pages):
        assert client.request(method, _concrete(path)).status_code in (403, 404), path  # 403: a POST without CSRF
    app.state.settings = replace(app.state.settings, support_access=True)
    assert client.get("/support/login").status_code == 200
    for method, path in sorted(expected_pages):
        if method == "GET":
            response = client.get(_concrete(path))
            assert response.status_code == 303 and response.headers["location"] == "/support/login", path


def test_admin_areas_reject_editors(db, client, app):
    from app.models import User

    editor = User(email="ed@example.test", display_name="Ed", role="editor", is_active=True)
    db.add(editor)
    db.commit()
    token = client.post(f"/test/sign-in/{editor.id}").json()["csrf"]
    paths = ["/admin/users", "/admin/tokens", "/integrations", "/integrations/intune"]
    if app.state.extensions.has("ee.intelligence"):
        paths.append("/integrations/snow")
    for path in paths:
        assert client.get(path).status_code == 403, path
    assert client.post("/integrations/intune", data={"csrf_token": token}).status_code == 403
    if app.state.extensions.has("ee.intelligence"):
        assert client.post("/integrations/snow", data={"csrf_token": token}).status_code == 403


def test_the_palette_search_is_a_read_only_route_for_viewers_and_up(app):
    """2.32.0: the command palette's asset search answers GET only, needs the Viewer level (like the asset list
    and every asset page), and sits outside /api/, so the API's token rules do not apply to it."""
    routes = [(m, r) for m, r in _app_routes(app) if r.path == "/search/assets"]
    assert [m for m, _ in routes] == ["GET"]
    levels = {getattr(c, "minimum_role", None) for c in _dependency_calls(routes[0][1].dependant)}
    assert "viewer" in levels and deps.api_user not in _dependency_calls(routes[0][1].dependant)


def test_search_routes_are_read_only_and_scoped(app):
    """2.37.0: the results page and the palette's search answer GET only, take the Staff level (the scope then
    limits Staff to their own items) and sit outside /api/."""
    for path in ("/search", "/search/all"):
        routes = [(m, r) for m, r in _app_routes(app) if r.path == path]
        assert [m for m, _ in routes] == ["GET"], path
        calls = _dependency_calls(routes[0][1].dependant)
        assert "staff" in {getattr(c, "minimum_role", None) for c in calls}, path
        assert deps.api_user not in calls, path


def test_no_interactive_api_docs(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code in (303, 404)


def test_hsts_only_when_https_cookies_are_on(settings):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.main import create_app

    plain = TestClient(create_app(settings), follow_redirects=False).get("/login")
    assert "Strict-Transport-Security" not in plain.headers
    secure = TestClient(create_app(replace(settings, session_https_only=True)), follow_redirects=False).get("/login")
    assert secure.headers["Strict-Transport-Security"].startswith("max-age=31536000")
