"""Connector registry: maps an integration kind to its class and builds configured instances.

Connector modules are imported lazily so the app starts even while a connector
module is missing or broken; the integrations page reports that kind as unavailable.
"""

from __future__ import annotations

import importlib

from app.constants import SYNC_CONNECTOR_KINDS, OUTBOUND_KINDS
from app.models import Integration
from app.security import SecretBox
from app.connectors.base import Connector, ConnectorCapabilities, HttpClient

# kind -> (module path, class name). Assizio Core ships Intune; commercial connectors register via Extension.connectors.
_CLASSES: dict[str, tuple[str, str]] = {
    "intune": ("app.connectors.intune", "IntuneConnector"),
}
assert set(_CLASSES) <= set(SYNC_CONNECTOR_KINDS), "registry and constants.SYNC_CONNECTOR_KINDS disagree"
# 3.10.0 (#520 Slice 1B): connections that are not device syncs but still declare a capability manifest. They are kept
# out of _CLASSES so the device sync ("sync all", the integrations page) never runs them.
_OTHER_CLASSES: dict[str, tuple[str, str]] = {}
assert set(_OTHER_CLASSES) <= set(OUTBOUND_KINDS), "every other connection kind is an outbound kind"


def _all_classes() -> dict[str, tuple[str, str]]:
    from app.platform import extensions

    merged: dict[str, tuple[str, str]] = {}
    for spec in extensions.load().connectors():
        if not spec.outbound:
            merged[spec.kind] = (spec.module, spec.class_name)
    merged.update(_CLASSES)
    return merged


def _all_other_classes() -> dict[str, tuple[str, str]]:
    from app.platform import extensions

    merged: dict[str, tuple[str, str]] = {}
    for spec in extensions.load().connectors():
        if spec.outbound:
            merged[spec.kind] = (spec.module, spec.class_name)
    merged.update(_OTHER_CLASSES)
    return merged


# Preserve company visibility rules for retained connections after module removal.
_COMPANY_SNAPSHOTS = {
    "aws": "aws_snapshot", "okta": "directory_snapshot", "google_workspace": "directory_snapshot",
    "jamf": "endpoint_snapshot", "fleetdm": "endpoint_snapshot",
    "crowdstrike": "falcon_snapshot",
}


def snapshot_attr(kind: str) -> str:
    """Optional materialised snapshot for a device connector, declared by its extension."""
    from app.platform import extensions

    if kind in _COMPANY_SNAPSHOTS:
        return _COMPANY_SNAPSHOTS[kind]
    return next((spec.snapshot_attr for spec in extensions.load().connectors()
                 if not spec.outbound and spec.kind == kind), "")


def get_connector_class(kind: str) -> type[Connector]:
    """The Connector subclass for `kind`. ValueError for an unknown or unavailable kind."""
    classes = _all_classes()
    if kind not in classes:
        raise ValueError(f"Unknown connector kind: {kind}")
    module_name, class_name = classes[kind]
    try:
        module = importlib.import_module(module_name)
        cls = getattr(module, class_name)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"Connector '{kind}' is not available: {type(exc).__name__}") from None
    if not (isinstance(cls, type) and issubclass(cls, Connector)):
        raise ValueError(f"Connector '{kind}' is not a Connector subclass")
    return cls


def _load(kind: str, spec: tuple[str, str]) -> type[Connector]:
    module_name, class_name = spec
    try:
        cls = getattr(importlib.import_module(module_name), class_name)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"Connector '{kind}' is not available: {type(exc).__name__}") from None
    if not (isinstance(cls, type) and issubclass(cls, Connector)):
        raise ValueError(f"Connector '{kind}' is not a Connector subclass")
    return cls


def capabilities(kind: str) -> ConnectorCapabilities:
    """The manifest of any connection kind, device sync or not; an empty one for an unknown or unavailable kind."""
    spec = _all_classes().get(kind) or _all_other_classes().get(kind)
    if spec is None:
        return ConnectorCapabilities()
    try:
        return _load(kind, spec).capabilities
    except ValueError:
        return ConnectorCapabilities()


def label(kind: str) -> str:
    spec = _all_classes().get(kind) or _all_other_classes().get(kind)
    try:
        return (_load(kind, spec).label if spec else "") or kind.title()
    except ValueError:
        return kind.title()


def is_active(kind: str, settings: dict | None, enabled: bool, has_secret: bool,
              manifest: ConnectorCapabilities | None = None) -> bool:
    """Whether a connection counts as connected: a device sync must be switched on; an outbound connection (whose
    on-switch is its own settings) needs only its secret and required settings. Both need the manifest's rule."""
    manifest = manifest or capabilities(kind)
    return (enabled or kind in OUTBOUND_KINDS) and manifest.active(settings, has_secret)


def superseded_modules(connections, manifests=None) -> dict[str, str]:
    """{module key: the label of the connector that runs it} for the active connections.

    ``connections`` holds ``(kind, settings, enabled, has_secret)`` per connection. ``manifests`` maps a kind to
    ``(label, ConnectorCapabilities)`` (tests pass their own); by default each kind's class gives both. The modules
    come only from each manifest's ``supersedes_modules`` and gates, never from a vendor's name."""
    out: dict[str, str] = {}
    for kind, settings, enabled, has_secret in connections:
        if manifests is not None:
            if kind not in manifests:
                continue
            name, manifest = manifests[kind]
        else:
            name, manifest = label(kind), capabilities(kind)
        if not is_active(kind, settings, bool(enabled), bool(has_secret), manifest):
            continue
        for module in sorted(manifest.superseded(settings)):
            out.setdefault(module, name)
    return out


def available_kinds(entitled_state=None) -> dict[str, bool]:
    """{kind: importable and entitled} for the integrations page."""
    from app.platform.services import entitlements

    result = {}
    for kind in SYNC_CONNECTOR_KINDS:
        if entitled_state is not None and not entitlements.connector_allowed(entitled_state, kind):
            result[kind] = False
            continue
        try:
            get_connector_class(kind)
            result[kind] = True
        except ValueError:
            result[kind] = False
    return result


def build_connector(
    integration: Integration,
    secret_box: SecretBox | None,
    client: HttpClient | None = None,
    allow_http: bool = False,
) -> Connector:
    """A connector instance configured from the integration's settings and decrypted secrets.

    `allow_http` is the deployment switch (ALLOW_HTTP_CONNECTORS). Unless it is on, a
    connector's own "allow_http" setting is forced to "no", so an admin cannot downgrade a
    connector to plain-http Basic authentication from the web UI alone.

    Raises ValueError if the kind is unavailable, secrets exist but no ENCRYPTION_KEY is
    configured, or the stored secrets cannot be decrypted with the current key.
    """
    cls = get_connector_class(integration.kind)
    if integration.secrets_encrypted and secret_box is None:
        raise ValueError("ENCRYPTION_KEY is not set, so stored connector secrets cannot be read.")
    try:
        secrets = secret_box.decrypt(integration.secrets_encrypted) if secret_box else {}
    except RuntimeError as exc:  # SecretBox raises RuntimeError for a wrong key
        raise ValueError(str(exc)) from None
    settings = dict(integration.settings or {})
    if not allow_http and "allow_http" in settings:
        settings["allow_http"] = "no"
    if settings.get("demo_data") is True:
        # 3.11.0: a connection ``demo-data load`` made replays the demo devices (app/platform/services/demo_backend.py)
        # rather than calling the vendor with its invented credentials. Only that command writes the flag.
        from app.platform.services import demo_backend

        return demo_backend.connector(integration.kind, settings, secrets, client=client)
    return cls(settings, secrets, client=client)
