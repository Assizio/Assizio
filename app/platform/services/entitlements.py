"""Core entitlement state, gating helpers, and extension-backed resolver bridge (issue #957).

Assizio Core (Apache 2.0) defines the ``EntitlementState`` interface and route/job/CLI gating
primitives without shipping commercial keys or licence verification logic. When the private
``ee/licensing`` package is installed alongside Core, ``make_resolver()`` delegates to it through
``app.platform.extensions``. When ``ee/`` is absent, Core always resolves to ``CORE_ONLY``.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Literal

from fastapi import Depends, HTTPException, Request, status

INTELLIGENCE = "intelligence"
COMMERCIAL_MODULES: tuple[str, ...] = (INTELLIGENCE,)
VALID_MODULES: frozenset[str] = frozenset(COMMERCIAL_MODULES)
# Legacy ASZLIC1 tokens minted before v5.1.0 named "identity" as a separate module; map it onto
# the unified Assizio Intelligence entitlement cleanly without re-issuing customer licences.
LEGACY_MODULE_ALIASES: dict[str, str] = {
    "identity": INTELLIGENCE,
}
DEFAULT_GRACE_DAYS = 30

MODULE_LABELS: dict[str, str] = {
    INTELLIGENCE: "Assizio Intelligence",
}

MODULE_DESCRIPTIONS: dict[str, str] = {
    INTELLIGENCE: (
        "Multi-source asset intelligence, security and directory connectors, on-site collector, Explorer graph, "
        "exposures and coverage policies, NHI and identity governance, access certifications, tracked offboarding, "
        "Query Builder, Report Builder, Trends, ISO 27001 audit pack, and AI/MCP hub."
    ),
}


def normalize_module(name: Any) -> str | None:
    """Return the canonical commercial module key for ``name`` (supporting legacy aliases), or None if unknown."""
    if not isinstance(name, str):
        return None
    key = name.strip().lower()
    if key in VALID_MODULES:
        return key
    return LEGACY_MODULE_ALIASES.get(key)

# Connector kind -> required entitlement ("" means included in Assizio Core).
# Commercial connectors under ee/ declare their entitlement directly on ConnectorSpec;
# unknown kinds default to INTELLIGENCE (fail-closed) in connector_entitlement().
CONNECTOR_ENTITLEMENTS: dict[str, str] = {
    "intune": "",
}

# Scheduled / CLI command -> required commercial module(s) (absent means Assizio Core).
# Extension CLI commands under ee/ declare their entitlement directly on CliCommandSpec / ScheduleSpec.
COMMAND_ENTITLEMENTS: dict[str, str | tuple[str, ...]] = {}

# Queued job kind -> required commercial module(s) (absent means Core or dynamically checked per payload).
# Extension job handlers under ee/ declare their entitlement directly on JobHandlerSpec.
JOB_ENTITLEMENTS: dict[str, str | tuple[str, ...]] = {}

# Router dotted module name -> commercial module(s) required ("" / absent means Assizio Core).
# All commercial routers live under ee/ and declare their entitlement directly on RouterSpec.
ROUTER_ENTITLEMENTS: dict[str, str | tuple[str, ...]] = {}

# Pages that only a commercial module serves -> the module(s) that open them ("{}" stands for one part of the address).
# Core never registers these routes, so a link to one is dead unless its module may be read (#1006). Templates gate such
# links with ``entitled()``; code that follows a stored address asks ``path_allowed``.
# ee/tests/test_commercial_paths.py holds this table to the routes the commercial packages register.
COMMERCIAL_PATHS: dict[str, tuple[str, ...]] = {
    "/account/assistants": (INTELLIGENCE,),
    "/admin/ai": (INTELLIGENCE,),
    "/admin/email-alerts": (INTELLIGENCE,),
    "/admin/field-priorities": (INTELLIGENCE,),
    "/admin/findings": (INTELLIGENCE,),
    "/admin/observed-connections": (INTELLIGENCE,),
    "/admin/relationship-evidence": (INTELLIGENCE,),
    "/admin/roles": (INTELLIGENCE,),
    "/admin/saas/entra": (INTELLIGENCE,),
    "/admin/service-accounts": (INTELLIGENCE,),
    "/admin/software-sources": (INTELLIGENCE,),
    "/admin/tags/rules": (INTELLIGENCE,),
    "/admin/webhooks": (INTELLIGENCE,),
    "/ai/changes": (INTELLIGENCE,),
    "/api/explorer": (INTELLIGENCE,),
    "/directory": (INTELLIGENCE,),
    "/explore": (INTELLIGENCE,),
    "/exposures": (INTELLIGENCE,),
    "/freshservice": (INTELLIGENCE,),
    "/identities": (INTELLIGENCE,),
    "/integrations/azure/missing": (INTELLIGENCE,),
    "/integrations/collectors": (INTELLIGENCE,),
    "/integrations/configmgr/missing": (INTELLIGENCE,),
    "/integrations/vcenter/missing": (INTELLIGENCE,),
    "/mailboxes": (INTELLIGENCE,),
    "/people/{}/access": (INTELLIGENCE,),
    "/reconciliation/explain": (INTELLIGENCE,),
    "/reports/api": (INTELLIGENCE,),
    "/reports/builder": (INTELLIGENCE,),
    "/reports/certifications": (INTELLIGENCE,),
    "/reports/coverage": (INTELLIGENCE,),
    "/reports/coverage-gaps": (INTELLIGENCE,),
    "/reports/coverage-gaps.csv": (INTELLIGENCE,),
    "/reports/coverage-policies": (INTELLIGENCE,),
    "/reports/coverage-policies.csv": (INTELLIGENCE,),
    "/reports/coverage.csv": (INTELLIGENCE,),
    "/reports/iso27001": (INTELLIGENCE,),
    "/reports/iso27001.csv": (INTELLIGENCE,),
    "/reports/leavers": (INTELLIGENCE,),
    "/reports/leavers.csv": (INTELLIGENCE,),
    "/reports/query": (INTELLIGENCE,),
    "/reports/service-gaps": (INTELLIGENCE,),
    "/reports/software": (INTELLIGENCE,),
    "/reports/software.csv": (INTELLIGENCE,),
    "/reports/trends": (INTELLIGENCE,),
    "/services": (INTELLIGENCE,),
    "/sharepoint": (INTELLIGENCE,),
    "/software/evidence/review": (INTELLIGENCE,),
}


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


@dataclass(frozen=True)
class EntitlementState:
    edition: Literal["core", "commercial"]
    modules: frozenset[str] = frozenset()
    read_only_modules: frozenset[str] = frozenset()
    source: Literal["core", "licence_env", "licence_file", "licence_lease", "test", "invalid"] = "core"
    organisation: str = ""
    licence_id: str = ""
    issued_at: date | None = None
    expires_at: date | None = None
    grace_days: int = DEFAULT_GRACE_DAYS
    status: Literal["active", "grace", "expired", "invalid"] = "active"
    enforcement: Literal["normal", "read_only"] = "normal"
    error: str = ""

    def visible_modules(self) -> frozenset[str]:
        """Commercial modules whose read views and navigation are accessible."""
        return self.modules | self.read_only_modules

    def can_read(self, module: str) -> bool:
        """Whether read views for ``module`` are permitted ("" / "core" is always permitted)."""
        if not module or module == "core":
            return True
        return module in self.modules or module in self.read_only_modules

    def can_write(self, module: str) -> bool:
        """Whether mutating actions / syncs for ``module`` are permitted."""
        if not module or module == "core":
            return True
        return module in self.modules

    def can_read_any(self, *mods: str) -> bool:
        return any(self.can_read(m) for m in mods)

    def can_write_any(self, *mods: str) -> bool:
        return any(self.can_write(m) for m in mods)

    def at_date(self, day: date) -> EntitlementState:
        """Re-evaluate active/grace/expired status for ``day`` without re-running signature verification."""
        if self.status == "invalid" or self.source in ("core", "test") or self.enforcement == "read_only":
            return self
        all_mods = self.modules | self.read_only_modules
        if not all_mods or self.expires_at is None:
            return self
        if day <= self.expires_at:
            return EntitlementState(
                edition="commercial",
                modules=all_mods,
                source=self.source,
                organisation=self.organisation,
                licence_id=self.licence_id,
                issued_at=self.issued_at,
                expires_at=self.expires_at,
                grace_days=self.grace_days,
                status="active",
                enforcement=self.enforcement,
                error=self.error,
            )
        if (day - self.expires_at).days <= self.grace_days:
            return EntitlementState(
                edition="commercial",
                modules=all_mods,
                source=self.source,
                organisation=self.organisation,
                licence_id=self.licence_id,
                issued_at=self.issued_at,
                expires_at=self.expires_at,
                grace_days=self.grace_days,
                status="grace",
                enforcement=self.enforcement,
                error=self.error,
            )
        return EntitlementState(
            edition="commercial",
            modules=frozenset(),
            read_only_modules=all_mods,
            source=self.source,
            organisation=self.organisation,
            licence_id=self.licence_id,
            issued_at=self.issued_at,
            expires_at=self.expires_at,
            grace_days=self.grace_days,
            status="expired",
            enforcement=self.enforcement,
            error=self.error,
        )

    def edition_label(self) -> str:
        active = [MODULE_LABELS[m] for m in COMMERCIAL_MODULES if self.can_read(m)]
        if not active:
            return "Assizio Core"
        return "Assizio Core + " + " + ".join(m.removeprefix("Assizio ") for m in active)

    def module_status(self, module: str) -> str:
        if module in self.modules:
            return "Active (grace period)" if self.status == "grace" else "Active"
        if module in self.read_only_modules:
            return "Read-only (licence expired)"
        return "Not enabled"


CORE_ONLY = EntitlementState(edition="core", source="core", status="active")


class _CoreOnlyResolver:
    """Fallback resolver used when running pure Assizio Core without ``ee/licensing``."""

    def __init__(self, *, override: EntitlementState | None = None) -> None:
        self._override = override

    def invalidate(self) -> None:
        return None

    def current(self, *, today: date | None = None, now_monotonic: float | None = None) -> EntitlementState:
        return self._override if self._override is not None else CORE_ONLY


def make_resolver(settings: Any, *, override: EntitlementState | None = None) -> Any:
    """Build the active entitlement resolver (``ee.licensing`` when installed, else pure Core)."""
    from app.platform import extensions

    ext_resolver = extensions.load().build_entitlement_resolver(settings, override=override)
    if ext_resolver is not None:
        return ext_resolver
    return _CoreOnlyResolver(override=override)


def parse_module_list(raw: str) -> frozenset[str]:
    """Parse a comma-separated list of commercial module names, mapping legacy aliases and ignoring unknown tokens."""
    found: set[str] = set()
    for part in (raw or "").split(","):
        name = part.strip().lower()
        if name == "all":
            found.update(VALID_MODULES)
        elif (canonical := normalize_module(name)) is not None:
            found.add(canonical)
    return frozenset(found)


_ACTIVE_STATE: ContextVar[EntitlementState | None] = ContextVar("assizio_entitlements", default=None)


@contextmanager
def bind(state: EntitlementState | None) -> Iterator[EntitlementState | None]:
    """Bind ``state`` as the active request/job/CLI entitlement context for nested service calls."""
    token = _ACTIVE_STATE.set(state)
    try:
        yield state
    finally:
        _ACTIVE_STATE.reset(token)


def active() -> EntitlementState | None:
    """Return the ``EntitlementState`` bound to the current HTTP request, worker job, or CLI command, or None."""
    return _ACTIVE_STATE.get()


def active_can_read(module: str) -> bool:
    """Check read entitlement against the bound request/job/CLI state, denying unbound calls."""
    state = _ACTIVE_STATE.get()
    return state is not None and state.can_read(module)


def active_can_write(module: str) -> bool:
    """Check write entitlement against the bound request/job/CLI state, denying unbound calls."""
    state = _ACTIVE_STATE.get()
    return state is not None and state.can_write(module)


def current(app_or_request: Any, *, today: date | None = None) -> EntitlementState:
    """Return the active ``EntitlementState`` for ``app`` or ``request`` (re-evaluating expiry & file changes)."""
    app = getattr(app_or_request, "app", app_or_request)
    app_state = getattr(app, "state", None)
    resolver = getattr(app_state, "entitlement_resolver", None)
    if resolver is not None and callable(getattr(resolver, "current", None)):
        resolved = resolver.current(today=today)
        if app_state is not None:
            app_state.entitlements = resolved
        return resolved
    state = getattr(app_state, "entitlements", None)
    if isinstance(state, EntitlementState):
        return state.at_date(today or _today_utc())
    return CORE_ONLY


def refresh(app_or_request: Any) -> EntitlementState:
    """Invalidate the cached licence state on ``app`` and return the freshly resolved state."""
    app = getattr(app_or_request, "app", app_or_request)
    app_state = getattr(app, "state", None)
    resolver = getattr(app_state, "entitlement_resolver", None)
    if resolver is not None and callable(getattr(resolver, "invalidate", None)):
        resolver.invalidate()
    return current(app)


def path_modules(path: str) -> tuple[str, ...]:
    """The commercial module(s) that serve ``path`` on this register, any one of which opens it; () for a Core page."""
    parts = path.partition("#")[0].partition("?")[0].strip("/").split("/")
    for pattern, modules in COMMERCIAL_PATHS.items():
        wanted = pattern.strip("/").split("/")
        if len(parts) >= len(wanted) and all(w in ("{}", part) for w, part in zip(wanted, parts)):
            return modules
    return ()


def path_allowed(state: EntitlementState, path: str) -> bool:
    """Whether a link to ``path`` opens a page under ``state`` rather than answering "not found"."""
    modules = path_modules(path)
    return not modules or state.can_read_any(*modules)


def active_path_allowed(path: str) -> bool:
    """``path_allowed`` against the bound request/job/CLI state (passes only when unbound in direct unit tests)."""
    state = _ACTIVE_STATE.get()
    return True if state is None else path_allowed(state, path)


def connector_entitlement(kind: str) -> str:
    """Commercial module required by a connector kind, or '' for Assizio Core."""
    from app.platform import extensions

    normal = (kind or "").strip().lower()
    for spec in extensions.load().connectors():
        if spec.kind == normal:
            return spec.entitlement
    return CONNECTOR_ENTITLEMENTS.get(normal, INTELLIGENCE)


def connector_allowed(state: EntitlementState, kind: str, *, write: bool = False) -> bool:
    req = connector_entitlement(kind)
    return state.can_write(req) if write else state.can_read(req)


def _requirement_allowed(state: EntitlementState, req: str | tuple[str, ...] | None, *, write: bool) -> bool:
    if not req:
        return True
    if isinstance(req, tuple):
        return state.can_write_any(*req) if write else state.can_read_any(*req)
    return state.can_write(req) if write else state.can_read(req)


def requirement_label(req: str | tuple[str, ...]) -> str:
    if isinstance(req, tuple):
        return " or ".join(MODULE_LABELS[m] for m in req)
    return MODULE_LABELS[req]


def command_requirement(argv: Sequence[str]) -> str | tuple[str, ...] | None:
    """Commercial module(s) required for a CLI / scheduled command ``argv``, or None for Core."""
    if not argv:
        return None
    cmd = str(argv[0]).strip().lower()
    if cmd == "sync":
        target = str(argv[1]).strip().lower() if len(argv) > 1 else ""
        if not target or target == "all":
            return None  # `sync all` runs Core connectors and skips unentitled commercial connectors
        req = connector_entitlement(target)
        return req or None
    from app.platform import extensions

    for spec in extensions.load().cli_commands():
        if spec.name == cmd:
            return spec.entitlement or None
    for sched in extensions.load().schedules():
        if sched.schedule.command == cmd:
            return sched.entitlement or None
    return COMMAND_ENTITLEMENTS.get(cmd)


def command_allowed(state: EntitlementState, argv: Sequence[str], *, write: bool = True) -> bool:
    """Whether ``argv`` may execute under ``state``."""
    return _requirement_allowed(state, command_requirement(argv), write=write)


def job_requirement(kind: str) -> str | tuple[str, ...] | None:
    """Commercial module(s) required for a queued worker job ``kind``, or None for Core / payload-specific."""
    normal = (kind or "").strip()
    from app.platform import extensions

    for spec in extensions.load().job_handlers():
        if spec.kind == normal:
            return spec.entitlement or None
    return JOB_ENTITLEMENTS.get(normal)


def job_allowed(state: EntitlementState, kind: str, *, write: bool = True) -> bool:
    return _requirement_allowed(state, job_requirement(kind), write=write)


_READ_ONLY_POST_PATHS = frozenset({"/reports/query/run", "/api/v1/queries/run"})


def _wants_json(path: str) -> bool:
    return path.startswith(("/api/", "/reports/api/", "/.well-known/")) or path in (
        "/mcp", "/oauth/token", "/oauth/revoke", "/reports/query/run", "/reports/query/fields",
    )


def _require_browser_session(request: Request) -> None:
    """On browser pages, send unauthenticated visitors to sign-in before checking entitlements."""
    if not _wants_json(request.url.path) and not request.session.get("uid"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in required")


def require(module: str, *, write: bool = False):
    """FastAPI dependency enforcing an entitlement."""
    if module not in VALID_MODULES:
        raise KeyError(module)

    def _guard(request: Request) -> None:
        state = current(request)
        is_write = write or (
            request.method.upper() not in ("GET", "HEAD", "OPTIONS")
            and request.url.path not in _READ_ONLY_POST_PATHS
        )
        if is_write:
            if state.can_write(module):
                return
            _require_browser_session(request)
            label = MODULE_LABELS[module]
            if state.can_read(module):
                raise HTTPException(
                    status.HTTP_403_FORBIDDEN,
                    f"{label} is in read-only mode because the licence has expired.",
                )
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"{label} is not enabled on this installation.")
        if state.can_read(module):
            return
        _require_browser_session(request)
        label = MODULE_LABELS[module]
        code = status.HTTP_403_FORBIDDEN if _wants_json(request.url.path) else status.HTTP_404_NOT_FOUND
        raise HTTPException(code, f"{label} is not enabled on this installation.")

    _guard.entitlement = module  # type: ignore[attr-defined]
    return _guard


def require_any(*mods: str, write: bool = False):
    """FastAPI dependency permitting access when ANY listed commercial module is active."""
    for m in mods:
        if m not in VALID_MODULES:
            raise KeyError(m)

    def _guard(request: Request) -> None:
        state = current(request)
        is_write = write or (
            request.method.upper() not in ("GET", "HEAD", "OPTIONS")
            and request.url.path not in _READ_ONLY_POST_PATHS
        )
        allowed = state.can_write_any(*mods) if is_write else state.can_read_any(*mods)
        if allowed:
            return
        _require_browser_session(request)
        names = " or ".join(MODULE_LABELS[m] for m in mods)
        if is_write and state.can_read_any(*mods):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"{names} is in read-only mode because the licence has expired.",
            )
        code = status.HTTP_403_FORBIDDEN if (is_write or _wants_json(request.url.path)) else status.HTTP_404_NOT_FOUND
        raise HTTPException(code, f"{names} is not enabled on this installation.")

    _guard.entitlements = tuple(mods)  # type: ignore[attr-defined]
    return _guard


def dependencies_for(req: str | tuple[str, ...] | None) -> list[Any]:
    """FastAPI router dependencies for an explicit entitlement requirement."""
    if not req:
        return []
    if isinstance(req, tuple):
        return [Depends(require_any(*req))]
    return [Depends(require(req))]


def router_dependencies(module_name: str) -> list[Any]:
    """FastAPI router dependencies for a route module in ``app.main.router_modules()``."""
    return dependencies_for(ROUTER_ENTITLEMENTS.get(module_name))
