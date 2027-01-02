"""Core extension contract and guarded ``ee`` loader.

Assizio Core (``app/``, Apache 2.0) never imports commercial packages directly. When optional
commercial packages under ``ee/`` are present on disk, this module loads ``ee`` once and collects
its declarative ``Extension`` objects. When ``ee/`` is absent (the public Core repository and Core
container image), Core runs cleanly with zero commercial extensions loaded.

Fail-closed rule:
- Missing ``ee`` package (``ModuleNotFoundError`` with ``exc.name == "ee"``): pure Core mode.
- Present ``ee`` package that fails to import or register: raise immediately at startup so a broken
  commercial build never silently drops security or licensing controls.
"""
from __future__ import annotations

import importlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("assizio.extensions")


@dataclass(frozen=True)
class RouterSpec:
    module: str
    entitlement: str | tuple[str, ...] = ""


@dataclass(frozen=True)
class ConnectorSpec:
    kind: str
    module: str
    class_name: str
    entitlement: str = "intelligence"
    outbound: bool = False
    snapshot_attr: str = ""  # typed instance evidence available after fetch_devices


@dataclass(frozen=True)
class JobHandlerSpec:
    kind: str
    handler: Callable[[Any, Any], Any]
    entitlement: str | tuple[str, ...] = ""


@dataclass(frozen=True)
class ScheduleSpec:
    schedule: Any
    entitlement: str | tuple[str, ...] = ""


@dataclass(frozen=True)
class CliCommandSpec:
    name: str
    register_parser: Callable[[Any], None]
    handler: Callable[[Any, Any], int]
    entitlement: str | tuple[str, ...] = ""
    scheduled: bool = False


@dataclass(frozen=True)
class MigrationSpec:
    package: str
    migrations_dir: Path
    version_table: str


@dataclass(frozen=True)
class NavGroupSpec:
    group: Any
    after_key: str | None = None


@dataclass(frozen=True)
class NavItemSpec:
    group_key: str
    item: Any
    after_label: str | None = None
    before_label: str | None = None


@dataclass(frozen=True)
class NavTabSpec:
    group_key: str
    item_label: str
    tab: tuple[str, str, str]
    entitlement: str = ""
    after_key: str | None = None
    before_key: str | None = None


@dataclass(frozen=True)
class DetailPanelSpec:
    record_kind: str
    provider: Callable[..., Any]
    entitlement: str = ""


@dataclass(frozen=True)
class ProviderSpec:
    provider: Callable[..., Any]
    entitlement: str = ""


@dataclass(frozen=True)
class Extension:
    """Declarative bundle contributed by one optional package under ``ee/``."""

    name: str
    module_key: str = ""
    routers: tuple[RouterSpec, ...] = ()
    template_dirs: tuple[Path, ...] = ()
    static_dirs: tuple[tuple[str, Path], ...] = ()
    models_modules: tuple[str, ...] = ()
    migrations: tuple[MigrationSpec, ...] = ()
    connectors: tuple[ConnectorSpec, ...] = ()
    job_handlers: tuple[JobHandlerSpec, ...] = ()
    schedules: tuple[ScheduleSpec, ...] = ()
    cli_commands: tuple[CliCommandSpec, ...] = ()
    nav_groups: tuple[NavGroupSpec, ...] = ()
    nav_items: tuple[NavItemSpec, ...] = ()
    nav_tabs: tuple[NavTabSpec, ...] = ()
    entity_types: tuple[Any, ...] = ()
    person_data_kinds: tuple[Any, ...] = ()
    detail_panels: tuple[DetailPanelSpec, ...] = ()
    search_providers: tuple[ProviderSpec, ...] = ()
    signal_providers: tuple[ProviderSpec, ...] = ()
    suggestion_providers: tuple[ProviderSpec, ...] = ()
    my_items_providers: tuple[ProviderSpec, ...] = ()
    query_entities: tuple[ProviderSpec, ...] = ()
    query_fields: tuple[ProviderSpec, ...] = ()
    startup_hooks: tuple[ProviderSpec, ...] = ()
    capabilities: tuple[tuple[str, Any], ...] = ()
    secret_forget_hooks: tuple[tuple[str, Callable[[Any, str], None]], ...] = ()
    demo_seeders: tuple[tuple[str, Callable[..., Any]], ...] = ()
    entitlement_resolver_factory: Callable[..., Any] | None = None
    edition_summary_provider: Callable[[Any], tuple[list[dict[str, str]], bool]] | None = None
    admin_banner_providers: tuple[Callable[[Any, Any], dict[str, str] | None], ...] = ()


class ExtensionRegistry:
    """In-memory registry populated once from ``ee`` (empty when running pure Assizio Core)."""

    def __init__(self) -> None:
        self._extensions: list[Extension] = []
        self._by_name: dict[str, Extension] = {}

    def register(self, ext: Extension) -> None:
        if ext.name in self._by_name:
            raise ValueError(f"Duplicate extension registration: {ext.name}")
        self._extensions.append(ext)
        self._by_name[ext.name] = ext

    @property
    def extensions(self) -> tuple[Extension, ...]:
        return tuple(self._extensions)

    def has(self, name: str) -> bool:
        return name in self._by_name

    def routers(self) -> list[RouterSpec]:
        out: list[RouterSpec] = []
        for ext in self._extensions:
            out.extend(ext.routers)
        return out

    def template_dirs(self) -> list[Path]:
        out: list[Path] = []
        for ext in self._extensions:
            for directory in ext.template_dirs:
                if directory.is_dir():
                    out.append(directory)
        return out

    def static_dirs(self) -> list[tuple[str, Path]]:
        out: list[tuple[str, Path]] = []
        for ext in self._extensions:
            for mount_name, directory in ext.static_dirs:
                if directory.is_dir():
                    out.append((mount_name, directory))
        return out

    def models_modules(self) -> list[str]:
        out: list[str] = []
        for ext in self._extensions:
            out.extend(ext.models_modules)
        return out

    def migrations(self) -> list[MigrationSpec]:
        out: list[MigrationSpec] = []
        for ext in self._extensions:
            out.extend(ext.migrations)
        return out

    def connectors(self) -> list[ConnectorSpec]:
        out: list[ConnectorSpec] = []
        for ext in self._extensions:
            out.extend(ext.connectors)
        return out

    def job_handlers(self) -> list[JobHandlerSpec]:
        out: list[JobHandlerSpec] = []
        for ext in self._extensions:
            out.extend(ext.job_handlers)
        return out

    def schedules(self) -> list[ScheduleSpec]:
        out: list[ScheduleSpec] = []
        for ext in self._extensions:
            out.extend(ext.schedules)
        return out

    def cli_commands(self) -> list[CliCommandSpec]:
        out: list[CliCommandSpec] = []
        for ext in self._extensions:
            out.extend(ext.cli_commands)
        return out

    def nav_groups(self) -> list[NavGroupSpec]:
        out: list[NavGroupSpec] = []
        for ext in self._extensions:
            out.extend(ext.nav_groups)
        return out

    def nav_items(self) -> list[NavItemSpec]:
        out: list[NavItemSpec] = []
        for ext in self._extensions:
            out.extend(ext.nav_items)
        return out

    def nav_tabs(self) -> list[NavTabSpec]:
        out: list[NavTabSpec] = []
        for ext in self._extensions:
            out.extend(ext.nav_tabs)
        return out

    def entity_types(self) -> list[Any]:
        out: list[Any] = []
        for ext in self._extensions:
            out.extend(ext.entity_types)
        return out

    def person_data_kinds(self) -> list[Any]:
        out: list[Any] = []
        for ext in self._extensions:
            out.extend(ext.person_data_kinds)
        return out

    def detail_panels(self, record_kind: str) -> list[DetailPanelSpec]:
        return [
            panel
            for ext in self._extensions
            for panel in ext.detail_panels
            if panel.record_kind == record_kind
        ]

    def record_context(self, record_kind: str, *, entitlements: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Collect template context contributed by entitled detail-panel providers for ``record_kind``."""
        merged: dict[str, Any] = {}
        for panel in self.detail_panels(record_kind):
            if panel.entitlement and (entitlements is None or not entitlements.can_read(panel.entitlement)):
                continue
            extra = panel.provider(**kwargs)
            if isinstance(extra, dict):
                merged.update(extra)
        return merged

    def search_providers(self) -> list[ProviderSpec]:
        return [p for ext in self._extensions for p in ext.search_providers]

    def signal_providers(self) -> list[ProviderSpec]:
        return [p for ext in self._extensions for p in ext.signal_providers]

    def suggestion_providers(self) -> list[ProviderSpec]:
        return [p for ext in self._extensions for p in ext.suggestion_providers]

    def my_items_providers(self) -> list[ProviderSpec]:
        return [p for ext in self._extensions for p in ext.my_items_providers]

    def query_entities(self) -> list[ProviderSpec]:
        return [p for ext in self._extensions for p in ext.query_entities]

    def query_fields(self) -> list[ProviderSpec]:
        return [p for ext in self._extensions for p in ext.query_fields]

    def startup_hooks(self) -> list[ProviderSpec]:
        return [p for ext in self._extensions for p in ext.startup_hooks]

    def capability(self, name: str) -> Any | None:
        """Look up a named callable/service contributed by a loaded extension, or None in pure Core."""
        for ext in self._extensions:
            for key, value in ext.capabilities:
                if key == name:
                    return value
        return None

    def capabilities(self, name: str) -> list[Any]:
        """Return every extension capability registered under ``name`` (in registration order)."""
        return [
            value
            for ext in self._extensions
            for key, value in ext.capabilities
            if key == name
        ]

    def forget_secret(self, row_key: str, db: Any, actor: str) -> bool:
        """Run an extension-registered secret cleanup hook for ``app_settings.key == row_key``."""
        for ext in self._extensions:
            for key, handler in ext.secret_forget_hooks:
                if key == row_key:
                    handler(db, actor)
                    return True
        return False

    def demo_seeders(self, stage: str, entitlements: Any) -> list[Callable[..., Any]]:
        """Return demo-data seeders attached to ``stage`` (e.g. ``microsoft_365``) by the extensions the licence covers."""
        return [
            fn
            for ext in self._extensions
            for name, fn in ext.demo_seeders
            if name == stage and entitlements.can_write(ext.module_key)
        ]

    def build_entitlement_resolver(self, settings: Any, *, override: Any = None) -> Any:
        for ext in self._extensions:
            if ext.entitlement_resolver_factory is not None:
                return ext.entitlement_resolver_factory(settings, override=override)
        return None

    def edition_summary(self, request: Any) -> tuple[list[dict[str, str]], bool]:
        for ext in self._extensions:
            if ext.edition_summary_provider is not None:
                return ext.edition_summary_provider(request)
        return ([], False)

    def admin_banners(self, request: Any, user: Any) -> list[dict[str, str]]:
        """Return optional Admin-only status banners contributed by loaded extensions."""
        banners: list[dict[str, str]] = []
        for ext in self._extensions:
            for provider in ext.admin_banner_providers:
                item = provider(request, user)
                if item:
                    banners.append(item)
        return banners


_LOCK = threading.Lock()
_REGISTRY: ExtensionRegistry | None = None
_ALLOW_EE: bool = True


def load(*, allow_ee: bool | None = None) -> ExtensionRegistry:
    """Return the loaded ``ExtensionRegistry`` (loading ``ee`` once when present and allowed)."""
    global _REGISTRY, _ALLOW_EE
    with _LOCK:
        if allow_ee is not None and allow_ee != _ALLOW_EE:
            _ALLOW_EE = allow_ee
            _REGISTRY = None
        if _REGISTRY is not None:
            return _REGISTRY
        reg = ExtensionRegistry()
        if _ALLOW_EE:
            try:
                ee_pkg = importlib.import_module("ee")
            except ModuleNotFoundError as exc:
                if exc.name == "ee":
                    log.debug("extensions: ee package not installed; running Assizio Core")
                else:
                    raise
            else:
                register_fn = getattr(ee_pkg, "register", None)
                if callable(register_fn):
                    register_fn(reg)
        _REGISTRY = reg
        return _REGISTRY


def reset_for_tests(*, allow_ee: bool = True) -> None:
    """Reset cached extension registry in tests (e.g. to simulate pure Core with ``allow_ee=False``)."""
    import sys

    global _REGISTRY, _ALLOW_EE
    with _LOCK:
        _ALLOW_EE = allow_ee
        _REGISTRY = None
    er = sys.modules.get("app.platform.services.entity_registry")
    if er is not None and hasattr(er, "sync_extension_entity_types"):
        er.sync_extension_entity_types()
    sg = sys.modules.get("app.platform.services.signals")
    if sg is not None and hasattr(sg, "sync_extension_signals"):
        sg.sync_extension_signals()
    fr = sys.modules.get("app.reporting.services.field_registry")
    if fr is not None and hasattr(fr, "sync_extension_query_registry"):
        fr.sync_extension_query_registry()


def load_models(reg: ExtensionRegistry | None = None) -> None:
    """Import every extension model module so its tables register on ``Base.metadata``."""
    active = reg if reg is not None else load()
    for module_name in active.models_modules():
        importlib.import_module(module_name)
