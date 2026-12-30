"""Application factory. Run with:  uvicorn app.main:create_app --factory"""

from __future__ import annotations

import importlib
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app import hosting
from app.config import Settings, get_settings, secret_problems
from app.db import make_engine, make_session_factory
from app.logging_setup import RequestLog, configure as configure_logging
from app.product import SESSION_COOKIE
from app.security import LoginThrottle, SecretBox
from app.templating import build_templates

log = logging.getLogger("assizio")

# Router modules, in order. Each exposes `router`. A missing module is a start-up error:
# the app should never silently run without a page that the navigation links to.
# The domain packages, in the order their routes are registered (issue #415). FastAPI answers a URL with the
# first route that matches, so a fixed path must come before a ``{param}`` path it would otherwise be taken for;
# each domain lists its own router modules, in order, in ``app/<domain>/routes/__init__.py``. Where two domains
# could answer the same URL, the earlier one here wins; tests/test_domain_layout.py checks every router module is
# listed once.
DOMAINS = ["platform", "register", "m365", "connectors", "reporting", "collaboration"]


def router_modules() -> list[str]:
    """Every router module's dotted name, in registration order."""
    names: list[str] = []
    for domain in DOMAINS:
        package = importlib.import_module(f"app.{domain}.routes")
        names.extend(f"app.{domain}.routes.{name}" for name in package.ROUTER_MODULES)
    return names

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    # No inline scripts are used; styles are served from /static. form-action also names Microsoft's
    # sign-in host (2.12.0 review fix): "Connect Microsoft account" posts to /auth/entra/link, which
    # redirects there, and Chrome and Edge apply form-action to every redirect after a form post.
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                               "frame-ancestors 'none'; form-action 'self' https://login.microsoftonline.com; "
                               "base-uri 'none'; object-src 'none'",
}

# The largest request body the app reads (2.12.0 review fix). Every upload has its own smaller
# limit (5 MB for a CSV or the branding files together), checked with a clear
# message; this cap only stops a body far beyond any of them before Starlette spools it to disk.
MAX_REQUEST_BYTES = 8 * 1024 * 1024


class RequestSizeLimit:
    """Pure ASGI middleware: refuse request bodies over ``max_bytes`` with 413.

    A Content-Length over the limit is refused before anything is read. A body sent without one
    (chunked) is counted while the app reads it. Past the limit the app is told the client went
    away (http.disconnect), whatever it answers is dropped, and the 413 is sent from here. An
    exception raised inside receive instead would escape through Starlette's middleware task
    group as a crash, not reach the error page (found by the 2.12.0 regression test).
    """

    MESSAGE = "The request is larger than the register accepts."

    def __init__(self, app, max_bytes: int = MAX_REQUEST_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = dict(scope.get("headers") or []).get(b"content-length")
        if declared is not None:
            text_value = declared.decode("latin-1").strip()
            if not (text_value.isascii() and text_value.isdigit()) or int(text_value) > self.max_bytes:
                await PlainTextResponse(self.MESSAGE, status_code=413)(scope, receive, send)
                return
        received = 0
        over = False
        started = False
        limit = self.max_bytes

        async def counted_receive():
            nonlocal received, over
            if over:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    over = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):
            nonlocal started
            if over and not started:
                return  # the app's answer to a body it never got in full; the 413 below replaces it
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except Exception:
            if not over:
                raise
        if over and not started:
            await PlainTextResponse(self.MESSAGE, status_code=413)(scope, receive, send)


_INVITE_PATH = re.compile(r"^/invite/[^/?#]+")
_RESET_PATH = re.compile(r"^/password/reset/[^/?#]+")  # 2.19.0: password reset links are secrets too


class MaskInvitationLinks(logging.Filter):
    """Invitation links are secrets until used (2.16.0): uvicorn's access log prints each request path, so
    the token in /invite/<token> is replaced before the line is written."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and args[2].startswith("/invite/"):
            record.args = (*args[:2], _INVITE_PATH.sub("/invite/<hidden>", args[2]), *args[3:])
        elif isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) \
                and args[2].startswith("/password/reset/"):
            record.args = (*args[:2], _RESET_PATH.sub("/password/reset/<hidden>", args[2]), *args[3:])
        return True


def _mask_access_log() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, MaskInvitationLinks) for f in access.filters):
        access.addFilter(MaskInvitationLinks())


def _limit_request_threads(total: int):
    """3.4.0 (#352): a lifespan that sets how many synchronous routes run at once in this process (AnyIO's default
    limiter holds 40 tokens). Each such route holds a database connection, so the limit is kept below the pool size."""
    from contextlib import asynccontextmanager

    import anyio.to_thread

    @asynccontextmanager
    async def lifespan(_app):
        anyio.to_thread.current_default_thread_limiter().total_tokens = total
        yield
        # A worker that is told to stop (a restart, a scale-down) writes the telemetry it still holds in memory.
        recorder = getattr(_app.state, "telemetry", None)
        if recorder is not None:
            try:
                await anyio.to_thread.run_sync(recorder.flush)
            except Exception:  # noqa: BLE001 - telemetry must never stop a worker from stopping
                log.warning("telemetry: the last batch could not be written", exc_info=True)

    return lifespan


def create_app(settings: Settings | None = None, *, entitlements: Any = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.organisation_label)  # 2.50.0 (#110): JSON lines to standard output, the server's journal
    unsafe = secret_problems(settings)  # #1005: a placeholder or a guessable first password, before anything is created
    if unsafe:
        for problem in unsafe:
            log.error("start-up refused: %s", problem)
        raise RuntimeError("The register cannot start: " + " ".join(unsafe))
    if not settings.secret_key or len(settings.secret_key) < 32:
        raise RuntimeError("SECRET_KEY must be set to a random string of at least 32 characters.")
    problems = hosting.startup_problems(settings)  # 2.50.0: hosted mode's own refusals (app/hosting.py)
    if settings.hosted and not hosting.hosted():
        problems.append("The settings say hosted, but HOSTED_MODE is not on in the environment.")
    if problems:
        for problem in problems:
            log.error("start-up refused: %s", problem)
        raise RuntimeError("The register cannot start: " + " ".join(problems))
    if settings.hosted:
        from app.platform.services import keyring

        key_problems = keyring.validate(settings.encryption_key)
        if key_problems:
            raise RuntimeError("The register cannot start: " + " ".join(key_problems))

    engine = make_engine(settings.database_url, settings.db_pool_size, settings.db_max_overflow,
                         settings.db_pool_timeout)
    from app.platform import extensions
    from app.platform.services import entitlements as entitlement_service

    ext_registry = extensions.load()
    install_graph = ext_registry.capability("links.install_graph_refresh")
    session_info = install_graph(settings.graph_live_links) if callable(install_graph) else {}
    # 3.11.0: when Intelligence is loaded, sessions queue a register link rebuild after commits to register records.
    session_factory = make_session_factory(engine, session_info)
    from app.platform.services.health import wait_for_database

    wait_for_database(engine)  # 2.50.0 (#110): a short retry while the database starts

    app = FastAPI(title=settings.app_name,
                  description="The central IT information hub: one automatic inventory of the whole estate, and a way to connect your own AI assistants to it.", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=_limit_request_threads(settings.web_threads))
    _mask_access_log()  # invitation tokens never reach the access log (2.16.0)
    app.state.settings = settings
    app.state.extensions = ext_registry
    app.state.entitlement_resolver = entitlement_service.make_resolver(settings, override=entitlements)
    app.state.entitlements = app.state.entitlement_resolver.current()
    app.state.engine = engine
    app.state.session_factory = session_factory
    for hook in ext_registry.startup_hooks():
        hook.provider(app)
    # 3.11.0: the Microsoft 365 imports' client. On a register loaded with ``demo-data load`` (its own marker, and a
    # People import that names the demo tenant) it answers as the demo tenant; otherwise it is the ordinary client the
    # imports default to.
    from app.platform.services import demo_backend

    app.state.entra_client_factory = demo_backend.client_factory(session_factory)
    app.state.templates = build_templates(settings.app_name)
    app.state.secret_box = SecretBox(settings.encryption_key) if settings.encryption_key else None
    app.state.login_throttle = LoginThrottle(scope="login")  # 3.4.0 (#412): counted in PostgreSQL, shared by every worker
    app.state.support_throttle = LoginThrottle(scope="support")  # 2.36.0: support sign-in failures, per network
    app.state.oauth_throttle = LoginThrottle(scope="oauth")  # 3.7.0 (#492): wrong token exchanges and revoke calls, per network
    app.state.reset_throttle = LoginThrottle(scope="reset")  # 2.19.0: password reset requests and link pages, per network
    app.state.invite_throttle = LoginThrottle(scope="invite")  # #1009: refused invitation links and passwords, per network

    from app import migrate, models  # noqa: F401  (every domain's models register their tables)

    extensions.load_models(ext_registry)
    from app.platform.services import entity_registry, signals

    entity_registry.sync_extension_entity_types()
    signals.sync_extension_signals()

    # Alembic: creates or upgrades the schema; see docs/DEPLOY.md "Upgrading". 2.50.0 (#109): with a lock timeout and a
    # statement timeout, failing with a clear message (migrate.MigrationError) instead of hanging.
    migrate.upgrade(engine, settings.migration_lock_timeout, settings.migration_statement_timeout)
    for mig in ext_registry.migrations():
        migrate.upgrade_package(
            engine,
            mig.migrations_dir,
            mig.version_table,
            settings.migration_lock_timeout,
            settings.migration_statement_timeout,
        )
    if settings.encryption_key:
        from app.platform.services import keyring

        with session_factory() as db:  # 2.50.0 (#112): the key must decrypt this register's stored check value
            key_problems = keyring.check(db, settings.encryption_key)
            db.commit()
        if key_problems:
            for problem in key_problems:
                log.error("encryption key: %s", problem)
            if settings.hosted:
                raise RuntimeError("The register cannot start: " + " ".join(key_problems))

    @app.middleware("http")
    async def db_and_headers(request: Request, call_next):
        db: Session = session_factory()
        request.state.db = db
        request.state.user = None
        try:
            with entitlement_service.bind(entitlement_service.current(request)):
                response = await call_next(request)
        finally:
            db.close()
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if settings.session_https_only:
            # Only when served over https (cookie flag set); never on a plain-http test instance.
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.url.path.startswith("/static/"):
            # #311 (3.0.1): an address carrying the content hash (templating.static_url) never changes for a file, so
            # it is kept a year; anything else is checked against its ETag on every use, so an upgrade is never drawn
            # with an older stylesheet, script or icon.
            if "v" in request.query_params:
                response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
            else:
                response.headers.setdefault("Cache-Control", "no-cache")
        else:
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # SessionMiddleware is added last so it is the outermost layer and request.session
    # is available to everything else.
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie=SESSION_COOKIE,  # renamed in 1.2.0: everyone is signed out once
        max_age=8 * 3600,
        same_site="lax",
        https_only=settings.session_https_only,
    )
    # Outermost but two, so an oversized body is refused before anything else touches it.
    app.add_middleware(RequestSizeLimit, max_bytes=MAX_REQUEST_BYTES)
    # 2.51.0 (#269): one telemetry event per request when telemetry is on (app/platform/services/telemetry.py), written in batches
    # by a background thread outside the request's own transaction.
    from app.platform.services.telemetry import Recorder, TelemetryMiddleware

    app.state.telemetry = Recorder(session_factory)
    app.add_middleware(TelemetryMiddleware, recorder_of=lambda scope: scope["app"].state.telemetry)
    # 2.50.0 (#110): a request id and one log line per request.
    app.add_middleware(RequestLog)
    # 2.50.0 (#107): outermost of all, so every later reader sees the visitor's address under the hosted rule.
    from app.platform.services.client_address import TunnelHeaders

    app.add_middleware(TunnelHeaders)

    for mount_name, directory in ext_registry.static_dirs():
        app.mount(f"/static/{mount_name}", StaticFiles(directory=str(directory)), name=f"static-{mount_name}")
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    @app.get("/healthz")
    def healthz(request: Request) -> PlainTextResponse:
        """Liveness (2.50.0, #110): the process answers. No database call, no session, no template.

        Reads nothing from a closure: FastAPI keeps every endpoint function in a module-level cache, so a
        closure over ``app`` kept each app built (one per test) alive."""
        return PlainTextResponse("ok")

    @app.get("/readyz")
    def readyz(request: Request) -> PlainTextResponse:
        """Readiness (2.50.0, #110): the database answers, the schema is at this build's newest migration and the
        encryption key decrypts the stored check value. The reasons go to the log only, never into the answer."""
        from app.platform.services.health import readiness

        reasons = readiness(request.app)
        if reasons:
            log.warning("readyz: not ready (%s)", "; ".join(reasons))
            return PlainTextResponse("not ready", status_code=503)
        return PlainTextResponse("ok")

    # Registered for Starlette's base class so routing 404/405s get the branded page too
    # (FastAPI's HTTPException is a subclass and is caught as well).
    @app.exception_handler(StarletteHTTPException)
    async def http_exc(request: Request, exc: StarletteHTTPException):
        path = request.url.path
        # /mcp and the OAuth machine endpoints answer programs, not browsers (#386); /oauth/authorize is a page.
        wants_json = path.startswith(("/api/", "/.well-known/")) or path in ("/mcp", "/oauth/token", "/oauth/revoke")
        if exc.status_code == 401 and not wants_json:
            if request.url.path == "/support" or request.url.path.startswith("/support/"):
                # 2.36.0: support pages have their own sign-in and never send anyone to the register's.
                return RedirectResponse("/support/login", status_code=303)
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)
        if wants_json:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        from app.templating import render

        from app.platform.services.access_refusal import refusal_for

        return render(request, "error.html", status_code=exc.status_code, message=exc.detail,  # type: ignore[arg-type]
                      refusal=refusal_for(request, exc))

    # 3.10.0 (#520 Slice 1B): a change to a field the source tool owns on a synced contract, or its delete, from any
    # path the routes did not check first (the ORM hook in app/register/models.py raises it): 403, never a 500.
    from app.register.services.contracts import ReadOnlySyncedRecordError

    @app.exception_handler(ReadOnlySyncedRecordError)
    async def read_only_synced(request: Request, exc: ReadOnlySyncedRecordError):
        db = getattr(request.state, "db", None)
        if db is not None:
            db.rollback()
        return await http_exc(request, StarletteHTTPException(403, str(exc)))

    # PostgreSQL refuses an id above 2,147,483,647 (any crafted URL or form
    # field) raises "integer out of range". That is a request for something that cannot exist, so
    # it gets a branded 404 (400 for a write), never a server error.
    @app.exception_handler(DataError)
    async def data_error(request: Request, exc: DataError):
        db = getattr(request.state, "db", None)
        if db is not None:
            db.rollback()
        detail = str(getattr(exc, "orig", exc)).lower()
        log.info("database refused a value (%s %s): %s", request.method, request.url.path, detail.splitlines()[0][:200])
        if "out of range" in detail and request.method in ("GET", "HEAD"):
            status_code, message = 404, "Not found"
        elif "nul (0x00)" in detail:
            # psycopg refuses text holding a NUL character (2.12.0: a clearer message than "too long").
            status_code, message = 400, "A value contained a character that cannot be stored. Remove it and try again."
        else:
            status_code, message = 400, "A value was out of range or too long to store."
        path = request.url.path
        if path.startswith(("/api/", "/.well-known/")) or path in ("/mcp", "/oauth/token", "/oauth/revoke"):
            return JSONResponse({"detail": message}, status_code=status_code)
        from app.templating import render

        return render(request, "error.html", status_code=status_code, message=message)

    for name in router_modules():
        app.include_router(
            importlib.import_module(name).router,
            dependencies=entitlement_service.router_dependencies(name),
        )
    for spec in ext_registry.routers():
        app.include_router(
            importlib.import_module(spec.module).router,
            dependencies=entitlement_service.dependencies_for(spec.entitlement),
        )

    from app.platform.services.bootstrap import ensure_bootstrap_admin

    from app.platform.services.sso import refresh_policy

    with session_factory() as db:
        ensure_bootstrap_admin(db, settings)
        refresh_policy(app, db)  # sign-in policy cached per process; the settings page refreshes it
        from app.platform.services.mail import purge_log

        if purge_log(db):  # the email log keeps a year; also purged on every send and log view
            db.commit()
        from app.connectors.reconcile import abandon_dead_runs

        # Syncs left marked running by a process that stopped (2.14.0). Safe in every process, the cron
        # CLI included: a sync that is still going holds its run lock, so it is never touched.
        if abandon_dead_runs(db):
            db.commit()
        from app.register.services.tags import check_rules_at_start

        # 3.6.0 (#481): a tag rule whose filter went stale loses its tags at the upgrade, not only when each asset is
        # next saved; every rule is rechecked once per release. Processes starting together take turns (a lock).
        check_rules_at_start(db)
        db.commit()

    return app
