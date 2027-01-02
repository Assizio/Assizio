"""Connectors (the Integrations routes, at /integrations): configuration, test, sync and run history (admin).

Also the discovered-asset triage page for editors: accept a discovered asset
into the register or retire it.
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlencode
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from starlette.responses import Response
from sqlalchemy.orm import Session

from app import constants, hosting
from app.ids import parse_id
from app.connectors import registry, tls
from app.connectors.base import UNEXPECTED_TEST_ERROR, ConnectorError, HttpClient, retire_after_days, retire_missing, seen_within_problems
from app.connectors.display import (
    CONNECTOR_ICONS, CONNECTOR_LOGOS, CONNECTOR_TILES,
    MICROSOFT_KINDS as MICROSOFT_KINDS,
)
from app.models import CONNECTION_NAMES, Asset, Collector, Company, Integration, IntegrationRun, User, utcnow
from app.connectors.reconcile import run_is_alive
from app.deps import form_fields, form_files, form_values, get_db, user_dep
from app.security import require_csrf
from app.platform import extensions
from app.platform.services import access, audit, companies, jobs, permissions
from app.connectors.services import connections
from app.register.services import classification as classification_service
from app.connectors.services import source_presence
from app.register.services.assets import asset_snapshot
from app.platform.services.form_errors import FieldError
from app.templating import render

log = logging.getLogger("assizio.integrations")


def _collector_kinds() -> tuple[str, ...]:
    fn = extensions.load().capability("collectors.kinds")
    return fn() if callable(fn) else ()


def _envelope_fields_set(secrets) -> set[str]:
    fn = extensions.load().capability("collectors.envelope_fields_set")
    return fn(secrets) if callable(fn) else set()


def _envelope_check(posted, key_id):
    fn = extensions.load().capability("collectors.envelope_check")
    if not callable(fn):
        raise ValueError("On-site collectors are not available on this installation.")
    return fn(posted, key_id)


def _envelope_merge(merged, key, envelope):
    fn = extensions.load().capability("collectors.envelope_merge")
    if not callable(fn):
        return merged
    return fn(merged, key, envelope)


def _touch_collector(db: Session, row: Collector | None) -> None:
    fn = extensions.load().capability("collectors.touch_settings")
    if callable(fn):
        fn(db, row)


def _collector_rows(db: Session, selected):
    fn = extensions.load().capability("collectors.rows")
    return fn(db, selected) if callable(fn) else []


def _runs_on_options(db: Session, company_id, current_id):
    fn = extensions.load().capability("collectors.runs_on_options")
    return fn(db, company_id, current_id) if callable(fn) else []

router = APIRouter()

MAX_FIELD_LEN = 500
RUNS_LIMIT = 50
DISCOVERED_PER_PAGE = 100


class _ReviewSource(TypedDict):
    label: str
    noun: str
    seen: str
    grace: Callable[[dict], int]


# The "No longer in <source>" review pages (vCenter 2.4.0, Configuration Manager 2.5.0,
# Azure 2.6.0), served from one template. label is the name used in the wording, noun the
# singular word for the thing, seen the opening of the last-seen column header and grace the
# connector's grace-period reader.
REVIEW_SOURCES: dict[str, _ReviewSource] = {
    "vcenter": {"label": "vCenter", "noun": "machine", "seen": "Last seen by",
                "grace": lambda settings: source_presence.grace_days_for("vcenter", settings)},
    "configmgr": {"label": "Configuration Manager", "noun": "device", "seen": "Last reported by",
                  "grace": lambda settings: source_presence.grace_days_for("configmgr", settings)},
    "azure": {"label": "Azure", "noun": "machine", "seen": "Last reported by",
              "grace": lambda settings: source_presence.grace_days_for("azure", settings)},
}


def _get_kind_or_404(kind: str, request: Request | None = None, *, write: bool = False):
    """The connector class for `kind`, or 404/403 for an unknown or unentitled kind."""
    if request is not None:
        from app.platform.services import entitlements

        state = entitlements.current(request)
        if not entitlements.connector_allowed(state, kind, write=write):
            req = entitlements.connector_entitlement(kind)
            label = entitlements.MODULE_LABELS.get(req, "This module")
            if write and entitlements.connector_allowed(state, kind, write=False):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"{label} is in read-only mode because the licence has expired.",
                )
            code = status.HTTP_403_FORBIDDEN if write else status.HTTP_404_NOT_FOUND
            raise HTTPException(status_code=code, detail=f"{label} is not enabled on this installation.")
    try:
        return registry.get_connector_class(kind)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown connector")


def _secret_state(cls, integration: Integration | None, secret_box):
    """Which secret keys are stored, without ever returning a secret value.

    Returns ({key: True}, error_message_or_None).
    """
    if integration is None or not integration.secrets_encrypted:
        return {}, None
    if secret_box is None:
        return {spec.key: True for spec in cls.fields if spec.secret}, (
            "Stored connector secrets cannot be read because ENCRYPTION_KEY is not set."
        )
    try:
        stored = secret_box.decrypt(integration.secrets_encrypted)
        return {key: True for key in stored}, None
    except Exception:  # noqa: BLE001 - decryption failure is an error state, not a crash
        return {}, "Stored connector secrets cannot be decrypted with the current ENCRYPTION_KEY."


def _certificate_lines(cls, integration: Integration | None) -> list[str]:
    """One described line per certificate stored for this connector (2.5.0).

    From the saved settings only, never from submitted form values, so a pasted value cannot
    be presented back as if it were already stored."""
    if integration is None or not any(spec.key == "ca_certificate" for spec in cls.fields):
        return []
    return tls.describe((integration.settings or {}).get("ca_certificate") or "")


def _urls(kind: str, integration: Integration | None, mode: str) -> tuple[str, str | None]:
    """Where a connection's form posts, and the base of its test, toggle, sync and runs addresses (2.47.0).

    ``kind``: the per-kind routes, which act on the first connection of the kind. ``connection``: /integrations/c/{id}.
    ``new``: /integrations/new/{kind}, a further connection that does not exist yet (no sections under it)."""
    if mode == "kind":
        return f"/integrations/{kind}", f"/integrations/{kind}"
    if integration is None:
        return f"/integrations/new/{kind}", None
    return f"/integrations/c/{integration.id}", f"/integrations/c/{integration.id}"


def _company_number(value: object) -> int | None:
    text = str(value if value is not None else "").strip()
    return parse_id(text)


PLAIN_HTTP_OFF = ("Plain http is switched off for this register, so this connection would fail. Use an https "
                  "address, or run the connection on a collector that allows plain http.")


def _plain_http_allowed(request: Request) -> bool:
    """#154: whether a connection that runs on this register may use plain http: the server's ALLOW_HTTP_CONNECTORS
    switch, never in hosted mode (app/hosting.py)."""
    return bool(request.app.state.settings.allow_http_connectors) and not hosting.hosted()


def _connection_evidence(request: Request, db: Session, kind: str, integration: Integration | None) -> dict:
    """Secondary evidence uses the same live actor and saved connection as the form."""
    sources = {
        "aws": ("connectors.aws_iam_summary",
                "Read EC2 instances and optional IAM roles, users and access key ages for one AWS account."),
        "jamf": ("connectors.endpoint_summary",
                 "Read Mac hardware, macOS versions, FileVault status and applications from Jamf Pro."),
        "fleetdm": ("connectors.endpoint_summary",
                    "Read hardware, disk encryption and software on Macs and Linux devices in Fleet."),
        "crowdstrike": ("connectors.falcon_summary",
                        "Read device inventory, sensor contact and prevention policy status for one Falcon customer."),
        "okta": ("connectors.directory_summary",
                 "Read accounts, group memberships and application access from one Okta organisation."),
        "google_workspace": ("connectors.directory_summary",
                             "Read accounts, groups, administrator roles and OAuth access from one Google customer."),
    }
    if kind not in sources:
        return {}
    capability, purpose = sources[kind]
    page = parse_id(request.query_params.get("page", "1"))
    if not page or page > 1_000_000 or len(request.query_params.getlist("page")) > 1:
        raise HTTPException(400, "Choose one valid page.")
    reader = extensions.load().capability(capability)
    if not reader:
        raise HTTPException(404, "Connection evidence unavailable.")
    try:
        summary = reader(db, request.state.user, integration.id, page=page) if integration else None
    except PermissionError:
        raise HTTPException(403, "Connection evidence unavailable.") from None
    status = (db.query(IntegrationRun.status).filter_by(integration_id=integration.id)
              .order_by(IntegrationRun.id.desc()).limit(1).scalar()) if integration else None
    return dict(latest_run_status=status,
                source_purpose=purpose,
                evidence_page=page, source_summary=summary)


def _form_context(request: Request, db: Session, kind: str, cls, integration: Integration | None, *, mode: str,
                  values: dict[str, str], errors: list, name: str, company_id: object,
                  runs_value: str = "") -> dict:
    on_collector = kind in _collector_kinds()
    saved = db.get(Collector, integration.collector_id) if integration is not None and integration.collector_id \
        else None
    # 2.55.0 (design calls 10 to 12): a connection on a collector shows its passwords as encrypted fields; a new one
    # has no id to bind them to, so it says to save first; a connection on this register keeps the plain fields.
    has_collectors = on_collector and (hosting.hosted() or db.query(Collector.id).filter(
        Collector.status == "active", Collector.company_id == _company_number(company_id)).first() is not None)
    if on_collector and integration is None and has_collectors:
        # Review fix: with no active collector the only choice is this register, so the plain fields stay.
        secrets_mode = "later"
    elif saved is not None:
        secrets_mode = "collector" if saved.public_key else "waiting"
    else:
        secrets_mode = "register"
    if secrets_mode == "register":
        secret_state, decrypt_error = _secret_state(cls, integration, request.app.state.secret_box)
    else:
        secret_state = {spec.key: spec.key in _envelope_fields_set(integration.collector_secrets)
                        for spec in cls.fields if spec.secret} if integration is not None else {}
        decrypt_error = None
    if decrypt_error:
        errors = [decrypt_error, *errors]
    action, base = _urls(kind, integration, mode)
    actor = request.state.user
    can_choose = actor.is_owner and not registry.snapshot_attr(kind)
    first = companies.first_company(db) if can_choose else db.get(Company, actor.company_id)
    return {
        "kind": kind,
        "label": cls.label or kind,
        "integration": integration,
        "fields": list(cls.fields),
        "field_ids": {**{spec.key: f"field-{spec.key}" for spec in cls.fields},
                      "name": "field-name", "company_id": "field-company_id", "collector_id": "field-collector_id"},
        "values": values,
        "secret_state": secret_state,
        "errors": errors,
        "certificates": _certificate_lines(cls, integration),
        "form_action": action,
        "base": base,
        "connection_name": name,
        "company_value": "" if company_id is None else str(company_id),
        "companies": companies.all_companies(db) if can_choose else [first],
        "show_company": can_choose and companies.several(db),
        "first_company_id": first.id if first is not None else "",
        # 2.55.0: the Runs on choice (collector kinds only) and the encrypted password fields.
        "runs_on": on_collector,
        "hosted": hosting.hosted(),
        "plain_http_allowed": _plain_http_allowed(request),  # #154
        "runs_value": runs_value,
        "runs_options": _runs_on_options(db, _company_number(company_id), integration.collector_id
                                         if integration is not None else None) if on_collector else [],
        "secrets_mode": secrets_mode,
        "collector": saved,
        "collector_key": saved.public_key if saved is not None else None,
        "collector_kid": saved.key_id if saved is not None else None,
        # 3.13.0 (#185): what the last daily observation of this Defender connection found or why it could not run.
        "observed_run": _observed_run(db, kind, integration),
        **_connection_evidence(request, db, kind, integration),
    }


def _observed_run(db: Session, kind: str, integration: Integration | None) -> dict | None:
    if kind != "defender" or integration is None:
        return None
    fn = extensions.load().capability("observed.last_runs")
    return fn(db).get(str(integration.id)) if callable(fn) else None


def _duration(started, finished) -> str:
    if finished is None:
        return ""
    seconds = max(0, int((finished - started).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


def _safe_next(raw: str | None) -> str:
    """Only /discovered, /reports/software (1.7.0) or /assets/<digits> may be a redirect target."""
    value = (raw or "").strip()
    if value in ("/discovered", "/reports/software"):
        return value
    if re.fullmatch(r"/assets/\d+", value):
        return value
    return "/discovered"


# ------------------------------------------------------------------ admin


# What each connector brings in: the same words as the table on the connectors help page.
CONNECTOR_BRINGS = {
    "defender": "Onboarded devices, operating system, IP addresses, installed software",
    "intune": "Managed devices, serial number, model, primary user",
    "tenable": "Scanned assets, including network devices without an agent, vulnerability counts and individual CVEs",
    "snow": "Computers and optional installed applications from Snow",
    "vcenter": "Virtual machines with power state, processors and memory, and the ESXi hosts they run on",
    "configmgr": ("Devices with the Configuration Manager client, including servers Intune does not manage, "
                  "with client version, activity and serial number"),
    "azure": ("Virtual machines and Arc-enabled servers from the organisation's Azure subscriptions, with size, "
              "power state, location and tags"),
    "crowdstrike": "Device inventory, sensor contact and prevention policy status",
    "jamf": "Mac hardware, macOS versions, FileVault status and installed applications",
    "fleetdm": "Mac and Linux hardware, operating systems, disk encryption and installed software",
    "okta": "Accounts, direct group memberships, app access and signing key dates",
    "google_workspace": "Accounts, direct group memberships and administrator roles",
    "aws": "EC2 instances in selected AWS regions, with size, power state and network addresses",
}


def _require_snapshot_admin(db: Session, user: User, kind: str) -> None:
    if registry.snapshot_attr(kind) and (user.role != "admin" or access.is_limited(db, user)):
        raise HTTPException(403, "An unrestricted company administrator is required.")


def _first_visible(db: Session, user: User, kind: str) -> Integration | None:
    _require_snapshot_admin(db, user, kind)
    query = db.query(Integration).filter_by(kind=kind)
    if not user.is_owner or registry.snapshot_attr(kind):
        query = query.filter_by(company_id=user.company_id)
    return query.order_by(Integration.id).first()


UNAVAILABLE = "This connection is unavailable. Open Settings and choose Connectors to see available connections."


def _connection_or_404(db: Session, user: User, integration_id: int) -> Integration:
    ident = parse_id(integration_id)
    integration = db.get(Integration, ident) if ident else None
    if integration is None or (integration.company_id != user.company_id
                               and (not user.is_owner or registry.snapshot_attr(integration.kind))):
        raise HTTPException(status_code=404, detail=UNAVAILABLE)
    _require_snapshot_admin(db, user, integration.kind)
    return integration


def _status(integration: Integration) -> tuple[str, str]:
    """The text and badge for a connection's enabled state."""
    if integration.enabled:
        return "Enabled", "ok"
    return "Disabled", "muted"


def _suggested_name(db: Session, kind: str) -> str:
    """The name a new connection of ``kind`` gets: the model's default rule (Intune, then Intune 2, and so on)."""
    base = CONNECTION_NAMES.get(kind, kind.title())
    taken = {key for (key,) in db.query(Integration.name_key).all()}
    name, number = base, 2
    while name.lower() in taken:
        name, number = f"{base} {number}", number + 1
    return name


@router.get("/integrations")
def integrations_list(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("admin"))) -> Response:
    """One entry per connector kind, with every connection of that kind under it (2.47.0): name, company when
    there are several, status, last run and its own links."""
    from starlette.datastructures import QueryParams

    from app.connectors.services import integration_list

    # #628: the page has no list ribbon, so a saved personal default view must not hide connections unseen ("all").
    from app.platform.services import entitlements

    entitled_state = entitlements.current(request)
    params = QueryParams(request.query_params.multi_items() + [("all", "1")])
    availability = registry.available_kinds(entitled_state)
    page_rows, listing, configured, selected = integration_list.listing(db, user, params, availability)
    company_names = dict(db.query(Company.id, Company.name).filter(
        Company.id.in_({row.company_id for row in page_rows})).all())
    collector_names = {(c.id, c.company_id): c.name for c in db.query(
        Collector.id, Collector.company_id, Collector.name).filter(
            Collector.id.in_({row.collector_id for row in page_rows if row.collector_id is not None}))}
    cards = []
    for kind in constants.SYNC_CONNECTOR_KINDS:
        if not entitlements.connector_allowed(entitled_state, kind):
            continue
        label = kind
        if availability.get(kind):
            label = registry.get_connector_class(kind).label or kind
        rows = [row for row in page_rows if row.kind == kind]
        multi_kind = len(connections.of_kind(db, kind)) > 1
        conn_items = []
        for row in rows:
            missing = None
            missing_label = None
            missing_href = None
            if kind in REVIEW_SOURCES and row.company_id == user.company_id:
                grace = REVIEW_SOURCES[kind]["grace"](row.settings or {})
                absent, _ = source_presence.missing_query(db, kind, grace, utcnow(), _scope(db, kind, row))
                missing = absent.filter(Asset.company_id == user.company_id).order_by(None).count()
                missing_label = f"No longer in {REVIEW_SOURCES[kind]['label']}"
                missing_href = (
                    f"/integrations/{kind}/missing?integration_id={row.id}"
                    if multi_kind
                    else f"/integrations/{kind}/missing"
                )
            conn_items.append({
                "row": row,
                "company": company_names.get(row.company_id),
                "status": _status(row)[0],
                "badge": _status(row)[1],
                "collector": collector_names.get((row.collector_id, row.company_id)),
                "missing": missing,
                "missing_label": missing_label,
                "missing_href": missing_href,
            })
        cards.append({
            "kind": kind,
            "label": label,
            "tile": CONNECTOR_TILES.get(kind, kind[:2].upper()),
            "logo": CONNECTOR_LOGOS.get(kind),
            "icon": CONNECTOR_ICONS.get(kind),
            "brings": CONNECTOR_BRINGS.get(kind, ""),
            "on": any(row.enabled for row in rows), "configured": kind in configured,
            "available": availability.get(kind, False),
            "writable": entitlements.connector_allowed(entitled_state, kind, write=True),
            "connections": conn_items,
        })
    keep = [(k, v) for k, v in request.query_params.multi_items() if k not in ("review", "page")]
    base = "/integrations" + ("?" + urlencode(keep) if keep else "")
    filter_links = {"all": base, "due": base + ("&" if keep else "?") + "review=due"}
    # Another connection of a kind that is already set up, and each kind still to set up, from the header's menu.
    add_more = [card for card in cards if card["available"] and card["writable"] and card["configured"]]
    add_new = [card for card in cards if card["available"] and card["writable"] and not card["configured"]]
    from app.platform.services import editions_catalog

    show_collectors = entitled_state.can_read(entitlements.INTELLIGENCE)
    addon_groups = editions_catalog.unentitled_connector_groups(entitled_state)
    addon_heading, addon_sub = editions_catalog.addon_section_copy(addon_groups)
    return render(request, "integrations.html", nav="integrations", cards=cards, filter_links=filter_links,
                  add_more=add_more, add_new=add_new,
                  show_company="company" in listing["labels"], **listing,
                  collectors=_collector_rows(db, selected) if show_collectors else [],
                  addon_groups=addon_groups, addon_heading=addon_heading, addon_sub=addon_sub)


SYNC_PAGE = "/connections/sync"


@router.get(SYNC_PAGE)
def connection_syncs(request: Request, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("admin"))) -> Response:
    """#276 (3.1.0): every connection with its last run and a Sync button, without the settings. For Admins and a
    custom role given "run connectors and imports" (app/platform/services/permissions.py); nothing here shows a setting."""
    from app.platform.services import entitlements

    entitled_state = entitlements.current(request)
    availability = registry.available_kinds(entitled_state)
    collector_names = {row.id: row.name for row in db.query(Collector).filter_by(company_id=user.company_id)}
    rows = []
    for kind in constants.SYNC_CONNECTOR_KINDS:
        if not entitlements.connector_allowed(entitled_state, kind):
            continue
        if registry.snapshot_attr(kind) and (user.role != "admin" or access.current(db) is not None):
            continue
        label = (registry.get_connector_class(kind).label or kind) if availability.get(kind) else kind
        for row in connections.of_kind(db, kind):
            if row.company_id != user.company_id:
                continue
            status, badge = _status(row)
            rows.append({"row": row, "label": label, "status": status, "badge": badge,
                         "collector": collector_names.get(row.collector_id) if row.collector_id else None})
    return render(request, "connection_syncs.html", nav="connector_sync", rows=rows)


def _scope(db: Session, kind: str, integration: Integration) -> int | None:
    """The connection a review list is about: its own id when the kind has several connections, so one connection's
    sync never finds another's machines missing; None for the usual single connection (records from before 2.47.0 carry
    no connection)."""
    return integration.id if len(connections.of_kind(db, kind)) > 1 else None


def _missing_page(request: Request, db: Session, user: User, kind: str) -> Response:
    """Render the shared source_missing.html for one review source (REVIEW_SOURCES).

    Accepts optional ``?integration_id=<id>`` so multi-instance connections of the same kind each have
    their own missing-devices review view; defaults to the first visible connection of ``kind``."""
    _get_kind_or_404(kind, request)
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your account cannot view assets.")
    source = REVIEW_SOURCES[kind]
    raw_iid = (request.query_params.get("integration_id") or "").strip()
    integration: Integration | None = None
    if raw_iid:
        ident = parse_id(raw_iid)
        cand = db.get(Integration, ident) if ident else None
        if cand is not None and cand.kind == kind and cand.company_id == user.company_id:
            integration = cand
    else:
        integration = (
            db.query(Integration)
            .filter_by(kind=kind, company_id=user.company_id)
            .order_by(Integration.id)
            .first()
        )
    if integration is None or integration.company_id != user.company_id:
        return render(request, "source_missing.html", nav=f"missing_{kind}",
                      kind=kind, integration=None, grace=None, rows=[], last_sync=None,
                      retire={"on": False, "after": None, "plan": {}},
                      label=source["label"], noun=source["noun"], seen=source["seen"])
    settings = integration.settings or {}
    grace = source["grace"](settings)
    scope = _scope(db, kind, integration)
    from app.connectors.services import integration_list

    rows, listing = integration_list.missing(db, user, request.query_params, kind, grace, scope, settings)
    # 2.21.0: when retiring is on, each row says when it will be retired or why it is kept.
    after_days = retire_after_days(settings)
    retire: dict[str, Any] = {"on": retire_missing(settings), "after": after_days, "plan": {}}
    if retire["on"]:
        retire["plan"] = source_presence.retire_plan(db, kind, rows, grace, after_days, integration_id=scope)
    return render(request, "source_missing.html", nav=f"missing_{kind}",
                  kind=kind, integration=integration, grace=grace, rows=rows, retire=retire, **listing,
                  last_sync=source_presence.last_successful_sync(db, kind, integration_id=scope),
                  label=source["label"], noun=source["noun"], seen=source["seen"])


@router.get("/integrations/vcenter/missing")
def vcenter_missing(request: Request, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("editor"))) -> Response:
    """Active assets that the last successful vCenter sync did not report (2.4.0).

    Deliberately a fixed three-segment path so it cannot shadow /integrations/{kind};
    declared before it anyway."""
    return _missing_page(request, db, user, "vcenter")


@router.get("/integrations/configmgr/missing")
def configmgr_missing(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("editor"))) -> Response:
    """Active assets that the last successful Configuration Manager sync did not report (2.5.0).

    Fixed three-segment path, declared before /integrations/{kind}, like the vCenter page."""
    return _missing_page(request, db, user, "configmgr")


@router.get("/integrations/azure/missing")
def azure_missing(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("editor"))) -> Response:
    """Active assets that the last successful Azure sync did not report (2.6.0).

    Fixed three-segment path, declared before /integrations/{kind}, like the other pages."""
    return _missing_page(request, db, user, "azure")


def _form_page(request: Request, db: Session, kind: str, cls, integration: Integration | None,
               mode: str) -> Response:
    """The configuration form for one connection (or for a connection not made yet, mode ``new``)."""
    _require_snapshot_admin(db, request.state.user, kind)
    values: dict[str, str] = {}
    if integration is not None:
        values = {spec.key: (integration.settings or {}).get(spec.key) or ""
                  for spec in cls.fields if not spec.secret}
    name = integration.name if integration is not None else _suggested_name(db, kind)
    company_id = integration.company_id if integration is not None else request.state.user.company_id
    runs_value = str(integration.collector_id) if integration is not None and integration.collector_id else ""
    return render(request, "integration_form.html", nav="integrations",
                  **_form_context(request, db, kind, cls, integration, mode=mode, values=values, errors=[],
                                  name=name, company_id=company_id, runs_value=runs_value))


@router.get("/integrations/{kind}")
def integration_form_page(request: Request, kind: str, db: Session = Depends(get_db),
                          user: User = Depends(user_dep("admin"))) -> Response:
    """The configuration form of the kind's first connection (built from the connector's field list)."""
    cls = _get_kind_or_404(kind, request)
    return _form_page(request, db, kind, cls, _first_visible(db, user, kind), "kind")


@router.get("/integrations/new/{kind}")
def new_connection_page(request: Request, kind: str, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin"))) -> Response:
    """The form for a further connection of ``kind`` (2.47.0); saved by POST to the same address."""
    cls = _get_kind_or_404(kind, request, write=True)
    return _form_page(request, db, kind, cls, None, "new")


@router.get("/integrations/c/{integration_id}")
def connection_form_page(request: Request, integration_id: int, db: Session = Depends(get_db),
                         user: User = Depends(user_dep("admin"))) -> Response:
    """The configuration form of one connection (2.47.0)."""
    integration = _connection_or_404(db, user, integration_id)
    cls = _get_kind_or_404(integration.kind, request)
    return _form_page(request, db, integration.kind, cls, integration, "connection")


def _again(request: Request, db: Session, kind: str, cls, integration: Integration | None, mode: str,
           form: dict[str, str], errors: list) -> Response:
    """The form again with its errors; nothing has been written. The name and company are the submitted ones."""
    if _guards_public_fields(kind) and integration is not None and integration.secrets_encrypted:
        # Earlier field validation may have failed before the stored credentials
        # were checked. Never echo a password pasted into a public input.
        try:
            saved = dict(request.app.state.secret_box.decrypt(integration.secrets_encrypted))
        except Exception:  # noqa: BLE001 - unreadable values cannot safely be compared
            form = {}
        else:
            errors.extend(_protect_public_fields(cls, form, saved))
    if "name" in form:
        name = form["name"]
    else:
        name = integration.name if integration is not None else _suggested_name(db, kind)
    if "company_id" in form:
        company_id: object = form["company_id"]
    else:
        company_id = integration.company_id if integration is not None else request.state.user.company_id
    values = {spec.key: str(form.get(spec.key, "")) for spec in cls.fields if not spec.secret}
    if "collector_id" in form:
        runs_value = str(form["collector_id"]).strip()
    else:
        runs_value = str(integration.collector_id) if integration is not None and integration.collector_id else ""
    return render(request, "integration_form.html", status_code=200, nav="integrations",
                  **_form_context(request, db, kind, cls, integration, mode=mode, values=values, errors=errors,
                                  name=name, company_id=company_id, runs_value=runs_value))


def _guards_public_fields(kind: str) -> bool:
    return kind in ("defender", "tenable") or bool(registry.snapshot_attr(kind))


def _protect_public_fields(cls, form: dict[str, str], credentials: dict[str, str]) -> list[FieldError]:
    """Clear accidental pastes before a public connection field can enter HTML or the audit log."""
    from app.platform.services.secret_detection import CREDENTIAL_ASSIGNMENT, looks_secret_value

    errors = []
    secrets = [value.casefold() for value in credentials.values() if isinstance(value, str) and len(value) >= 8]
    # Client ID, for example, is public on Defender but secret on Falcon and Jamf.
    for key in ("name", *(spec.key for spec in cls.fields if not spec.secret)):
        value = form.get(key, "")
        if value and (CREDENTIAL_ASSIGNMENT.search(value) or looks_secret_value(value)
                      or any(secret in value.casefold() for secret in secrets)):
            form[key] = ""
            errors.append(FieldError("Keep credentials in the password fields.", key))
    return errors


def _lower_first(label: str) -> str:
    """A field label inside a sentence: "Password" becomes "password", "API user password" stays as it is."""
    return label[:1].lower() + label[1:] if label[1:2].islower() else label


def _name_field(message: str) -> str:
    """The form field a connection's name or company error is about."""
    return "company_id" if "company" in message.lower() else "name"


@dataclass
class _RunsOn:
    """What the Runs on choice of a connection of a collector kind comes to (2.55.0, design call 12)."""
    applies: bool
    collector: Collector | None  # the collector that runs the connection after the save; None: this register
    moved: bool
    errors: list


def _runs_on(db: Session, kind: str, integration: Integration | None, form: dict[str, str]) -> _RunsOn:
    """Check the Runs on choice against the connection's company and the hosted rule. Writes nothing.

    A form without the choice (a bare settings post) keeps the connection's current collector. A hosted register
    refuses "This register", and a collector of another company or one that is not active (unless it is the current
    one) is refused too."""
    if kind not in _collector_kinds():
        return _RunsOn(False, None, False, [])
    current_id = integration.collector_id if integration is not None else None
    raw = str(form["collector_id"]).strip() if "collector_id" in form else str(current_id or "")
    company_id = _company_number(form["company_id"] if "company_id" in form
                                 else (integration.company_id if integration is not None
                                       else companies.first_company(db).id))
    errors: list = []
    chosen: Collector | None = None
    if raw:
        chosen = db.get(Collector, int(raw)) if raw.isdigit() and len(raw) <= 9 else None
        if chosen is None:
            errors.append(FieldError("Choose a collector from the list.", "collector_id"))
        elif company_id is not None and chosen.company_id != company_id:
            errors.append(FieldError("That collector belongs to another company. Choose one of this company's "
                                     "collectors.", "collector_id"))
        elif chosen.id != current_id and chosen.status == "revoked":
            errors.append(FieldError(f"{chosen.name} is revoked, so it cannot run a connection. Choose another.",
                                     "collector_id"))
        elif chosen.id != current_id and chosen.status != "active":
            errors.append(FieldError(f"{chosen.name} has not registered yet. Register it first, or choose another.",
                                     "collector_id"))
    elif hosting.hosted():
        errors.append(FieldError("This register cannot reach systems inside your network, so a connection on a "
                                 "hosted register runs on a collector. Choose one.", "collector_id"))
    moved = (chosen.id if chosen is not None else None) != current_id
    return _RunsOn(True, chosen if not errors else None, moved, errors)


def _save(request: Request, db: Session, user: User, kind: str, integration: Integration | None,
          form: dict[str, str], mode: str) -> Response:
    """Save one connection: its name and company (2.47.0), its Runs on collector (2.55.0) and its settings and
    secrets. Shared by the per-kind routes (``mode`` kind: the first connection, created when there is none),
    /integrations/c/{id} (connection) and /integrations/new/{kind} (new).

    A form with no name and no company (a bare settings post) leaves both as they are, and a connection made that way
    takes the default name and the administrator's company. Every check runs before anything is written; the name and company
    are written only after the settings and secrets have passed.

    A connection on a collector never reads or stores a plain password (design call 11): a posted one is ignored, and
    its encrypted envelopes are checked against the collector's key and merged field by field."""
    cls = _get_kind_or_404(kind, request, write=True)
    _require_snapshot_admin(db, user, kind)
    if not user.is_owner or registry.snapshot_attr(kind):
        if "company_id" in form and parse_id(form["company_id"]) != user.company_id:
            raise HTTPException(403, "Choose your own company.")
        form = dict(form, company_id=str(user.company_id))
    if integration is not None and registry.snapshot_attr(kind):
        locked = (db.query(Integration).filter_by(id=integration.id, company_id=user.company_id, kind=kind)
                  .with_for_update().populate_existing().one_or_none())
        if locked is None:
            raise HTTPException(404, detail=UNAVAILABLE)
        integration = locked
    errors: list = []
    new_settings: dict[str, str | None] = {}
    secret_inputs: dict[str, str] = {}
    cleared: set[str] = set()
    runs = _runs_on(db, kind, integration, form)
    errors.extend(runs.errors)
    on_collector = runs.applies and runs.collector is not None
    ignored_plain = False
    envelope_sets: dict[str, dict] = {}
    envelope_clears: set[str] = set()

    for spec in cls.fields:
        if spec.secret and on_collector:
            posted_plain = str(form.get(spec.key, ""))
            ignored_plain = ignored_plain or bool(posted_plain if spec.preserve_whitespace else posted_plain.strip())
            continue
        raw = str(form.get(spec.key, ""))
        if not spec.preserve_whitespace:
            raw = raw.strip()
        if spec.multiline:
            raw = raw.replace("\r\n", "\n").replace("\r", "\n")
        limit = spec.max_length or MAX_FIELD_LEN
        if len(raw) > limit:
            errors.append(FieldError(f"{spec.label} must be at most {limit} characters.", spec.key))
        if spec.secret:
            if str(form.get(f"clear_{spec.key}", "")).strip():
                cleared.add(spec.key)
            secret_inputs[spec.key] = raw
        else:
            if spec.required and not raw:
                errors.append(FieldError(f"{spec.label} is required.", spec.key))
            elif spec.choices and raw and raw not in spec.choices:
                errors.append(FieldError(f"{spec.label} must be one of: {', '.join(spec.choices)}.", spec.key))
            new_settings[spec.key] = raw or None

    if runs.applies and runs.collector is not None and integration is not None:
        for spec in cls.fields:
            if not spec.secret:
                continue
            if str(form.get(f"clear_{spec.key}", "")).strip():
                envelope_clears.add(spec.key)
            posted = str(form.get(f"collector_secret__{spec.key}", "")).strip()
            if not posted:
                continue
            if len(posted) > 20_000:
                errors.append(FieldError(f"{spec.label}: the encrypted password is too long.", spec.key))
                continue
            try:
                envelope_sets[spec.key] = _envelope_check(posted, runs.collector.key_id)
            except ValueError as exc:  # fixed sentences that never echo the value
                errors.append(FieldError(f"{spec.label}: {exc}", spec.key))

    for spec in cls.fields:
        if spec.secret and spec.key in cleared and secret_inputs.get(spec.key):
            errors.append(FieldError(f"{spec.label}: either tick Clear or enter a new value, not both.", spec.key))
    if _guards_public_fields(kind):
        errors.extend(_protect_public_fields(cls, form, secret_inputs))
    if not errors:
        errors.extend(seen_within_problems(new_settings))  # every connector's "seen" period (2.7.0)
    if not errors and not on_collector and new_settings.get("allow_http") == "yes" \
            and not _plain_http_allowed(request):
        # #154: the server would force the setting off (registry.build_connector), so the connection would only fail
        # at Test or sync. Say so now. A collector decides for itself, so a connection on one keeps the choice.
        errors.append(FieldError(PLAIN_HTTP_OFF, "allow_http"))
    if not errors and kind in ("okta", "google_workspace") and integration is not None:
        tenant_key = "org_id" if kind == "okta" else "customer_id"
        evidence = _connection_evidence(request, db, kind, integration)["source_summary"]
        if evidence and new_settings.get(tenant_key) != evidence.tenant_id:
            errors.append(FieldError("Add a separate connection for another directory.", tenant_key))
    if not errors and kind == "aws" and integration is not None:
        evidence = _connection_evidence(request, db, kind, integration)["source_summary"]
        if evidence:
            if new_settings.get("account_id") and new_settings["account_id"] != evidence.account_id:
                errors.append(FieldError("Add a separate connection for another AWS account.", "account_id"))
            new_settings["account_id"] = evidence.account_id
    if not errors:
        errors.extend(cls.validate_settings(dict(new_settings)))  # the connector's own checks (2.4.0)
    falcon_changes = []
    if not errors and kind == "crowdstrike":
        new_settings["cid"] = str(new_settings["cid"]).lower()
        if integration is not None:
            # Keep the region and customer tied to the first inventory even when disabled.
            saved = integration.settings or {}
            falcon_changes = [key for key in ("cid", "region") if str(saved.get(key)).lower() != new_settings[key]]
            if falcon_changes and (integration.first_synced_at is not None
                                   or _connection_evidence(request, db, kind, integration)["source_summary"] is not None):
                errors.append(FieldError("Add a separate connection for another Falcon customer or region.",
                                         falcon_changes[0]))
    if not errors and kind in ("jamf", "fleetdm") and integration is not None:
        # Under the connection lock, keep the origin pinned even while the connection is disabled.
        if connections.target_changed(integration.settings, new_settings):
            evidence = _connection_evidence(request, db, kind, integration)["source_summary"]
            if (evidence is not None and connections.target_changed({"base_url": evidence.origin}, new_settings)
                    or evidence is None and integration.first_synced_at is not None):
                errors.append(FieldError("Add a separate connection for another tenant.", "base_url"))
    if not errors and "ca_certificate" in new_settings and new_settings["ca_certificate"]:
        from app.connectors.tls import normalise_ca_pem

        new_settings["ca_certificate"] = normalise_ca_pem(new_settings["ca_certificate"])  # store parsed certificates only

    if errors:
        return _again(request, db, kind, cls, integration, mode, form, errors)

    secret_box = request.app.state.secret_box
    secrets_being_set = {k: v for k, v in secret_inputs.items() if v and k not in cleared}
    if secrets_being_set and secret_box is None:
        return _again(request, db, kind, cls, integration, mode, form,
                      ["ENCRYPTION_KEY is not set, so secrets cannot be saved."])

    old_collector = db.get(Collector, integration.collector_id) \
        if integration is not None and integration.collector_id else None
    old_envelopes = _envelope_fields_set(integration.collector_secrets) if integration is not None else set()
    # Passwords this register held for a connection that moves to a collector are removed with the move.
    register_keys: set[str] = set()
    if on_collector and integration is not None and integration.secrets_encrypted:
        try:
            register_keys = set(secret_box.decrypt(integration.secrets_encrypted))
        except Exception:  # noqa: BLE001 - unreadable: every secret field counts as held
            register_keys = {spec.key for spec in cls.fields if spec.secret}

    if integration is not None and integration.secrets_encrypted and not on_collector:
        if secret_box is None:
            return _again(request, db, kind, cls, integration, mode, form,
                          ["ENCRYPTION_KEY is not set, so stored connector secrets cannot be read."])
        undecryptable = False
        try:
            stored_secrets = dict(secret_box.decrypt(integration.secrets_encrypted))
        except Exception:  # noqa: BLE001
            # Key rotation recovery: a fresh set of secrets replaces the undecryptable
            # blob, but only when every secret is supplied or cleared (so a partial
            # save cannot silently drop the secrets the admin cannot show).
            secret_keys = [spec.key for spec in cls.fields if spec.secret]
            if not all(key in cleared or secret_inputs.get(key) for key in secret_keys):
                return _again(request, db, kind, cls, integration, mode, form,
                              ["Stored connector secrets cannot be decrypted with the current ENCRYPTION_KEY. "
                               "Enter every secret again, or clear them all, to replace them."])
            stored_secrets = {}
            undecryptable = True
    else:
        stored_secrets = {}
        undecryptable = False

    if _guards_public_fields(kind) and stored_secrets:
        errors.extend(_protect_public_fields(cls, form, stored_secrets))
        if errors:
            return _again(request, db, kind, cls, integration, mode, form, errors)

    previous_secret_keys = set(stored_secrets)
    old_settings = dict(integration.settings or {}) if integration is not None else {}
    moved_targets = connections.changed_targets(old_settings, new_settings) if integration is not None else []
    moved_targets.extend(falcon_changes)

    if integration is not None and kind in ("okta", "google_workspace"):
        for key in ("org_id", "customer_id", "auth_mode"):
            if (old_settings.get(key) or "") != (new_settings.get(key) or ""):
                moved_targets.append(key)

    # #484 (CONN-001): a password this register holds was given for one address and the server trusted there. A save
    # that changes either keeps no stored password: each one must be typed again (or cleared) in the same save, or
    # the save is refused and nothing changes, so stored credentials can never be sent to another server.
    if moved_targets and not on_collector:
        retype = [spec for spec in cls.fields if spec.secret and spec.key in previous_secret_keys
                  and spec.key not in secrets_being_set and spec.key not in cleared]
        if retype:
            what = connections.target_words(moved_targets)
            return _again(request, db, kind, cls, integration, mode, form, [
                FieldError(f"The {what} changed, so enter the {_lower_first(spec.label)} again, or tick Clear.",
                           spec.key) for spec in retype])

    stored_secrets.update(secrets_being_set)
    for key in cleared:
        stored_secrets.pop(key, None)

    if registry.snapshot_attr(kind) and (integration is None or stored_secrets):
        # A partially populated encrypted blob would otherwise look configured to the scheduler.
        # Existing credentials can be replaced individually, or cleared together.
        errors.extend(FieldError(f"Enter the {_lower_first(spec.label)}.", spec.key)
                      for spec in cls.fields if spec.secret and spec.required and not stored_secrets.get(spec.key))
        if not errors and kind == "aws":
            temporary = stored_secrets["access_key_id"].startswith("ASIA")
            if temporary != bool(stored_secrets.get("session_token")):
                errors.append(FieldError("Enter the session token for temporary credentials." if temporary else
                                         "Clear the session token when using a long-term access key.", "session_token"))
        if errors:
            return _again(request, db, kind, cls, integration, mode, form, errors)

    created = integration is None
    if integration is None:
        integration = Integration(kind=kind, enabled=False, company_id=user.company_id)
        db.add(integration)
        db.flush()
    if "name" in form or "company_id" in form:
        problems = connections.set_name_and_company(
            db, integration,
            form["name"] if "name" in form else integration.name,
            form["company_id"] if "company_id" in form else integration.company_id,
            user.email,
        )
        if problems:
            if created:
                db.rollback()  # the connection made above for the check is not kept
            return _again(request, db, kind, cls, None if created else integration, mode, form,
                          [FieldError(problem, _name_field(problem)) for problem in problems])

    # #334: the passwords a collector holds are encrypted to its key, not to the address they are for, so a changed
    # address would make the collector send them to the new host. They are cleared and must be typed again.
    target_moved = not created and bool(integration.collector_secrets) and bool(moved_targets)
    if runs.applies:
        # Moving to another collector (or to this register) clears the envelopes, which were made for the old key.
        merged = None if (runs.moved or target_moved) else integration.collector_secrets
        for key in envelope_clears:
            merged = _envelope_merge(merged, key, None)
        for key, envelope in envelope_sets.items():
            merged = _envelope_merge(merged, key, envelope)
        integration.collector_id = runs.collector.id if runs.collector is not None else None
        integration.collector_secrets = merged if on_collector else None
    elif target_moved:
        integration.collector_secrets = None

    integration.settings = new_settings
    integration.secrets_encrypted = (
        secret_box.encrypt(stored_secrets) if stored_secrets else None
    )

    changes = audit.diff(old_settings, new_settings)
    if kind == "crowdstrike" and "cid" in changes:
        # The audit log is visible to editors who cannot view connector settings.
        changes["cid"] = ["[hidden]" if old_settings.get("cid") else None, "[updated]"]
    for key in secrets_being_set:
        changes[key] = ["[unreadable]" if undecryptable else "[hidden]", "[updated]"]
    for key in cleared:
        if undecryptable or key in previous_secret_keys:
            changes[key] = ["[unreadable]" if undecryptable else "[hidden]", "[cleared]"]
    cleared_by_address = (old_envelopes - set(envelope_sets)) if target_moved and not (runs.applies and runs.moved)         else set()
    for key in cleared_by_address:
        changes.setdefault(key, ["[hidden]", "[cleared]"])
    if runs.applies:
        if runs.moved:
            changes["runs_on"] = [old_collector.name if old_collector is not None else "This register",
                                  runs.collector.name if runs.collector is not None else "This register"]
            for key in old_envelopes - set(envelope_sets):
                changes.setdefault(key, ["[hidden]", "[cleared]"])
            for key in register_keys:
                changes.setdefault(key, ["[hidden]", "[cleared]"])
        for key in envelope_sets:
            changes[key] = ["[hidden]", "[updated]"]
        for key in envelope_clears:
            if key in old_envelopes:
                changes[key] = ["[hidden]", "[cleared]"]
        _touch_collector(db, old_collector)
        _touch_collector(db, runs.collector)
    audit.record(db, user.email, "update", "integration", integration.id,
                 f"Updated {cls.label or kind} connector settings",
                 changes=changes or None)
    db.commit()
    message = f"{cls.label or kind} configuration saved."
    if runs.applies and runs.moved:
        message += (f" It now runs on {runs.collector.name}." if runs.collector is not None
                    else " It now runs on this register.")
        if old_envelopes or register_keys:
            message += " Its passwords were cleared, so type them again."
    if cleared_by_address:
        message += (f" The {connections.target_words(moved_targets)} changed, so the passwords stored for the collector "
                    "were cleared. Type them again.")
    if ignored_plain:
        message += " Passwords for a connection on a collector are not kept on the register: type them after saving."
    request.session["flash"] = message
    back = f"/integrations/{kind}" if mode == "kind" else f"/integrations/c/{integration.id}"
    return RedirectResponse(back, status_code=303)


@router.post("/integrations/{kind}")
def save_integration(request: Request, kind: str, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("admin")),
                     _csrf: None = Depends(require_csrf),
                     form: dict[str, str] = Depends(form_fields)) -> Response:
    """Save the kind's first connection; creates it on first save."""
    return _save(request, db, user, kind, _first_visible(db, user, kind), form, "kind")


@router.post("/integrations/new/{kind}")
def save_new_connection(request: Request, kind: str, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin")),
                        _csrf: None = Depends(require_csrf),
                        form: dict[str, str] = Depends(form_fields)) -> Response:
    """Add a further connection of ``kind`` (2.47.0)."""
    return _save(request, db, user, kind, None, form, "new")


@router.post("/integrations/c/{integration_id}/{kind}-report")
def application_upload(request: Request, integration_id: int, kind: str, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("admin")), _csrf: None = Depends(require_csrf),
                       files: dict[str, bytes] = Depends(form_files)) -> Response:
    from app.platform import extensions

    connection = _connection_or_404(db, user, integration_id)
    ext = extensions.load()
    kinds_fn = ext.capability("connectors.report_kinds")
    importer = ext.capability("connectors.import_application_report")
    readers = kinds_fn() if callable(kinds_fn) else frozenset()
    if not callable(importer) or kind not in readers or kind != connection.kind or user.company_id != connection.company_id:
        raise HTTPException(404, UNAVAILABLE)
    _get_kind_or_404(connection.kind, request, write=True)
    accepted, note = importer(db, kind, connection, files.get("report", b""), user.email)
    if not accepted:
        db.rollback()
        audit.record(db, user.email, "import", "integration", integration_id, "Application report rejected. " + note)
    db.commit()
    request.session["flash"] = note
    return RedirectResponse(f"/integrations/c/{integration_id}", status_code=303)


@router.post("/integrations/c/{integration_id}")
def save_connection(request: Request, integration_id: int, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin")),
                    _csrf: None = Depends(require_csrf),
                    form: dict[str, str] = Depends(form_fields)) -> Response:
    """Save one connection (2.47.0)."""
    integration = _connection_or_404(db, user, integration_id)
    return _save(request, db, user, integration.kind, integration, form, "connection")


def _test(request: Request, kind: str, integration: Integration, back: str) -> Response:
    """Make one cheap API call with the saved credentials and flash the result.

    A plain (non-async) route: the vendor call blocks, so FastAPI runs it on a thread
    instead of stalling the event loop. The interactive test gets a smaller budget than
    a sync: 20 seconds and one retry.

    A connection on a collector is tested there, not from the register (2.55.0, design call 12).
    """
    if integration.collector_id is not None:
        collector = request.state.db.get(Collector, integration.collector_id)
        name = collector.name if collector is not None else "its collector"
        request.session["flash"] = (f"Tests run on {name}, the collector that runs this connection. "
                                    "The register does not connect to the system itself.")
        return RedirectResponse(back, status_code=303)
    try:
        connector = registry.build_connector(
            integration, request.app.state.secret_box,
            client=HttpClient(timeout=20, max_retries=1),
            allow_http=request.app.state.settings.allow_http_connectors,
        )
    except ValueError as exc:
        request.session["flash"] = f"Test failed: {exc}"
        return RedirectResponse(back, status_code=303)
    try:
        message = connector.test()
    except ConnectorError as exc:
        request.session["flash"] = f"Test failed: {exc}"
    except Exception as exc:  # noqa: BLE001 - contract forbids secrets in messages
        log.warning("Connector test for %s raised an unexpected %s", kind, type(exc).__name__, exc_info=True)
        request.session["flash"] = f"Test failed: {UNEXPECTED_TEST_ERROR}"
    else:
        request.session["flash"] = f"Test passed: {message}"
    finally:
        connector.close()
    return RedirectResponse(back, status_code=303)


@router.post("/integrations/{kind}/test")
def test_integration(request: Request, kind: str, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("admin")),
                     _csrf: None = Depends(require_csrf)) -> Response:
    """Test the kind's first connection."""
    _get_kind_or_404(kind, request, write=True)
    integration = _first_visible(db, user, kind)
    if integration is None:
        raise HTTPException(status_code=404, detail=UNAVAILABLE)
    return _test(request, kind, integration, f"/integrations/{kind}")


@router.post("/integrations/c/{integration_id}/test")
def test_connection(request: Request, integration_id: int, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin")),
                    _csrf: None = Depends(require_csrf)) -> Response:
    """Test one connection (2.47.0)."""
    integration = _connection_or_404(db, user, integration_id)
    _get_kind_or_404(integration.kind, request, write=True)
    return _test(request, integration.kind, integration, f"/integrations/c/{integration.id}")


def _toggle(request: Request, user: User, db: Session, integration: Integration, label: str) -> Response:
    """Enable or disable one connection; ``label`` names it in the flash and the audit entry."""
    old = bool(integration.enabled)
    integration.enabled = not old
    if integration.collector_id is not None:  # its collector reads the list of connections to run
        _touch_collector(db, db.get(Collector, integration.collector_id))
    audit.record(db, user.email, "update", "integration", integration.id,
                 f"{'Enabled' if integration.enabled else 'Disabled'} {label} connector",
                 changes={"enabled": [old, integration.enabled]})
    db.commit()
    request.session["flash"] = f"{label} is now {'enabled' if integration.enabled else 'disabled'}."
    return RedirectResponse("/integrations", status_code=303)


@router.post("/integrations/{kind}/toggle")
def toggle_integration(request: Request, kind: str, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("admin")),
                       _csrf: None = Depends(require_csrf)) -> Response:
    """Enable or disable the kind's first connection."""
    cls = _get_kind_or_404(kind, request, write=True)
    integration = _first_visible(db, user, kind)
    if integration is None:
        raise HTTPException(status_code=404, detail=UNAVAILABLE)
    return _toggle(request, user, db, integration, cls.label or kind)


@router.post("/integrations/c/{integration_id}/toggle")
def toggle_connection(request: Request, integration_id: int, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("admin")),
                      _csrf: None = Depends(require_csrf)) -> Response:
    """Enable or disable one connection (2.47.0)."""
    integration = _connection_or_404(db, user, integration_id)
    _get_kind_or_404(integration.kind, request, write=True)
    return _toggle(request, user, db, integration, integration.name)


def _collector_sync(request: Request, db: Session, user: User, integration: Integration, base: str) -> Response:
    """Ask the collector that runs this connection to sync at its next contact (2.55.0, design call 12)."""
    collector = db.get(Collector, integration.collector_id)
    name = collector.name if collector is not None else "The collector"
    if collector is not None and collector.status == "revoked":
        request.session["flash"] = (f"{name} is revoked, so this connection does not run. "
                                    "Choose another collector on its settings page.")
        return RedirectResponse(base, status_code=303)
    integration.sync_requested_at = utcnow()
    _touch_collector(db, collector)
    audit.record(db, user.email, "sync", "integration", integration.id,
                 f"Asked {name} to sync {integration.name} at its next contact")
    db.commit()
    request.session["flash"] = f"Sync requested. {name} will sync {integration.name} at its next contact."
    return RedirectResponse(base, status_code=303)


def _sync(request: Request, db: Session, user: User, integration: Integration, base: str) -> Response:
    """Queue a sync of one enabled connection for the worker (#411); ``base`` is its address (the runs page is base/runs).

    A connection on a collector is not synced from the register: its collector is asked to (design call 12).
    #276: anyone but an Admin goes back to the Sync page, since the connection's own pages are Admins'."""
    if user.role != "admin":
        base = SYNC_PAGE
    runs = f"{base}/runs" if user.role == "admin" and integration.company_id == user.company_id else base
    if not integration.enabled:
        request.session["flash"] = "This connector is disabled; enable it before running a sync."
        return RedirectResponse(base, status_code=303)
    if integration.collector_id is not None:
        return _collector_sync(request, db, user, integration, base)
    # Check what can be checked now, so the message tells the truth. The worker
    # repeats both checks (and execute_sync's guard is the atomic one).
    running = (db.query(IntegrationRun)
               .filter(IntegrationRun.integration_id == integration.id, IntegrationRun.status == "running")
               .order_by(IntegrationRun.id.desc()).first())
    if running and run_is_alive(db, running.id):  # 2.14.0: alive while its run lock is held
        request.session["flash"] = "A sync for this connector is already running. Its result will appear below."
        return RedirectResponse(runs, status_code=303)
    try:
        connector = registry.build_connector(integration, request.app.state.secret_box,
                                             allow_http=request.app.state.settings.allow_http_connectors)
        connector.close()  # the pre-check builds only to validate; release the HTTP client now
    except (ValueError, ConnectorError) as exc:  # messages are fixed text, never secrets
        request.session["flash"] = f"Sync not started: {exc}"
        return RedirectResponse(base, status_code=303)
    request.session["flash"] = jobs.request_run(
        db, "sync.connection", "The sync", actor=user.email, payload={"integration_id": integration.id},
        active_key=f"sync:{integration.id}")
    db.commit()
    return RedirectResponse(runs, status_code=303)


@router.post("/integrations/{kind}/sync")
def sync_integration(request: Request, kind: str,
                     db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                     _csrf: None = Depends(require_csrf)) -> Response:
    """Start a background sync of the kind's first connection."""
    _get_kind_or_404(kind, request, write=True)
    integration = _first_visible(db, user, kind)
    if integration is None:
        request.session["flash"] = "Configure this connector before running a sync."
        return RedirectResponse(f"/integrations/{kind}" if user.role == "admin" else SYNC_PAGE, status_code=303)
    return _sync(request, db, user, integration, f"/integrations/{kind}")


@router.post("/integrations/c/{integration_id}/sync")
def sync_connection(request: Request, integration_id: int,
                    db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                    _csrf: None = Depends(require_csrf)) -> Response:
    """Start a background sync of one connection (2.47.0)."""
    integration = _connection_or_404(db, user, integration_id)
    _get_kind_or_404(integration.kind, request, write=True)
    return _sync(request, db, user, integration, f"/integrations/c/{integration.id}")


def _runs(request: Request, db: Session, kind: str, integration: Integration) -> Response:
    """The last 50 sync runs of one connection, newest first."""
    cls = _get_kind_or_404(kind, request)
    if request.state.user.company_id != integration.company_id:
        raise HTTPException(404, UNAVAILABLE)
    from app.connectors.services import integration_list

    runs, listing = integration_list.runs(db, request.state.user, request.url.path, request.query_params,
                                           integration, RUNS_LIMIT)
    first = _first_visible(db, request.state.user, kind)
    # The Configuration link opens this connection's own form (the kind's address is its first connection's).
    config_href = f"/integrations/{kind}" if first is not None and first.id == integration.id \
        else f"/integrations/c/{integration.id}"
    from app.connectors.services.software_inventory import last_import

    inventory_enabled = "software_inventory" in cls.capabilities.provides
    complete, state = last_import(db, integration) if inventory_enabled else (None, None)
    return render(request, "integration_runs.html", nav="integrations", kind=kind, config_href=config_href,
                  inventory_enabled=inventory_enabled, complete=complete, inventory_state=state,
                  connection_name=integration.name, label=cls.label or kind, **listing, runs=[
                      {"run": run, "duration": _duration(run.started_at, run.finished_at)}
                      for run in runs
                  ])


@router.get("/integrations/{kind}/runs")
def integration_runs(request: Request, kind: str, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("admin"))) -> Response:
    """The kind's first connection's runs."""
    _get_kind_or_404(kind, request)
    integration = _first_visible(db, user, kind)
    if integration is None:
        raise HTTPException(status_code=404, detail=UNAVAILABLE)
    return _runs(request, db, kind, integration)


@router.get("/integrations/c/{integration_id}/runs")
def connection_runs(request: Request, integration_id: int, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin"))) -> Response:
    """One connection's runs (2.47.0)."""
    integration = _connection_or_404(db, user, integration_id)
    return _runs(request, db, integration.kind, integration)


# ------------------------------------------------------- discovered triage


@router.get("/discovered")
def discovered_list(request: Request, page: str = "1", db: Session = Depends(get_db),
                    user: User = Depends(user_dep("editor"))) -> Response:
    """Assets a connector found and that have not been triaged yet."""
    from app.register.services import discovery_list

    return discovery_list.page(request, db, user, page)


def _discovered_or_404(db: Session, user: User, asset_id: int) -> Asset:
    """A discovered asset of the person's own company (#851); anything else is not found. The access hook hides an
    asset outside a limited person's tags."""
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.company_id == user.company_id).one_or_none()
    if asset is None or not asset.discovered:
        raise HTTPException(status_code=404, detail="Asset not found")
    return asset


def _triage_choices(db: Session, user: User, form: dict[str, str],
                    current: str | None) -> tuple[User | None, str, list[str]]:
    """The owner and classification an Accept asked for, and what is wrong with them (both optional)."""
    errors: list[str] = []
    owner: User | None = None
    owner_id_raw = str(form.get("owner_id", "")).strip()
    classification = str(form.get("classification", "")).strip()
    if owner_id_raw:
        if not (owner_id_raw.isascii() and owner_id_raw.isdigit()):
            errors.append("Owner must be an existing user.")
        else:
            owner = db.get(User, parse_id(owner_id_raw)) if parse_id(owner_id_raw) else None
            if owner is None or not owner.is_active or owner.company_id != user.company_id:
                errors.append("Owner must be an active user.")
    message = classification_service.problem(db, classification, current)
    if message:
        errors.append(message)
    return owner, classification, errors


def _accept(db: Session, user: User, asset: Asset, owner: User | None, classification: str) -> None:
    old = asset_snapshot(asset)
    had_owner = bool(asset.owner_id is not None or (asset.owner_group or "").strip())
    asset.discovered = False
    if owner is not None:
        if asset.owner_id != owner.id:
            asset.owner_id = owner.id
            from app.register.services.assets import clear_synced_owner_marks

            clear_synced_owner_marks(asset)
        if not had_owner:
            from app.collaboration.services import confirmations

            confirmations.apply_initial_grace(db, asset)
    if classification:
        asset.classification = classification
    audit.record(db, user.email, "triage", "asset", asset.id,
                 f"Accepted {asset.asset_tag} ({asset.name}) from {asset.source}",
                 changes=audit.diff(old, asset_snapshot(asset)))


ON_LOAN, WRONG_STAGE = "on loan", "stage"


def _retire(db: Session, user: User, asset: Asset) -> str | None:
    """Retire a discovered asset, or say why not and leave it as it is. A person moves an asset only along the allowed
    stages (#201), and a device on loan stays active until its return is recorded (#849)."""
    from app.collaboration.services.checkouts import open_checkout
    from app.register.services import lifecycle

    # Locked first, as a check-out does, so a loan cannot start between the check and the change.
    db.refresh(asset, ["lifecycle_stage"], with_for_update=True)
    if lifecycle.transition_error(asset.lifecycle_stage, "retired"):
        return WRONG_STAGE
    if asset.lifecycle_stage not in constants.INACTIVE_STAGES and open_checkout(db, asset.id) is not None:
        return ON_LOAN
    old = asset_snapshot(asset)
    asset.discovered = False
    with lifecycle.stage_context(db, user.email, "Retired from the Discovered list"):
        asset.lifecycle_stage = "retired"
        db.flush()
    audit.record(db, user.email, "triage", "asset", asset.id,
                 f"Retired {asset.asset_tag} ({asset.name}) from {asset.source}",
                 changes=audit.diff(old, asset_snapshot(asset)))
    return None


def _posted_ids(values: list[str]) -> list[int]:
    # The ids, each once, in order, at most DISCOVERED_PER_PAGE (APPSEC-002): seen ids are tracked in a set and reading
    # stops at the cap, so a huge repetitive post is a short linear pass.
    ids: list[int] = []
    seen: set[int] = set()
    for value in values:
        for part in value.split(","):
            part = part.strip()
            if part.isascii() and part.isdigit() and len(part) <= 12 and int(part) not in seen:
                seen.add(int(part))
                ids.append(int(part))
                if len(ids) >= DISCOVERED_PER_PAGE:
                    return ids
    return ids


@router.post("/discovered/bulk")
def triage_discovered(request: Request, op: str = "", db: Session = Depends(get_db),
                      user: User = Depends(user_dep("editor")),
                      _csrf: None = Depends(require_csrf),
                      values: dict[str, list[str]] = Depends(form_values)) -> Response:
    """3.1.0 (#324): accept or retire several discovered assets at once, or one row's (row=<id>), from the one
    form on /discovered. Without script a row's own Accept and Retire buttons post here too; the owner and
    classification apply to every asset accepted."""
    form = {key: next((v for v in vals if v), vals[0] if vals else "") for key, vals in values.items()}
    op = form.get("op") or op
    if op not in ("accept", "retire"):
        raise HTTPException(status_code=400, detail="Unknown triage action")
    if form.get("row"):
        ids = _posted_ids([form["row"]])
    elif form.get("select_page") == "1":
        ids = _posted_ids(values.get("page_ids", []))
    else:
        ids = _posted_ids(values.get("ids", []))
    # Reapply the authorised Discovered selection to posted ids and to the
    # remaining count. Only list parameters can travel back to this fixed path.
    from app.register.services import discovery_list, evidence_lists
    from app.register.services.assets import like_pattern
    from app.register.services.search_scope import scope_for

    if any(len(values.get(key, [])) > 1 for key in ("q", "expr", "page", "all")) or "\x00" in form.get("q", ""):
        raise HTTPException(400, "Check the Discovered search and page, then try again.")
    params = {key: form[key] for key in ("q", "expr") if form.get(key)}
    if form.get("all") == "1":
        params["all"] = "1"
    query = db.query(Asset).filter(Asset.discovered.is_(True), Asset.company_id == user.company_id,
                                   scope_for(user).asset_clause(), evidence_lists.predicate(db, user, params))
    if "q" in params:
        query = query.filter(Asset.name.ilike(like_pattern(params["q"].strip()), escape=chr(92)))

    def back() -> RedirectResponse:
        page = parse_id(form.get("page")) or 1
        if page > 1:
            last = (query.count() + discovery_list.SIZE - 1) // discovery_list.SIZE
            if last > 1:
                params["page"] = str(min(page, last))
        return RedirectResponse("/discovered" + ("?" + urlencode(params) if params else ""), status_code=303)

    assets = query.filter(Asset.id.in_(ids)).order_by(Asset.id).all() if ids else []
    if not assets:
        request.session["flash"] = "Tick at least one asset first."
        return back()
    if op == "retire":
        outcomes = [(asset, _retire(db, user, asset)) for asset in assets]
        done = [asset for asset, refusal in outcomes if refusal is None]
        lent, stuck = (sum(refusal == why for _asset, refusal in outcomes) for why in (ON_LOAN, WRONG_STAGE))
        db.commit()
        request.session["flash"] = ((f"{done[0].asset_tag} retired." if len(done) == 1
                                     else f"{len(done)} assets retired.") if done else "Nothing was retired.")
        if lent:
            request.session["flash"] += f" {lent} on loan: record the return first."
        if stuck:
            request.session["flash"] += f" {stuck} could not be retired from their stage."
        return back()
    owner, classification, errors = _triage_choices(db, user, form, None)
    if errors:
        request.session["flash"] = " ".join(errors)
        return back()
    for asset in assets:
        _accept(db, user, asset, owner, classification)
    db.commit()
    request.session["flash"] = (f"{assets[0].asset_tag} marked as triaged." if len(assets) == 1
                                else f"{len(assets)} assets marked as triaged.")
    return back()


@router.post("/discovered/{asset_id}/accept")
def accept_discovered(request: Request, asset_id: int, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("editor")),
                      _csrf: None = Depends(require_csrf),
                      form: dict[str, str] = Depends(form_fields)) -> Response:
    """Keep a discovered asset: mark it triaged with an optional owner and classification."""
    asset = _discovered_or_404(db, user, asset_id)
    next_url = _safe_next(form.get("next"))
    owner, classification, errors = _triage_choices(db, user, form, asset.classification)
    if errors:
        request.session["flash"] = " ".join(errors)
        return RedirectResponse(next_url, status_code=303)

    _accept(db, user, asset, owner, classification)
    db.commit()
    request.session["flash"] = f"{asset.asset_tag} marked as triaged."
    return RedirectResponse(next_url, status_code=303)


@router.post("/discovered/{asset_id}/retire")
def retire_discovered(request: Request, asset_id: int, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("editor")),
                      _csrf: None = Depends(require_csrf),
                      form: dict[str, str] = Depends(form_fields)) -> Response:
    """Retire a discovered asset: it does not belong in the register."""
    asset = _discovered_or_404(db, user, asset_id)
    next_url = _safe_next(form.get("next"))
    refusal = _retire(db, user, asset)
    db.commit()
    messages = {None: "retired.", ON_LOAN: "is on loan. Record its return before retiring it.",
                WRONG_STAGE: "could not be retired from its stage."}
    request.session["flash"] = f"{asset.asset_tag} {messages[refusal]}"
    return RedirectResponse(next_url, status_code=303)
