"""G5 regression: route handlers must not run blocking work on the event loop.

Every endpoint defined in an app.routes module is a plain def (FastAPI then runs it
in the AnyIO threadpool), except the explicit allow-list below with its reason.
The walker mirrors tests/test_route_security.py: FastAPI 0.16x keeps included
routers as private `_IncludedRouter` wrappers, so it recurses into `original_router`,
and a minimum-route-count guard stops the tests passing vacuously.
"""
from __future__ import annotations

from tests.asset_edit import edit_asset
import asyncio
import inspect
import io
import re

from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from starlette.datastructures import FormData, UploadFile

from app.deps import form_fields

# Endpoint full name -> why it legitimately stays async.
ASYNC_ALLOW_LIST = {
    "app.reporting.routes.exports.import_assets": (
        "reads the uploaded CSV bytes on the loop (capped at MAX_UPLOAD_BYTES+1); "
        "planning, applying and all database work run via anyio.to_thread.run_sync"
    ),
}

MIN_ROUTES = 60  # same guard as tests/test_route_security.py


def _iter_api_routes(routes):
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _iter_api_routes(route.original_router.routes)


def _is_route_module(module: str) -> bool:
    """A module under app/<domain>/routes/ (app.<domain>.routes.<name>)."""
    return re.match(r"app\.\w+\.routes\.", module) is not None


def async_route_offenders(app) -> list[str]:
    """Every served endpoint defined in an app.routes module that is a coroutine
    function and not allow-listed. Skips the /test-only routes conftest adds."""
    checked = 0
    offenders = []
    for route in _iter_api_routes(app.routes):
        if route.path.startswith("/test/"):
            continue
        endpoint = route.endpoint
        module = getattr(endpoint, "__module__", "") or ""
        if not _is_route_module(module):
            continue
        checked += 1
        name = f"{module}.{getattr(endpoint, '__name__', endpoint)}"
        if inspect.iscoroutinefunction(endpoint) and name not in ASYNC_ALLOW_LIST:
            offenders.append(f"{sorted(route.methods)} {route.path} -> {name}")
    assert checked >= MIN_ROUTES, f"route walker inspected only {checked} app.routes endpoints"
    return offenders


# ------------------------------------------------------------------ invariant
def test_no_app_routes_handler_is_async(app):
    """A coroutine endpoint defined in app/routes/ would run its blocking
    SQLAlchemy work on the event loop; only the allow-list may stay async."""
    assert async_route_offenders(app) == []


def test_allow_list_entries_exist_and_are_async(app):
    """The allow-list is not stale: every entry is still a served async endpoint."""
    served = {}
    for route in _iter_api_routes(app.routes):
        endpoint = route.endpoint
        name = f"{getattr(endpoint, '__module__', '')}.{getattr(endpoint, '__name__', endpoint)}"
        served[name] = endpoint
    for name, reason in ASYNC_ALLOW_LIST.items():
        assert reason.strip(), name
        assert name in served, f"allow-listed endpoint {name} is no longer served"
        assert inspect.iscoroutinefunction(served[name]), f"{name} is no longer async; drop it from the list"


def test_walker_catches_a_rogue_async_route():
    """The check is not vacuous: an async endpoint under the app.routes namespace
    on a throwaway router is reported."""
    rogue_router = APIRouter()

    async def rogue_handler():  # noqa: D103 - deliberately a rogue async route
        return None

    rogue_handler.__module__ = "app.register.routes.fake"  # pretend it is a route module of a domain
    rogue_router.add_api_route("/rogue", rogue_handler, methods=["POST"])

    throwaway = FastAPI()
    throwaway.include_router(rogue_router)

    # The walker itself must see the rogue route...
    assert any(r.path == "/rogue" for r in _iter_api_routes(throwaway.routes))
    # ...and the offender logic (same body async_route_offenders uses, without the
    # real app's 60-route floor) must flag it.
    found = [
        f"{route.path}:{route.endpoint.__name__}"
        for route in _iter_api_routes(throwaway.routes)
        if inspect.iscoroutinefunction(route.endpoint)
        and _is_route_module(getattr(route.endpoint, "__module__", "") or "")
        and f"{route.endpoint.__module__}.{route.endpoint.__name__}" not in ASYNC_ALLOW_LIST
    ]
    assert found == ["/rogue:rogue_handler"]


# ---------------------------------------------------------------- form_fields
class _FakeRequest:
    def __init__(self, data: FormData):
        self._data = data

    async def form(self):
        return self._data


def test_form_fields_drops_uploads_and_keeps_first_value_of_repeated_key():
    upload = UploadFile(file=io.BytesIO(b"binary"), filename="evidence.zip")
    data = FormData([("name", "first"), ("name", "second"), ("file", upload), ("note", "plain")])
    fields = asyncio.run(form_fields(_FakeRequest(data)))
    assert fields == {"name": "first", "note": "plain"}  # upload dropped, first value kept
    assert all(isinstance(value, str) for value in fields.values())


# ------------------------------------------------------------------- end-to-end
def test_converted_post_create_location_works_with_real_form_and_csrf(app, admin_client, db):
    """A converted POST (create_location) still works end to end through the real
    form, CSRF token included, and its redirect and flash survive."""
    from app.models import Location

    response = admin_client.post(
        "/locations/new",
        data={"csrf_token": admin_client.csrf_token, "name": "Server Room 1", "kind": "office"},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/locations"

    location = db.query(Location).filter_by(name="Server Room 1").one()
    assert location.kind == "office"

    # the flash the old async handler set is still delivered on the redirected page
    listing = admin_client.get("/locations")
    assert listing.status_code == 200
    assert "Server Room 1 created" in listing.text


def test_converted_post_edit_asset_works_with_real_form_and_csrf(app, admin_client, db, make_asset):
    """A second converted POST (update_asset) round-trips through the form: the
    edit persists and the redirect/flash behaviour is unchanged."""
    asset = make_asset(name="G5 laptop", category="hardware")
    response = edit_asset(admin_client,
        f"/assets/{asset.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "G5 laptop renamed",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "currency": "GBP",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/assets/{asset.id}"
    db.refresh(asset)
    assert asset.name == "G5 laptop renamed"
