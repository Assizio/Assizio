"""Asset register routes: list, detail with tabs, create, edit, delete, review and links."""
from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime
from math import ceil
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.responses import Response
from starlette.datastructures import QueryParams
from sqlalchemy import false, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import constants
from app.ids import parse_id
from app.models import (
    Asset,
    AssetCheckout,
    AssetLink,
    AuditEvent,
    Company,
    Integration,
    Location,
    Supplier,
    User,
)
from app.deps import form_fields, form_values, get_db, user_dep
from app.security import require_csrf
from app.register.services import (
    areas,
    asset_filters,
    asset_fields,
    asset_columns,
    list_filters,
    list_views,
    category_icons,
    filter_builder,
    filter_values,
    list_view,
    saved_filters,
    type_strip,
)
from app.register.services.search_scope import scope_for
from app.register.services import assets as asset_service, register_conflicts
from app.register.services import asset_merge, asset_overview, link_picker, linked_records
from app.register.services import disposal as disposal_service
from app.register.services import lifecycle as lifecycle_service
from app.platform.services import audit
from app.platform.services import companies, entitlements
from app.platform.services import modules
from app.connectors.services import freshness
from app.platform.services.form_errors import FieldError
from app.register.services import categories as category_service
from app.register.services import classification as classification_service
from app.reporting.services import coverage_dates
from app.register.services import custom_fields
from app.collaboration.services import checkouts
from app.register.services import moves, repairs
from app.connectors.services import device_security, software_posture
from app.register.services import entra_states as leavers
from app.collaboration.services import confirmations
from app.connectors.services import sightings
from app.collaboration.services import selection  # X3: the list's bulk selection (docs/NOTES-NOTIFY-SPEC.md X3)
from app.platform.services import permissions  # X4: who may view assets (the list's Print labels)
from app.collaboration.services import suggestions  # X4: the suggestion sentences, links and the list's marks (#97)
from app.register.services import verdict as verdict_service
from app.connectors.services import source_presence
from app.templating import fmt_date, render
from app.collaboration.routes import discussion
from app.models import today_utc

router = APIRouter()

PER_PAGE = 50

# column name -> human label, for the sort control (allow-list)
SORT_OPTIONS = (
    ("asset_tag", "Asset ID"),
    ("days_in_stage", "Days in stage"),
    ("name", "Name"),
    ("category", "Category"),
    ("lifecycle_stage", "Lifecycle stage"),
    ("warranty_end", "Warranty end"),
    ("support_end", "Support end"),
    ("end_of_life", "End of life"),
    ("next_review", "Next review"),
    ("updated_at", "Updated"),
)
SORT_FIELDS = tuple(name for name, _ in SORT_OPTIONS)

# named list filters -> human labels
FILTER_OPTIONS = (
    ("no_owner", "No owner"),
    ("unclassified", "Unclassified"),
    ("warranty_expired", "Warranty expired"),
    ("warranty_due", "Warranty due"),
    ("support_expired", "Support expired"),
    ("support_due", "Support due"),
    ("eol_passed", "End of life passed"),
    ("eol_due", "End of life due"),
    ("review_overdue", "Review overdue"),
    ("review_due", "Review due"),
    ("discovered", "Discovered"),
    ("stale", "Stale (not seen)"),
    ("shared_serial", "Shares a serial number"),  # #114: possible duplicates
    ("coverage_gap", "Has a tool coverage gap"),  # DDR-029 (#961)
    ("critical_vulns", "Has critical vulnerabilities"),  # DDR-029 (#961)
    ("unconfirmed_owner", "Unconfirmed owner"),  # DDR-029 (#961)
    ("eos_software", "Has end-of-support software"),  # DDR-029 (#961)
)

# Columns of the list whose heading sorts it (2.25.0): column key -> SORT_FIELDS name.
SORT_COLUMNS = {"days_in_stage": "days_in_stage", "tag": "asset_tag", "name": "name", "cat": "category", "stage": "lifecycle_stage",
                "warranty": "warranty_end", "review": "next_review"}
# One letter per tool for the list's tool marks (2.25.0), with the tool's name beside it in the legend.
TOOL_LETTERS = {"defender": "D", "intune": "I", "tenable": "T", "snow": "S", "vcenter": "V", "configmgr": "C",
                "azure": "A", "aws": "W", "jamf": "J", "fleetdm": "F", "crowdstrike": "K"}

DETAIL_TABS = ("overview", "relationships", "contracts", "checkout", "discovery", "history")
MAX_HISTORY_EVENTS = 1000  # newest first on the History tab; the full log is on the Audit page (2.12.0)


def _get_asset_or_404(db: Session, asset_id: int, user: User) -> Asset:
    asset = scope_for(user).restrict("asset", db.query(Asset)).filter(Asset.id == asset_id).first()
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    return asset




def _active_users(db: Session, user: User, keep: Collection[int | None] = ()) -> list[User]:
    """The active people ``user`` may choose: their own company, or every company for an Owner, who can also move the
    asset (#851). ``keep`` is the people the stored asset already names, so saving it unchanged never clears them."""
    query = db.query(User).filter(User.is_active.is_(True))
    if not companies.may_switch(user):
        query = query.filter(or_(User.company_id == user.company_id, User.id.in_([i for i in keep if i is not None])))
    return query.order_by(User.display_name).all()


# ---------------------------------------------------------------------------
# Custom fields (1.5.0)
# ---------------------------------------------------------------------------

# Query-string prefix of the asset list filters on custom fields (cf_<key>).
CUSTOM_FILTER_PREFIX = "cf_"


def _custom_people(
    db: Session, user: User, fields: list[custom_fields.FieldInfo], values: dict[str, str], stored: Asset | None
) -> dict[str, list[User]]:
    """Per person field: the active users, plus its own stored user when that one is gone.

    A person deactivated after the asset was saved must still show in the select (labelled
    as deactivated by the template): otherwise saving the asset unchanged would silently
    drop the stored value, which app/register/services/custom_fields.py still accepts. Someone outside the reader's
    company is added only when the stored asset names them, never from a posted id (#851).
    """
    active = _active_users(db, user)
    named = custom_fields.values_of(stored) if stored is not None else {}
    options: dict[str, list[User]] = {}
    for field in fields:
        if field.type != "person":
            continue
        listed = list(active)
        raw = (values.get(field.form_key) or "").strip()
        if raw.isascii() and raw.isdigit():
            person = db.get(User, parse_id(raw)) if parse_id(raw) else None
            if (person is not None and all(other.id != person.id for other in listed)
                    and (companies.person_in_reach(db, user, person) or named.get(field.key) == person.id)):
                listed.append(person)
        options[field.key] = listed
    return options


# The list's custom field options come from the shared filters (2.15.0); the name stays for the template.
custom_filter_options = asset_filters.custom_options


def _tag_context(db: Session, asset_id: int | None) -> dict:
    """2.44.0: the tag names this person may choose (their limit tags when limited, else the whole list), and the
    asset's tags added by rules (shown fixed: a rule tag cannot be removed by hand)."""
    from app.models import Tag, TagRule
    from app.platform.services import access
    from app.register.services import tags as tag_service

    limit = access.current(db)
    every = tag_service.all_tags(db)
    choosable = [t.name for t in every if limit is None or t.id in limit]
    by_rule: list[dict] = []
    fixed: list[str] = []
    if asset_id is not None:
        rows = tag_service.tag_rows(db, asset_id)
        names_by_id = {t.id: t.name for t in every}
        # Hand tags a limited person cannot change: the form carries them unchanged (hidden inputs named tags).
        fixed = sorted({names_by_id[t] for t, r in rows if r is None and names_by_id.get(t) not in choosable},
                       key=str.lower)
        # A tag the asset carries only by a rule shows fixed below, never as a box that does nothing.
        hand_ids = {t for t, r in rows if r is None}
        rule_only = {names_by_id[t] for t, r in rows if r is not None and t not in hand_ids}
        choosable = [name for name in choosable if name not in rule_only]
        rule_ids = {rule_id for _tag_id, rule_id in rows if rule_id is not None}
        if rule_ids:
            names = {t.id: t.name for t in db.query(Tag).filter(Tag.id.in_({t for t, r in rows if r}))}
            rules = {r.id: r.name for r in db.query(TagRule).filter(TagRule.id.in_(rule_ids))}
            by_rule = [{"tag": names[t], "rule": rules[r]} for t, r in rows if r is not None]
            by_rule.sort(key=lambda row: (row["tag"].lower(), row["rule"].lower()))
    return {"tag_choices": choosable, "rule_tags": by_rule, "fixed_hand_tags": fixed,
            "tags_limited": limit is not None}


def _ticked(values: dict) -> list[str]:
    """The tag names the form shows ticked: the submitted or stored ``tags`` value, split on commas."""
    return [part.strip() for part in str(values.get("tags") or "").split(",") if part.strip()]


def _join_tags(form: dict[str, str], values: dict[str, list[str]]) -> dict[str, str]:
    """2.44.0: the asset form's tags are checkboxes (and hidden inputs) all named ``tags``; services/assets reads one
    comma-separated value, so join them. Tag names never contain a comma (services/tags)."""
    form = dict(form)
    form["tags"] = ", ".join(v.strip() for v in values.get("tags", []) if v.strip())
    return form



def _chosen_company(db: Session, user: User, form: dict[str, str], errors: list) -> Company | None:
    """The company the asset form chose (2.47.0, design call 5). None when the form carries no company (one
    company: the field is not shown). A value that is not in the list, or another company chosen by anyone but an
    Owner (3.19.1, #851), is the field's error, and nothing changes."""
    if "company_id" not in form:
        return None
    try:
        company = companies.company_from_form(db, form["company_id"])
        companies.check_choice(user, company)
        return company
    except companies.CompanyError as exc:
        errors.append(FieldError(str(exc), "company_id"))
        return None


def _company_name(db: Session, asset: Asset) -> str | None:
    """The asset's company's name for the Overview, shown only when there are two companies (2.47.0)."""
    if not asset.company_id or not companies.several(db):
        return None
    company = db.get(Company, asset.company_id)
    return company.name if company is not None else None


def _with_rendered(values: dict[str, str]) -> dict[str, str]:
    """#495 + Wave 14: the edit form's values plus the render-time value of each connector-managed or maker-refreshed
    field, posted back in hidden fields so an unrelated edit never silently pins an untouched field as manual."""
    for field in (*constants.CONNECTOR_MANAGED_FIELDS, *constants.MAKER_REFRESH_FIELDS):
        values[constants.RENDERED_PREFIX + field] = values.get(field, "")
    return values


def _apply_editor_form(db, user, asset, form, settings):
    if permissions.can(db, user, "people"):
        return asset_service.apply_asset_form(asset, form, db, settings)
    # Hidden controls never authorise changes, including clearing an existing assignment.
    protected = asset_service.person_values(db, asset)
    if any(key in form for key in protected):
        raise HTTPException(403, asset_service.PEOPLE_REFUSED)
    preserved = {key: str(value) for key, value in protected.items() if value is not None}
    errors = asset_service.apply_asset_form(asset, {**form, **preserved}, db, settings)
    if asset_service.person_values(db, asset) != protected:
        raise HTTPException(403, asset_service.PEOPLE_REFUSED)
    return errors


def _form_context(db: Session, user: User, values: dict[str, str], errors: list[str],
                  asset_id: int | None = None) -> dict:
    from app.models import Team  # only needed here, for the Owner group datalist (2.9.0)
    fields = custom_fields.active_fields(db)
    several = companies.several(db)  # 2.47.0: the Company select only when there are two companies
    stored = db.get(Asset, asset_id) if asset_id is not None else None
    show_people = permissions.can(db, user, "people")
    if not show_people:
        restricted = {*asset_service.PERSON_FIELDS, *(field.form_key for field in fields if field.type == "person")}
        values = {key: value for key, value in values.items() if key not in restricted}
        fields = [field for field in fields if field.type != "person"]
    stored_stage = stored.lifecycle_stage if stored is not None else None
    # 3.13.0 (#201): an existing asset's stage select offers the stages allowed from the stored one, and the current one.
    allowed = set(lifecycle_service.allowed_next(stored_stage)) | ({stored_stage} if stored_stage else set())
    return {
        "stage_choices": [(key, label) for key, label in constants.LIFECYCLE_STAGES.items() if key in allowed],
        "stage_reason_on": stored is not None,
        "revision": (values.get("revision") or register_conflicts.asset_etag(stored).strip('"')) if stored else "",
        **_tag_context(db, asset_id),
        "ticked_tags": _ticked(values),
        "values": values,
        # #495 + Wave 14: on an edit, the render-time values carried through a re-draw after an error, never the person's own.
        "rendered": {f: values[constants.RENDERED_PREFIX + f]
                     for f in (*constants.CONNECTOR_MANAGED_FIELDS, *constants.MAKER_REFRESH_FIELDS)
                     if asset_id is not None and constants.RENDERED_PREFIX + f in values
                     and (show_people or f not in asset_service.PERSON_FIELDS)},
        "errors": errors,
        "several_companies": several,
        # #851: only an Owner may put the asset in another company, so everyone else is offered their own.
        "companies": [c for c in companies.all_companies(db)
                      if companies.may_switch(user) or c.id == user.company_id] if several else [],
        "show_people": show_people,
        "users": (_active_users(db, user, [getattr(stored, key) for key in asset_service.PERSON_FIELDS] if stored else ())
                  if show_people else []),
        "locations": db.query(Location).order_by(Location.name).all(),
        "suppliers": db.query(Supplier).order_by(Supplier.name).all(),
        "classification_choices": classification_service.choices(db, values.get("classification") or None),
        # Custom fields (1.5.0): every active field, in rank order. The form shows the ones
        # that apply to the selected category and hides the rest (asset-form.js), so the
        # wrapper keeps its categories rather than the field being left out.
        "custom_fields_all": fields,
        "custom_people": _custom_people(db, user, fields, values, stored) if show_people else {},
        "custom_choice_options": custom_fields.choice_options,
        # Team names for the Owner group datalist (2.9.0): one query, no per-row lookups.
        "team_names": [name for (name,) in db.query(Team.name).order_by(Team.name).all()],
    }


def _asset_to_form(asset: Asset, db: Session) -> dict[str, str]:
    """An asset as the flat string form values used by asset_form.html."""
    def s(value: object) -> str:
        return "" if value is None else str(value)

    def d(value: date | None) -> str:
        return "" if value is None else value.isoformat()

    def csv(value: list[str] | None) -> str:
        return "" if not value else ", ".join(value)

    form: dict[str, str] = {
        "name": asset.name or "",
        "category": asset.category or "",
        "company_id": s(asset.company_id),  # 2.47.0: shown only with two companies
        "subtype": s(asset.subtype),
        "description": s(asset.description),
        "owner_id": s(asset.owner_id),
        "owner_group": s(asset.owner_group),
        "custodian_id": s(asset.custodian_id),
        "assigned_user_id": s(asset.assigned_user_id),
        "department": s(asset.department),
        "classification": s(asset.classification),
        "criticality": s(asset.criticality),
        "confidentiality": s(asset.confidentiality),
        "integrity": s(asset.integrity),
        "availability": s(asset.availability),
        "contains_personal_data": "on" if asset.contains_personal_data else "",
        "lifecycle_stage": asset.lifecycle_stage or "",
        "location_id": s(asset.location_id),
        "supplier_id": s(asset.supplier_id),
        "purchase_date": d(asset.purchase_date),
        "purchase_cost": s(asset.purchase_cost),
        "currency": s(asset.currency),
        "purchase_order": s(asset.purchase_order),
        "deployed_date": d(asset.deployed_date),
        "warranty_start": d(asset.warranty_start),
        "warranty_end": d(asset.warranty_end),
        "support_end": d(asset.support_end),
        "end_of_life": d(asset.end_of_life),
        "next_review": d(asset.next_review),
        "last_reviewed": d(asset.last_reviewed),
        "confirm_every_months": s(asset.confirm_every_months),
        "disposal_date": d(asset.disposal_date),
        "disposal_method": s(asset.disposal_method),
        "disposal_performed_by": s(asset.disposal_performed_by),
        "sanitisation_level": s(asset.sanitisation_level),
        "disposal_destination": s(asset.disposal_destination),
        "disposal_carrier": s(asset.disposal_carrier),
        "disposal_recycler": s(asset.disposal_recycler),
        "serial_number": s(asset.serial_number),
        "hostname": s(asset.hostname),
        "entra_device_id": s(asset.entra_device_id),
        "mac_addresses": csv(asset.mac_addresses),
        "ip_addresses": csv(asset.ip_addresses),
        "manufacturer": s(asset.manufacturer),
        "model": s(asset.model),
        "os_name": s(asset.os_name),
        "os_version": s(asset.os_version),
        "tags": csv(asset.tags),
        "notes": s(asset.notes),
    }
    # Per-category detail fields live in attributes["details"] as detail_<key> form values.
    details = (asset.attributes or {}).get("details") or {}
    for key, value in details.items():
        form[f"detail_{key}"] = s(value)
    # Custom fields (1.5.0) as custom_<key> form values. The CSV import starts from this dict
    # too, so a file without custom columns leaves the asset's own values alone. Values of
    # fields that no longer exist are skipped: the form cannot render them and the service
    # would ignore them anyway.
    for key, value in custom_fields.values_of(asset).items():
        field = custom_fields.get(db, key)
        if field is not None:
            form[field.form_key] = custom_fields.to_form_value(field, value)
    return form


# ---------------------------------------------------------------------------
# Asset list
# ---------------------------------------------------------------------------

@router.get("/assets/area/{key}")
def asset_area(key: str, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))) -> Response:
    """An asset area (2.51.0, docs/PEOPLE-AREAS-SPEC.md design call 10): All assets with the category filter set to the
    area's categories, so the page is the All assets list itself, with every rule it applies. An unknown area or one
    with no categories answers 404."""
    categories = areas.categories_in(db, key)
    if not categories:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    default = list_views.resolve(db, user, "assets_" + key, {})
    target = "/assets?" + str(default) if "area" in default else areas.list_url(categories, key)
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/assets/filter-values/{key}")
def filter_options(key: str, q: str = "", db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))):
    return [{"value": v, "label": label} for v, label in asset_fields.choices(db, scope_for(user), key, q)]


@router.get("/assets")
def asset_list(
    request: Request,
    q: str | None = None,
    category: str | None = None,
    stage: str | None = None,
    owner: str | None = None,
    classification: str | None = None,
    source: str | None = None,
    department: str | None = None,
    filter: str | None = None,
    sort: str | None = None,
    dir: str | None = None,
    page: str = "1",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    # X3: the selection buttons are GET submits that become plain list addresses (services/selection.select_redirect).
    redirect = selection.select_redirect(request, "/assets")
    if redirect is not None:
        return redirect
    area = request.query_params.get("area")
    area = area if area in areas.AREAS else None
    key = "assets_" + area if area else "assets"
    resolved = list_views.resolve(db, user, key, request.query_params)
    # Make the full expression explicit for exports, bulk actions and browser history.
    if "saved_view" in request.query_params or resolved != request.query_params:
        return RedirectResponse("/assets?" + str(resolved), status_code=303)
    scope = scope_for(user)
    flt = asset_filters.parse(db, filter_values.permitted("assets", request.query_params, scope))
    if flt.problem:
        return render(request, "asset_filter_paused.html", nav="assets", problem=flt.problem)
    flt = coverage_dates.for_list(request, flt, user, scope)
    comparison = coverage_dates.list_context(db, flt, request) if flt.tools else None
    query = asset_filters.apply(db.query(Asset), flt, db, today_utc())
    active_saved_query: dict[str, Any] | None = None
    raw_sq = (request.query_params.get("saved_query_id") or "").strip()
    if raw_sq:
        from sqlalchemy import Integer, any_, bindparam
        from sqlalchemy.dialects.postgresql import ARRAY
        from app.platform import extensions

        match_fn = extensions.load().capability("query.matching_asset_ids")
        if not callable(match_fn):
            return render(
                request, "asset_filter_paused.html", nav="assets",
                problem="Saved intelligence queries require Assizio Intelligence.",
            )
        try:
            sq_row, sq_ids = match_fn(db, user, raw_sq)
        except ValueError as exc:
            return render(request, "asset_filter_paused.html", nav="assets", problem=str(exc))
        if sq_row is None or sq_ids is None:
            return render(
                request, "asset_filter_paused.html", nav="assets",
                problem="That saved query is not available for this asset list.",
            )
        query = query.filter(
            Asset.id == any_(bindparam("sq_ids", sorted(sq_ids), type_=ARRAY(Integer)))
            if sq_ids else false()
        )
        active_saved_query = {"id": sq_row.id, "name": sq_row.name, "summary": sq_row.summary}
    active_coverage_policy: dict[str, Any] | None = None
    raw_cp = (request.query_params.get("coverage_policy_id") or "").strip()
    raw_bucket = (request.query_params.get("policy_bucket") or "").strip().lower()
    if raw_cp or raw_bucket:
        from sqlalchemy import Integer, any_, bindparam
        from sqlalchemy.dialects.postgresql import ARRAY
        from app.platform import extensions

        if not raw_cp:
            return render(
                request, "asset_filter_paused.html", nav="assets",
                problem="policy_bucket requires coverage_policy_id.",
            )
        cp_fn = extensions.load().capability("coverage.matching_policy_bucket_ids")
        if not callable(cp_fn):
            return render(
                request, "asset_filter_paused.html", nav="assets",
                problem="Coverage policies require Assizio Intelligence.",
            )
        bucket_key = raw_bucket or "review_now"
        try:
            cp_policy, cp_ev, cp_ids = cp_fn(db, user, raw_cp, bucket_key)
        except ValueError as exc:
            return render(request, "asset_filter_paused.html", nav="assets", problem=str(exc))
        if cp_policy is None or cp_ev is None or cp_ids is None:
            return render(
                request, "asset_filter_paused.html", nav="assets",
                problem="That coverage policy is not available for this asset list.",
            )
        query = query.filter(
            Asset.id == any_(bindparam("cp_ids", sorted(cp_ids), type_=ARRAY(Integer)))
            if cp_ids else false()
        )
        bucket_labels = {
            "review_now": "Review Now",
            "valid_exception": "Valid Exception",
            "eligibility_unknown": "Eligibility Unknown",
            "outside_scope": "Outside Scope",
        }
        active_coverage_policy = {
            "id": cp_policy.id,
            "name": cp_policy.name,
            "version": cp_policy.current_version,
            "bucket": bucket_key,
            "bucket_label": bucket_labels.get(bucket_key, bucket_key),
            "withholding_conclusions": bool(cp_ev.withholding_conclusions),
            "evidence_message": cp_ev.evidence_message,
        }
    # #272: an area page is this list with the area's categories (/assets/area/<key> redirects here); ``area`` only
    # names the page and marks the sidebar, it never filters (docs/PEOPLE-AREAS-SPEC.md call 10).
    columns, defaults, selected = asset_columns.configuration(db, scope, area, request.query_params)
    if sort == "days_in_stage":
        order = (Asset.stage_changed_at.asc() if dir == "desc" else Asset.stage_changed_at.desc()).nullslast()
    elif sort in SORT_FIELDS:
        column = getattr(Asset, sort)
        order = (column.desc() if dir == "desc" else column.asc()).nullslast()
    else:
        order = Asset.asset_tag.asc()
    query = query.order_by(order, Asset.asset_tag.asc())

    total = query.order_by(None).with_entities(Asset.id).count()
    try:
        page_number = max(1, int(page))
    except (TypeError, ValueError):
        page_number = 1
    pages = max(1, ceil(total / PER_PAGE))
    page_number = min(page_number, pages)
    # The list rows show the owner's name: load owners in one query, not one per row.
    items = (
        asset_columns.project(query, selected).offset((page_number - 1) * PER_PAGE).limit(PER_PAGE).all()
    )

    params: dict[str, Any] = {**flt.params(), "sort": sort or "", "dir": dir or ""}
    alert = _alert_context(request, user, flt)
    handback = [(k, str(v)) for k, v in (("alert", alert["alert_param"]),) if v]
    clock = [("comparison_at", coverage_dates.stamp(flt.tools.compared_at))] if comparison else []
    display = [("columns", ",".join(selected))] if "columns" in request.query_params else []
    context_pairs = (
        display
        + [("area", area)] * bool(area)
        + ([("saved_query_id", str(active_saved_query["id"]))] if active_saved_query else [])
        + (
            [("coverage_policy_id", str(active_coverage_policy["id"])), ("policy_bucket", str(active_coverage_policy["bucket"]))]
            if active_coverage_policy else []
        )
    )
    handback += clock + context_pairs
    pairs = flt.query_pairs() + [(k, v) for k, v in (("sort", sort), ("dir", dir)) if v] + clock + context_pairs
    active = QueryParams(pairs)
    fields = asset_fields.fields_for(db, scope)
    all_url = "/assets?all=1"
    # Aurora Dock (#673): inside an area its own categories are the baseline, not a filter to remove.
    area_baseline = False
    if area:
        area_categories = areas.categories_in(db, area)
        all_url = areas.list_url(area_categories, area) + "&all=1"
        area_baseline = sorted(request.query_params.getlist("category")) == sorted(area_categories)
    visible = QueryParams([(k, v) for k, v in pairs if k != "columns"] +
                          [("columns", ",".join(selected)), ("projection", "visible")])
    controls = list_filters.controls(key, "/assets", active, fields,
                                     columns, defaults, total, all_url=all_url,
                                     visible_export_url="/export/assets.csv?" + str(visible),
                                     **list_views.options(db, user, key, "/assets"))
    assigned = asset_columns.assignments(db, [a.id for a in items]) if items and "tags" in selected else {}
    for group in assigned.values():
        for tag in group:
            tag["href"] = asset_columns.tag_link(active, controls["expr"], tag["id"])
    view = _list_view_context(db, flt, sort, dir, handback, raw_params=request.query_params, scope=scope)
    if active_saved_query or active_coverage_policy:
        view["filtered"] = True
    row_ctx = _row_context(db, items, flt.tools)
    view.update(row_ctx)
    view.update(_type_context(db, flt, scope, sort, dir, handback, items))
    if active_saved_query or active_coverage_policy:
        view["type_strip"] = []
        view["kpi_strip"] = None
    else:
        from app.register.services import kpi_strip as kpi_strip_service

        order_pairs = [(k, v) for k, v in (("sort", sort if sort in SORT_FIELDS else ""),
                                           ("dir", dir if sort in SORT_FIELDS and dir in ("asc", "desc") else "")) if v]
        view["kpi_strip"] = kpi_strip_service.build(db, flt, scope, order_pairs + handback, today_utc(),
                                                    row_ctx["enabled_tools"])
    bulk_select = selection.list_state(db, user, "asset", request, total, "/assets", flt.tools.compared_at)  # X3
    view["bulk_select"] = bulk_select
    # X4: the suggestion marks for this page's rows, one call (services/suggestions.asset_marks).
    view["suggestion_marks"] = suggestions.asset_marks(db, user, [a.id for a in items], today_utc()) if items else {}

    def pager_url(target: int) -> str:
        """Every chosen filter, the sort and the page (2.15.0: from the shared filter, so none is lost)."""
        pairs = flt.query_pairs() + [(k, v) for k, v in (("sort", sort or ""), ("dir", dir or "")) if v]
        return "/assets?" + urlencode(pairs + clock + context_pairs + [("page", str(target))])

    has_query = bool(flt.query_pairs() or controls.get("expr") or active_saved_query or active_coverage_policy)
    evidence_pairs = list(flt.query_pairs())
    if active_saved_query:
        evidence_pairs.append(("saved_query_id", str(active_saved_query["id"])))
    if active_coverage_policy:
        evidence_pairs.append(("coverage_policy_id", str(active_coverage_policy["id"])))
        evidence_pairs.append(("policy_bucket", str(active_coverage_policy["bucket"])))
    if controls.get("expr"):
        import json as _json
        evidence_pairs.append(("expr", _json.dumps(controls["expr"], separators=(",", ":"))))
    evidence_pairs.extend([("columns", ",".join(selected)), ("projection", "visible"), ("evidence", "pack")])
    can_admin_alerts = user.role == "admin" and scope.tag_limit is None
    alert_query = urlencode(flt.query_pairs())
    use_query: dict[str, Any] | None = None
    if has_query:
        pin_pairs = list(flt.query_pairs())
        if controls.get("expr"):
            import json as _json
            pin_pairs.append(("expr", _json.dumps(controls["expr"], separators=(",", ":"))))
        pin_query = urlencode(pin_pairs)
        use_query = {
            "pin_url": None if (active_saved_query or active_coverage_policy) else "/dashboard/pin-query",
            "list_key": "assets",
            "query": pin_query,
            "default_name": (f"Assets: {flt.q}" if flt.q else "Filtered assets")[:80],
            "next_url": f"/assets?{pin_query}" if pin_query else "/assets",
            "email_alert_href": (f"/admin/email-alerts/new?asset_filter={urlencode([('f', alert_query)])[2:]}"
                                 if can_admin_alerts and alert_query and not active_coverage_policy and not active_saved_query else None),
            "evidence_pack_href": "/export/assets.csv?" + urlencode(evidence_pairs),
        }

    return render(
        request,
        "assets_list.html",
        nav=f"area_{area}" if area else "assets",
        area=area,
        area_label=areas.AREAS[area][0] if area else None,
        hidden_columns={c.key for c in columns} - set(selected),
        controls=controls, query_tree=list_filters.query_tree(controls), area_baseline=area_baseline, selected=selected, assigned=assigned,
        cell=asset_columns.cell,
        styles=asset_columns.STYLES, column_labels={c.key: c.label for c in columns},
        assets=items,
        total=total,
        page=page_number,
        pages=pages,
        prev_url=pager_url(page_number - 1) if page_number > 1 else None,
        next_url=pager_url(page_number + 1) if page_number < pages else None,
        **params,
        sort_options=SORT_OPTIONS,   # 2.39.0: the Sort menu beside Save view
        tool_filter=flt.tools, comparison=comparison,
        # 2.22.0: the person's saved filters, and the current filter, sort and direction to save.
        saved_filters=saved_filters.list_for(db, user),
        shared_filters=saved_filters.visible_shared(db, user.company_id),  # 2.43.0: everyone's, while their tools are on
        current_query=urlencode(flt.query_pairs() + [(k, v) for k, v in (("sort", sort or ""), ("dir", dir or ""))
                                                     if v and (k != "sort" or v in SORT_FIELDS)
                                                     and (k != "dir" or v in ("asc", "desc"))]),
        use_query=use_query,
        active_saved_query=active_saved_query,
        active_coverage_policy=active_coverage_policy,
        **alert,
        **view,
    )


def _list_view_context(db: Session, flt, sort: str | None, direction: str | None, handback: list[tuple[str, str]],
                       raw_params=None, scope=None) -> dict[str, Any]:
    """The filter builder (2.39.0: fields, chips as sentences, the open step), the "Clear all" link and the sortable
    column headings (2.25.0).

    Display only: the list above already parsed and applied the same filter. Every link keeps the sort, the
    direction and the alert hand-back."""
    sort = sort if sort in SORT_FIELDS else ""
    direction = direction if direction in ("asc", "desc") else ""
    order_pairs = [(k, v) for k, v in (("sort", sort), ("dir", direction if sort else "")) if v]
    alert_pairs = list(handback)  # the alert forms' hand-back (?alert=, ?coverage=) stays in every link

    sort_links = {}
    current = sort or "asset_tag"
    current_dir = direction if sort else "asc"
    for column, field in SORT_COLUMNS.items():
        state = None
        next_dir = "asc"
        if field == current:
            state = "descending" if current_dir == "desc" else "ascending"
            next_dir = "asc" if current_dir == "desc" else "desc"
        href = list_view.list_url("/assets", flt.query_pairs() + [("sort", field), ("dir", next_dir)] + alert_pairs)
        sort_links[column] = {"href": href, "state": state}
    builder = filter_builder.build(
        db, "assets", "/assets", flt.query_pairs(), raw_params if raw_params is not None else {},
        scope if scope is not None else scope_for(None), keep=order_pairs + alert_pairs,
        context={"custom_fields": custom_fields.filterable_fields(db), "filter_options": FILTER_OPTIONS,
                 "several_companies": companies.several(db)})  # 2.47.0: Company offered only when there are two
    return {
        "builder": builder,
        "clear_href": builder.clear_href,
        "sort_links": sort_links,
        "filtered": bool(flt),
    }


def _type_context(db: Session, flt, scope, sort: str | None, direction: str | None,
                  handback: list[tuple[str, str]], items: list[Asset]) -> dict[str, Any]:
    """2.40.0 (docs/SIDE-PANELS-SPEC.md, design calls 16 to 21): the type strip, from one grouped count through the
    person's scope, and each row's icon (a sprite symbol id from category_icons, never from the request)."""
    registry = category_service.registry(db)
    sort = sort if sort in SORT_FIELDS else ""
    direction = direction if direction in ("asc", "desc") else ""
    keep = [(k, v) for k, v in (("sort", sort), ("dir", direction if sort else "")) if v] + list(handback)
    return {
        "type_strip": type_strip.build(db, flt, scope, registry, keep, today_utc()),
        "row_icons": {asset.id: category_icons.symbol(category_icons.icon_for(
            registry.icon(asset.category), asset.category, asset.subtype)) for asset in items},
    }


def _row_context(db: Session, items: list[Asset], tools_filter=sightings.ToolFilter()) -> dict[str, Any]:
    """Per row on this page: the tool marks for the tools that are switched on, and the health from the
    vulnerability and end-of-support counts where a tool reported them (2.25.0). Fixed statements for any
    page size: the switched-on tools, sightings.for_assets (two) and device_security.health_for_assets (one)."""
    from app.connectors.display import CONNECTOR_ICONS, CONNECTOR_LOGOS, MICROSOFT_KINDS

    ids = [asset.id for asset in items]
    query = db.query(Integration.kind).filter(Integration.enabled.is_(True))
    if tools_filter.company_id is not None:
        query = query.filter(Integration.company_id == tools_filter.company_id)
    enabled = {kind for (kind,) in query}
    tools = [kind for kind in constants.CONNECTOR_KINDS if kind in enabled]
    seen = (sightings.for_assets(db, ids, tools_filter.compared_at, company_id=tools_filter.company_id)
            if tools and ids else {})
    marks: dict[int, list[dict[str, str | None]]] = {}
    for asset_id in ids:
        found = seen.get(asset_id, {})
        row: list[dict[str, str | None]] = []
        for kind in tools:
            sighting = found.get(kind)
            state = sighting.state if sighting is not None else sightings.STATE_NEVER
            label = sightings.TOOL_LABELS[kind]
            when = (sighting.activity_at or sighting.listed_at) if sighting is not None else None
            if state == sightings.STATE_SEEN:
                tone, text = "", f"Seen by {label}"
                detail = f"Seen by {label} · {when.strftime('%d %b %Y, %H:%M UTC')}" if when else text
            elif state == sightings.STATE_NOT_RECENT:
                tone, text = "is-missing", f"Not seen by {label} within its period"
                detail = (f"Not seen by {label} within {sighting.period_days} days · last seen {when.strftime('%d %b %Y')}"
                          if sighting is not None and when else text)
            elif state == sightings.STATE_RETIRED:
                tone, text = "is-off", f"Reported as retired by {label}"
                detail = text
            else:
                tone, text = "is-off", f"Never seen by {label}"
                detail = text
            logo = CONNECTOR_LOGOS.get(kind) if kind not in MICROSOFT_KINDS else None
            icon_name = None if logo else CONNECTOR_ICONS.get(kind)
            row.append({
                "kind": kind, "letter": TOOL_LETTERS[kind], "logo": logo, "icon": icon_name,
                "tone": tone, "text": text, "detail": detail,
            })
        marks[asset_id] = row
    health = device_security.health_for_assets(db, ids) if ids else {}
    tool_legend = [
        {
            "letter": TOOL_LETTERS[kind],
            "label": sightings.TOOL_LABELS[kind],
            "logo": CONNECTOR_LOGOS.get(kind) if kind not in MICROSOFT_KINDS else None,
            "icon": None if kind in CONNECTOR_LOGOS and kind not in MICROSOFT_KINDS else CONNECTOR_ICONS.get(kind),
        }
        for kind in tools
    ]
    return {
        "enabled_tools": enabled,
        "tool_columns": [(TOOL_LETTERS[kind], sightings.TOOL_LABELS[kind]) for kind in tools],
        "tool_legend": tool_legend,
        "tool_marks": marks,
        "health": health,
    }


def _alert_context(request: Request, user: User, flt) -> dict[str, Any]:
    """Email alert filter hand-back (2.17.0), provided by Intelligence when active."""
    from app.platform import extensions

    fn = extensions.load().capability("reporting.alert_filter_context")
    if callable(fn):
        return fn(request, user, flt)
    return dict(alert_param="", alert_filter_link=None)


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

@router.get("/assets/new")
def new_asset_page(
    request: Request,
    category: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    values = {"category": category} if category and category_service.registry(db).is_active(category) else {}
    if companies.several(db):  # 3.19.1 (#851): a new asset defaults to the company of the person adding it
        values["company_id"] = str(user.company_id)
    return render(
        request,
        "asset_form.html",
        nav="assets",
        title="New asset",
        form_action="/assets/new",
        back_url="/assets",
        submit_label="Create asset",
        **_form_context(db, user, values, []),
    )


@router.post("/assets/new")
def create_asset(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
    values: dict[str, list[str]] = Depends(form_values),
) -> Response:
    form = _join_tags(form, values)
    if form.get("_switch_category") == "1":
        reg = category_service.registry(db)
        if not reg.is_active(form.get("category") or ""):
            form.pop("category", None)
        return render(
            request,
            "asset_form.html",
            nav="assets",
            title="New asset",
            form_action="/assets/new",
            back_url="/assets",
            submit_label="Create asset",
            **_form_context(db, user, form, []),
        )
    settings = request.app.state.settings
    asset = Asset(company_id=user.company_id)  # #851: the person's own company, never the first one
    errors = _apply_editor_form(db, user, asset, form, settings)
    company = _chosen_company(db, user, form, errors)  # 2.47.0: the company the form chose, if the field is there
    errors.extend(register_conflicts.check_people(db, asset, company))
    if errors:
        db.rollback()
        return render(
            request,
            "asset_form.html",
            nav="assets",
            title="New asset",
            form_action="/assets/new",
            back_url="/assets",
            submit_label="Create asset",
            **_form_context(db, user, form, errors),
        )
    if company is not None:
        asset.company_id = company.id
    asset.asset_tag = asset_service.next_asset_tag(db, asset.category)
    db.add(asset)
    db.flush()
    audit.record(
        db,
        user.email,
        "create",
        "asset",
        asset.id,
        f"Created {asset.asset_tag} ({asset.name})",
        changes=audit.diff({}, asset_service.asset_snapshot(asset)),
    )
    db.commit()
    request.session["flash"] = f"Asset {asset.asset_tag} created."
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)


# ---------------------------------------------------------------------------
# Detail (tabs)
# ---------------------------------------------------------------------------

def custom_detail_rows(db: Session, asset: Asset) -> list[dict]:
    """The Overview group "Additional fields" (1.5.0): the active fields that apply to this
    asset's category, with their display values (empty for "Not set", as the template says).

    Values of inactive fields are not listed: only what custom_fields.active_fields returns.
    """
    stored = custom_fields.values_of(asset)
    rows = []
    for field in custom_fields.active_for(db, asset.category):
        text = custom_fields.display_value(db, field, stored.get(field.key))
        rows.append(
            {
                "key": field.key,
                "label": field.label,
                "text": text,
                # The service only stores an absolute http(s) URL (or nothing), so a value of
                # a url field is safe to turn into a link.
                "url": text if field.type == "url" else "",
                "multiline": field.type == "long_text",
            }
        )
    return rows


def _missing_since(db: Session, asset: Asset, kind: str) -> datetime | None:
    """When this source last reported the asset if it is now past the grace period, else None.

    None when the asset has no records from the source, the source is not set up, or it still
    reports the asset. The review page and the asset page share source_presence's rules so they can
    never disagree about which machines or devices are gone; from 2.12.0 this asks about the one
    asset (source_presence.missing_since) instead of listing the whole estate three times, and from
    3.19.1 (#852) it answers for the connection that reported the asset."""
    if not any(record.source == kind for record in asset.source_records):
        return None
    return source_presence.missing_since(db, asset, kind)


def _may_review_missing(db: Session, user: User | None, kind: str) -> bool:
    """Whether ``user`` can open the "No longer in" review (#853), by that page's own rules: Editors and Admins, or a
    custom role its route rule allows, with view on assets."""
    if user is None or not permissions.can(db, user, "assets"):
        return False
    grants = permissions.grants_of(db, user)
    if grants is None:
        return user.role in ("editor", "admin")
    return permissions.allows(grants, "GET", f"/integrations/{kind}/missing", "editor")


def _cm_date(value: object) -> str | None:
    """An ISO 8601 string as 18 Nov 2026, or None when it does not parse (left out then)."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return fmt_date(parsed)


def _configmgr_facts(records) -> dict[int, list[tuple[str, str]]]:
    """Display facts for Configuration Manager source records, keyed by record id (2.5.0).

    Built here so the template only loops; each fact appears only when present in the
    record's payload["extra"], and a date string that does not parse is left out."""
    facts: dict[int, list[tuple[str, str]]] = {}
    for record in records:
        if record.source != "configmgr":
            continue
        extra = (record.payload or {}).get("extra") or {}
        rows: list[tuple[str, str]] = []
        if extra.get("client_version"):
            rows.append(("Client version", str(extra["client_version"])))
        activity = extra.get("client_active")
        if activity == "active":
            rows.append(("Client activity", "Active"))
        elif activity == "inactive":
            rows.append(("Client activity", "Inactive"))
        for key, label in (
            ("last_active", "Last active"),
            ("last_policy_request", "Last policy request"),
            ("last_hardware_scan", "Last hardware inventory"),
        ):
            shown = _cm_date(extra.get(key))
            if shown is not None:
                rows.append((label, shown))
        for key, label in (
            ("domain", "Domain"),
            ("ad_site", "Active Directory site"),
            ("vm_host", "Virtual machine host"),
        ):
            if extra.get(key):
                rows.append((label, str(extra[key])))
        if extra.get("resource_id") is not None:
            rows.append(("Resource ID", str(extra["resource_id"])))
        facts[record.id] = rows
    return facts


AZURE_RESOURCE_LABELS = {"vm": "Virtual machine", "arc": "Arc-enabled server"}


def _azure_facts(records) -> dict[int, list[tuple[str, str]]]:
    """Display facts for Azure source records, keyed by record id (2.6.0).

    Built here so the template only loops; each fact appears only when present in the
    record's payload["extra"], and a date string that does not parse is left out."""
    facts: dict[int, list[tuple[str, str]]] = {}
    for record in records:
        if record.source != "azure":
            continue
        extra = (record.payload or {}).get("extra") or {}
        rows: list[tuple[str, str]] = []
        resource = AZURE_RESOURCE_LABELS.get(str(extra.get("kind") or ""))
        if resource is not None:
            rows.append(("Azure resource", resource))
        for key, label in (
            ("subscription_id", "Subscription"),
            ("resource_group", "Resource group"),
            ("location", "Location"),
            ("vm_size", "Size"),
        ):
            if extra.get(key):
                rows.append((label, str(extra[key])))
        power = extra.get("power_state")
        if power:
            text = str(power)
            rows.append(("Power state", text[:1].upper() + text[1:]))
        if extra.get("image"):
            rows.append(("Image", str(extra["image"])))
        for key, label, is_date in (
            ("created", "Created", True),
            ("arc_kind", "Arc kind", False),
            ("status", "Arc agent status", False),
            ("last_status_change", "Last status change", True),
            ("agent_version", "Arc agent version", False),
            ("domain", "Domain", False),
        ):
            if not extra.get(key):
                continue
            shown = _cm_date(extra[key]) if is_date else str(extra[key])
            if shown:
                rows.append((label, shown))
        tags = extra.get("tags")
        if isinstance(tags, list):
            joined = "; ".join(str(tag) for tag in tags if str(tag).strip())
            if joined:
                rows.append(("Tags", joined))
        for key, label in (("vm_id", "VM ID"), ("resource_id", "Resource ID")):
            if extra.get(key):
                rows.append((label, str(extra[key])))
        facts[record.id] = rows
    return facts


def _software_posture_context(db: Session, asset: Asset, tab: str, security: dict) -> dict:
    """The posture card (Overview only): rollups and links, and the tools that write rollups with their on-switch."""
    if tab != "overview":
        return {"software_card": software_posture.Card(), "posture_tools": {}, "posture_labels": {}}
    providers = software_posture.providers()
    tools: dict[str, bool] = {}
    if providers:
        for kind, enabled in (db.query(Integration.kind, Integration.enabled)
                              .filter(Integration.kind.in_(providers),
                                      Integration.company_id == asset.company_id).all()):
            tools[kind] = tools.get(kind, False) or bool(enabled)
    return {"software_card": software_posture.card(db, asset, security), "posture_tools": tools,
            "posture_labels": {kind: software_posture.label(kind) for kind in software_posture.link_sources()}}


def _asset_verdict_context(db: Session, asset: Asset, user: User | None, checkout_open, tool_rows, security_summary,
                           today: date, *, can_edit: bool = False, can_confirm: bool = False) -> dict:
    """The verdict sentences of the asset page (X4): the verdict's own sentences, then one per current suggestion on
    this asset (its why and its step), then Missing since. A Sentence carries no link, so the links are a list the
    template shows beside the verdict: one "See suggestions" per check, and the stock-take's results."""
    sentences = [s for s in verdict_service.asset_verdict(asset, checkout_open, tool_rows, security_summary, today,
                                                         fmt_date)
                 if s != verdict_service.QUIET]
    links: list[tuple[str, str]] = []
    from app.collaboration.services import suggestion_rules

    found = suggestions.for_asset(db, user, asset, today) if user is not None else []
    own = list(sentences)
    for s in found:
        text = s.why if (not s.step or s.step in s.why) else f"{s.why} {s.step}"
        sentences.append(verdict_service.Sentence(text, "warn"))
    for check in dict.fromkeys(s.check for s in found):  # one link per rule, in the order shown
        label = suggestion_rules.rule_label(check).lower()
        links.append((f"See suggestions for {label}", f"/suggestions?check={check}"))
    missing = None
    if asset.missing_since is not None:
        when = fmt_date(asset.missing_since)
        if asset.missing_stock_take_id is not None:
            take = asset.missing_stock_take_id
            sentences.append(verdict_service.Sentence(f"Missing since {when} (stock-take {take}).", "warn"))
            links.append((f"See historical count {take}", f"/reports/historical-counts/{take}"))
            missing = (f"Missing since {when} (stock-take {take}).", f"/reports/historical-counts/{take}")
        else:
            sentences.append(verdict_service.Sentence(f"Missing since {when}.", "warn"))
            missing = (f"Missing since {when}.", "")
    # DDR-025: the same findings as rows with one action each, for the Overview's Needs attention.
    rows = asset_overview.attention(asset, own, [(f"{s.why} {s.step}", s.check) for s in found], missing,
                                    can_edit=can_edit, can_confirm=can_confirm)
    return {"verdict": sentences or [verdict_service.QUIET], "verdict_links": links, "attention": rows}


def _overview_context(db: Session, asset: Asset, today: date, checkout_open) -> dict:
    """DDR-025: the summary sentences and the life line of the Overview's two layouts."""
    return {
        "overview_summary": asset_overview.summary(asset, category_service.registry(db).label(asset.category), checkout_open.recipient_name if checkout_open else None),
        "life_events": asset_overview.life(asset, today, fmt_date),
        "life_compact": asset_overview.life(asset, today, fmt_date, compact=True),
        "life_answer": asset_overview.life_answer(asset, today, constants.LIFECYCLE_STAGES),
    }


def _detail_context(
    db: Session,
    asset: Asset,
    tab: str,
    error: str | None = None,
    user: User | None = None,
    entitlement_state: Any = None,
) -> dict:
    # Each tab's heavy lists are read only when that tab is shown (2.12.0 review fix): the page used
    # to load the asset's whole audit history and 500 other assets on every visit to any tab.
    links_out = links_in = other_assets = []
    linked = linked_records.access(db, user, asset)  # #903: the kinds of linked record this reader may view
    if tab == "relationships":
        links_out, links_in = linked_records.asset_links(db, user, asset, linked)
    contracts = linked_records.contracts(db, user, asset, linked) if tab == "contracts" else []
    freshness_rows = []
    records = []
    if user is not None and asset.company_id == user.company_id and tab in ("overview", "discovery"):
        freshness_rows = freshness.for_user(db, user, asset_id=asset.id)
        connections = {(row.integration_id, row.kind) for row in freshness_rows}
        # Keep historical records when the original connection has been deleted.
        records = sorted((r for r in asset.source_records
                          if r.integration_id is None or (r.integration_id, r.source) in connections),
                         key=lambda r: (r.last_seen is None, r.last_seen or date.min))
    events, events_total = [], 0
    if tab == "history":
        history = db.query(AuditEvent).filter(AuditEvent.entity_type == "asset", AuditEvent.entity_id == asset.id)
        history = linked_records.visible_history(history, asset, scope_for(user))
        events = history.order_by(AuditEvent.id.desc()).limit(MAX_HISTORY_EVENTS).all()
        events_total = history.count() if len(events) == MAX_HISTORY_EVENTS else len(events)
        events = linked_records.history(events, linked)
    checkout_open = checkouts.open_checkout(db, asset.id)
    security_summary = device_security.for_asset(db, asset.id)
    tool_rows = (sightings.asset_rows(db, asset.id, company_id=user.company_id)
                 if user is not None and user.company_id == asset.company_id else [])
    today = today_utc()
    can_edit = user is not None and permissions.can(db, user, "assets", "edit")
    confirm_role = (confirmations.owner_role(db, asset, user) if user is not None
                    and asset.lifecycle_stage not in constants.INACTIVE_STAGES else None)
    from app.platform import extensions
    from app.register.services import provenance

    ext = extensions.load()
    user_scope = scope_for(user)
    show_people = user is not None and permissions.can(db, user, "people")
    falcon_observations = ()
    if (tab == "overview" and user is not None and user.role != "staff"
            and user.company_id == asset.company_id and entitlements.active_can_read(entitlements.INTELLIGENCE)
            and any(row.sighting.kind == "crowdstrike" and row.sighting.records for row in tool_rows)):
        read_sensor = ext.capability("connectors.falcon_for_asset")
        if callable(read_sensor):
            try:
                falcon_observations = read_sensor(db, user, asset.id)
            except PermissionError:
                pass  # Asset access can survive losing permission to read sensor evidence.
    mini_graph_fn = ext.capability("explorer.build_mini_graph")
    mini_graph = (
        mini_graph_fn(db, user_scope, "asset", asset.id, company_id=user.company_id)
        if callable(mini_graph_fn) and user is not None and tab == "overview"
        else None
    )

    raw_field_evidence: dict[str, Any] = {}
    asset_reliability = None
    if user is not None and asset.company_id == user.company_id and tab == "overview":
        inspect_fn = ext.capability("reconcile.inspect_field_evidence")
        if callable(inspect_fn):
            raw_field_evidence = inspect_fn(db, asset, records=records) or {}
        assess_fn = ext.capability("reconcile.assess_reliability")
        if callable(assess_fn):
            asset_reliability = assess_fn(db, asset, records=records, field_evidence=raw_field_evidence)

    field_evidence_map = (
        {k: v for k, v in raw_field_evidence.items() if show_people or k not in asset_service.PERSON_FIELDS}
        if raw_field_evidence
        else {}
    )
    field_provenance_map = provenance.build_asset_provenance(asset, records)
    if not show_people:
        for person_field in asset_service.PERSON_FIELDS:
            field_provenance_map.pop(person_field, None)

    visible_conflicting_fields = (
        tuple(
            f
            for f in asset_reliability.conflicting_fields
            if show_people or f not in asset_service.PERSON_FIELDS
        )
        if asset_reliability is not None
        else ()
    )
    can_queue_field_conflicts = bool(
        can_edit
        and user is not None
        and asset.company_id == user.company_id
        and not asset.merged_into_asset_id
        and user_scope.tag_limit is None
        and bool(visible_conflicting_fields)
        and entitlements.active_can_write(entitlements.INTELLIGENCE)
    )
    can_manage_field_priorities = bool(
        user is not None
        and user.role == "admin"
        and asset.company_id == user.company_id
        and user_scope.tag_limit is None
    )

    ext_panels: dict[str, Any] = {
        "directory_app": None,
        "sharepoint_site": None,
        "mailbox": None,
    }
    ext_panels.update(
        extensions.load().record_context(
            "asset",
            entitlements=entitlement_state,
            db=db,
            asset=asset,
            user=user,
        )
    )
    stages = (disposal_service.asset_page_context(db, asset, can_edit) if tab == "overview" else {})
    moves_card = moves.card_context(db, asset, user) if tab == "overview" and linked.operations else None
    if stages:
        stages["lc_history"] = linked_records.stage_history(stages["lc_history"], moves_card, linked)
    ext_panels = linked_records.mailbox_panel(db, user, asset, linked, ext_panels)
    return {
        **_tag_context(db, asset.id),  # 2.44.0: tags added by rules, shown marked
        **ext_panels,
        **stages,  # 3.13.0 (#201, #204, #194): stage history, disposal evidence, Receive
        # Record header (2.26.0): plain sentences from the facts below, most important first; X4 adds the suggestions
        # and Missing since, with their links beside the verdict.
        **_asset_verdict_context(db, asset, user, checkout_open, tool_rows, security_summary, today,
                                 can_edit=can_edit, can_confirm=confirm_role is not None),
        **(_overview_context(db, asset, today, checkout_open) if tab == "overview" else {}),  # DDR-025
        "asset": asset,
        "asset_notes": linked_records.notes(asset, linked),
        "field_provenance_map": field_provenance_map,
        "field_evidence_map": field_evidence_map,
        "asset_reliability": asset_reliability,
        "can_queue_field_conflicts": can_queue_field_conflicts,
        "can_manage_field_priorities": can_manage_field_priorities,
        "mini_graph": mini_graph,
        "triage_can_assign": can_edit and not asset.merged_into_asset_id,
        "company_name": _company_name(db, asset),  # 2.47.0: the Overview's Company line, with two companies only
        "tab": tab,
        "error": error,
        "custom_rows": custom_detail_rows(db, asset),
        "links_out": links_out,
        "links_in": links_in,
        "connector_labels": (extensions.load().capability("links.connector_labels") or (lambda: {}))(),  # 2.42.0: "Made by vCenter" on the Relationships tab
        "contracts": contracts,
        "records": records,
        "matched_on_labels": constants.MATCHED_ON_LABELS,  # #537: the Discovery tab's "Matched on" note
        # Owner confirmation (2.9.0): who may confirm, how often, and the record of confirmations.
        "confirm_role": confirm_role,
        "confirm_months": confirmations.months_for(asset, confirmations.category_months(db), confirmations.load(db)),
        "confirm_history": confirmations.history(db, asset.id, 10),
        # Laptop check-out (2.10.0): the open record, the history and, for editors, the people to choose from.
        "checkout_open": checkout_open,
        "checkout_history": checkouts.history(db, asset.id),
        "checkout_people": (checkouts.recipients(db, asset) if user is not None and tab == "checkout"
                            and permissions.can(db, user, "assets", "edit")
                            and permissions.can(db, user, "people", "view") else []),
        "checkout_ask_default": checkouts.require_acceptance_default(db),
        "checkout_via_labels": checkouts.VIA_LABELS,
        "repairs_card": (repairs.card_context(db, asset)
                         if tab == "overview" and linked.operations and modules.enabled(db, "repairs") else None),
        "moves_card": moves_card,  # 3.13.0 (#205, #206)
        "return_conditions": constants.RETURN_CONDITIONS,  # 3.13.0 (#202): the condition asked for on return
        # Vulnerability and end-of-life summary (2.11.0): latest counts per tool, keyed "tenable" / "defender".
        "falcon_observations": falcon_observations,
        "security_summary": security_summary,
        "not_a_device": sightings.not_a_device(db, asset.category),  # #628: no device cards on a SaaS or a record
        "security_tools": {kind: bool(enabled) for kind, enabled in db.query(
                           Integration.kind, func.bool_or(Integration.enabled))
                           .filter(
                               Integration.kind.in_(device_security.SOURCES),
                               Integration.company_id == asset.company_id,
                           )
                           .group_by(Integration.kind).all()},
        # 3.10.0 (#520 Slice 1C): the Endpoint software and posture card; the tools come from their manifests.
        **_software_posture_context(db, asset, tab, security_summary),
        "today": today,  # the date fields' default (review fix: W5 defaulted them to old dates)
        # Joiners and leavers (2.13.0): leavers who still hold this asset, on the Overview tab only.
        "leaver_flags": leavers.asset_flags(db, asset) if tab == "overview" else [],
        "tool_rows": tool_rows,
        "freshness_rows": freshness_rows,
        "tool_letters": TOOL_LETTERS,  # the health panel's tool marks (2.26.0)
        "due_soon_days": confirmations.DUE_SOON_DAYS,  # the health panel's review row, as on My items
        # Wave 16: dated coverage policy exceptions for this asset (same company only).
        "coverage_exclusions": (
            _cov_exclusions(db, asset.id, user)
            if callable(_cov_exclusions := extensions.load().capability("reporting.asset_coverage_exclusions"))
            else []
        ),
        "configmgr_facts": _configmgr_facts(records),
        "azure_facts": _azure_facts(records),
        **{f"{kind}_missing_since": _missing_since(db, asset, kind) for kind in source_presence.SOURCE_LABELS},
        **{f"{kind}_missing_review": _may_review_missing(db, user, kind) for kind in source_presence.SOURCE_LABELS},
        "events": events,
        "events_total": events_total,
        "other_assets": other_assets,
        "requests": linked_records.requests(db, user, asset, linked) if tab == "overview" else [],
    }


@router.get("/assets/quick-owners")
def quick_owners_list(
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    """Bounded active owner options for the DDR-031 triage drawer quick-assign control."""
    people = (
        db.query(User.id, User.display_name)
        .filter(User.company_id == user.company_id, User.is_active.is_(True))
        .order_by(User.display_name, User.id)
        .limit(200)
        .all()
    )
    return JSONResponse({"owners": [{"id": pid, "name": name} for pid, name in people]})


@router.post("/assets/{asset_id}/quick-owner")
def quick_assign_owner(
    request: Request,
    asset_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    """Allow-listed CSRF quick-assign owner action from the DDR-031 triage quick-inspect sheet."""
    asset = _get_asset_or_404(db, asset_id, user)
    if asset.merged_into_asset_id:
        return JSONResponse({"ok": False, "error": "Merged assets cannot be reassigned."}, status_code=422)
    raw_owner = (form.get("person") or form.get("owner_id") or "").strip()
    new_owner: User | None = None
    if raw_owner:
        owner_id = parse_id(raw_owner)
        if owner_id is None:
            return JSONResponse({"ok": False, "error": "Choose a valid person."}, status_code=422)
        new_owner = (
            db.query(User)
            .filter(User.id == owner_id, User.company_id == asset.company_id, User.is_active.is_(True))
            .one_or_none()
        )
        if new_owner is None:
            return JSONResponse({"ok": False, "error": "That person is not active in this company."}, status_code=422)

    old = asset_service.asset_snapshot(asset)
    had_owner = bool(asset.owner_id is not None or (asset.owner_group or "").strip())
    asset.owner_id = new_owner.id if new_owner is not None else None
    if new_owner is not None and not had_owner:
        from app.collaboration.services import confirmations

        confirmations.apply_initial_grace(db, asset)
    attrs = dict(asset.attributes or {})
    field_sources = dict(attrs.get("field_sources") or {})
    if new_owner is not None:
        field_sources["owner_id"] = "manual"
        attrs["field_sources"] = field_sources
    else:
        field_sources.pop("owner_id", None)
        if field_sources:
            attrs["field_sources"] = field_sources
        else:
            attrs.pop("field_sources", None)
    for mark_key in asset_service.SYNCED_OWNER_MARKS:
        attrs.pop(mark_key, None)
    asset.attributes = attrs or None
    changes = audit.diff(old, asset_service.asset_snapshot(asset))
    if changes:
        audit.record(db, user.email, "update", "asset", asset.id, f"Assigned owner on {asset.asset_tag}", changes=changes)
    db.commit()

    owner_name = new_owner.display_name if new_owner is not None else (asset.owner_group or "No owner")
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse({
            "ok": True,
            "asset_id": asset.id,
            "owner_id": asset.owner_id,
            "owner_name": owner_name,
        })
    request.session["flash"] = f"Updated owner for {asset.asset_tag}."
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)


@router.post("/assets/{asset_id}/release-override")
def release_asset_manual_override(
    request: Request,
    asset_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    """Explicitly release a manual override pin on one field so connectors can refresh it again (Wave 14, #638)."""
    from app.register.services.search_scope import scope_for

    asset = (
        scope_for(user)
        .restrict("asset", db.query(Asset).filter(Asset.id == asset_id))
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    if asset.merged_into_asset_id is not None:
        request.session["flash"] = "Merged assets cannot be edited."
        return RedirectResponse(f"/assets/{asset.id}", status_code=303)
    field = (form.get("field") or form.get("field_name") or "").strip()
    if field in asset_service.PERSON_FIELDS and not permissions.can(db, user, "people"):
        raise HTTPException(403, asset_service.PEOPLE_REFUSED)
    try:
        released = asset_service.release_manual_override(db, asset, field, user)
    except ValueError:
        request.session["flash"] = "Choose a supported field to release."
        return RedirectResponse(f"/assets/{asset.id}", status_code=303)
    if released:
        db.commit()
        request.session["flash"] = (
            f"Released manual override for {field.replace('_', ' ')} on {asset.asset_tag}. "
            "Connectors can now update this field on the next sync."
        )
    else:
        request.session["flash"] = f"{field.replace('_', ' ').capitalize()} is not pinned as a manual override."
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)


@router.get("/assets/{asset_id}")
def asset_detail(
    request: Request,
    asset_id: int,
    tab: str = "overview",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    asset = _get_asset_or_404(db, asset_id, user)
    went = asset_merge.visible_survivor(db, asset)  # #537: a merged-away asset's page is the survivor's
    if went is not None:
        request.session["flash"] = f"{asset.asset_tag} was merged into {went.asset_tag}."
        return RedirectResponse(f"/assets/{went.id}", status_code=303)
    if (tab not in DETAIL_TABS or (tab == "checkout" and not modules.enabled(db, "checkouts"))  # 3.10.0 (#520)
            or (tab == "contracts" and not permissions.can(db, user, "contracts"))):  # #903
        tab = "overview"
    context = _detail_context(db, asset, tab, user=user, entitlement_state=entitlements.current(request))
    if tab in ("discovery", "history"):
        context["separation"] = asset_merge.separation(db, asset, user)
    if tab == "relationships" and permissions.can(db, user, "assets", "edit"):
        context.update(link_picker.assets_for(db, user, request.query_params, source=asset))
    context.update(discussion.thread_context(db, request, user, "asset", asset.id, history_card=True,
                                             events=context["events"] if tab == "history" else None))
    # DDR-025: Summary or Timeline, chosen with ?layout= and remembered for this browser.
    layout, remember = asset_overview.choose_layout(request.query_params.get("layout"),
                                                    request.cookies.get(asset_overview.COOKIE))
    response = render(request, "asset_detail.html", nav="assets", asset_layout=layout, **context)
    if remember:
        _remember_layout(request, response, layout)
    return response


def _remember_layout(request: Request, response: Response, layout: str) -> None:
    response.set_cookie(asset_overview.COOKIE, layout, max_age=asset_overview.COOKIE_MAX_AGE, httponly=True,
                        samesite="lax", secure=request.url.scheme == "https", path="/")


@router.post("/account/asset-layout")
def save_asset_layout(
    request: Request,
    user: User = Depends(user_dep("viewer")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    """The account menu's Asset page choice (DDR-025): remember the layout and go back."""
    layout = form.get("layout")
    response = RedirectResponse(asset_overview.safe_next(form.get("next")), status_code=303)
    if layout in asset_overview.LAYOUTS:
        _remember_layout(request, response, layout)
    return response


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------

@router.get("/assets/{asset_id}/edit")
def edit_asset_page(
    request: Request,
    asset_id: int,
    category: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    asset = _get_asset_or_404(db, asset_id, user)
    initial = _with_rendered(_asset_to_form(asset, db))
    if category and (category_service.registry(db).is_active(category) or category == asset.category):
        initial["category"] = category
    return render(
        request,
        "asset_form.html",
        nav="assets",
        title=f"Edit {asset.asset_tag}",
        form_action=f"/assets/{asset.id}/edit",
        back_url=f"/assets/{asset.id}",
        submit_label="Save changes",
        **_form_context(db, user, initial, [], asset_id=asset.id),
    )


@router.post("/assets/{asset_id}/edit")
def update_asset(
    request: Request,
    asset_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
    values: dict[str, list[str]] = Depends(form_values),
) -> Response:
    form = _join_tags(form, values)
    if form.get("_switch_category") == "1":
        asset = _get_asset_or_404(db, asset_id, user)
        reg = category_service.registry(db)
        chosen_cat = form.get("category") or ""
        if not (reg.is_active(chosen_cat) or chosen_cat == asset.category):
            form["category"] = asset.category
        return render(
            request,
            "asset_form.html",
            nav="assets",
            title=f"Edit {asset.asset_tag}",
            form_action=f"/assets/{asset.id}/edit",
            back_url=f"/assets/{asset.id}",
            submit_label="Save changes",
            **_form_context(db, user, form, [], asset_id=asset.id),
        )
    asset = register_conflicts.lock_asset(db, asset_id, user.company_id)
    if form.get("revision") != register_conflicts.asset_etag(asset).strip('"'):
        current = _asset_to_form(asset, db)
        if not permissions.can(db, user, "people"):
            for key in asset_service.person_values(db, asset):
                current.pop(key, None)
        differences = [(name.replace("_", " ").capitalize(), value, form[name])
                       for name, value in current.items() if name in form and form[name] != value]
        return render(request, "asset_conflict.html", status_code=409, nav="assets",
                      asset=asset, differences=differences)
    settings = request.app.state.settings
    old = asset_service.asset_snapshot(asset)
    errors = _apply_editor_form(db, user, asset, form, settings)
    company = _chosen_company(db, user, form, errors)  # 2.47.0: absent with one company, so the company stays put
    errors.extend(register_conflicts.check_people(db, asset, company))
    if errors:
        db.rollback()
        return render(
            request,
            "asset_form.html",
            nav="assets",
            title=f"Edit {asset.asset_tag}",
            form_action=f"/assets/{asset.id}/edit",
            back_url=f"/assets/{asset.id}",
            submit_label="Save changes",
            **_form_context(db, user, form, errors, asset_id=asset.id),
        )
    if company is not None and company.id != asset.company_id:
        companies.move_asset(db, asset, company.id, user.email)  # audits the move itself (design call 5)
    changes = audit.diff(old, asset_service.asset_snapshot(asset))
    if changes:  # a re-post of unchanged values must not pollute the audit trail (as update_request)
        audit.record(db, user.email, "update", "asset", asset.id, f"Updated {asset.asset_tag}", changes=changes)
    db.commit()
    request.session["flash"] = f"Asset {asset.asset_tag} updated."
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)


# ---------------------------------------------------------------------------
# Delete, review, links
# ---------------------------------------------------------------------------

@router.get("/assets/{asset_id}/delete")
def delete_asset_page(
    request: Request,
    asset_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin", unlimited=False)),
) -> Response:
    """The confirmation page behind Delete asset in the header's More menu (DDR-013)."""
    asset = _get_asset_or_404(db, asset_id, user)
    return render(request, "asset_delete.html", nav="assets", title=f"Delete {asset.asset_tag}", asset=asset)


@router.post("/assets/{asset_id}/delete")
def delete_asset(
    request: Request,
    asset_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin", unlimited=False)),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    asset = _get_asset_or_404(db, asset_id, user)
    force = str(form.get("force") or "") == "1"
    refusal = None
    if db.query(AssetCheckout.id).filter(AssetCheckout.asset_id == asset.id).first() is not None:
        # Check-out records are the evidence for ISO/IEC 27002 5.11 (return of assets): who held the
        # device, what they accepted and when it came back. Deleting the asset would delete them
        # with it (2.12.0 review fix), so such an asset is kept as disposed or retired instead.
        refusal = ("This asset has check-out records, which are kept as evidence of who held it. "
                   "Mark it disposed or retired instead of deleting it.")
    elif asset.lifecycle_stage not in ("disposed", "retired") and not force:
        refusal = "Only disposed or retired assets can be deleted without the force option."
    if refusal:
        return render(request, "asset_delete.html", nav="assets", title=f"Delete {asset.asset_tag}",
                      asset=asset, error=refusal)
    audit.record(
        db,
        user.email,
        "delete",
        "asset",
        asset.id,
        f"Deleted {asset.asset_tag} ({asset.name})",
        # Snapshot -> {}: the change of a delete is the row's values going to None.
        changes=audit.diff({**asset_service.asset_snapshot(asset), "company_id": asset.company_id}, {}),
    )
    db.delete(asset)
    db.commit()
    request.session["flash"] = f"Asset {asset.asset_tag} deleted."
    return RedirectResponse("/assets", status_code=303)


@router.post("/assets/{asset_id}/review")
def review_asset(
    request: Request,
    asset_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("staff")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    """Confirm the asset is still held (2.9.0: services/confirmations decides who may and records it).

    Staff (2.20.0) may confirm their own assets here; confirmations.owner_role refuses anyone else, and a
    staff account always goes back to /my-assets because it cannot open asset pages. A staff account gets 403
    for an asset that does not exist as for one that is not theirs, so it cannot probe which ids exist."""
    if user.role == "staff":
        asset = db.query(Asset).filter(Asset.id == asset_id, Asset.company_id == user.company_id).one_or_none()
        if asset is None or confirmations.owner_role(db, asset, user) is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
    else:
        asset = _get_asset_or_404(db, asset_id, user)
    try:
        confirmations.confirm(db, asset, user)
    except confirmations.ConfirmationError as exc:
        db.rollback()
        if confirmations.owner_role(db, asset, user) is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role") from None
        request.session["flash"] = str(exc)
        return RedirectResponse("/my-assets" if user.role == "staff" else f"/assets/{asset.id}", status_code=303)
    db.commit()
    request.session["flash"] = f"{asset.asset_tag} confirmed. Next confirmation due {fmt_date(asset.next_review)}."
    back = str(request.query_params.get("next") or "")
    to_portal = back == "/my-assets" or user.role == "staff"
    return RedirectResponse("/my-assets" if to_portal else f"/assets/{asset.id}", status_code=303)


@router.post("/assets/{asset_id}/links")
def add_link(
    request: Request,
    asset_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    asset = _get_asset_or_404(db, asset_id, user)
    to_raw = str(form.get("to_asset_id") or "").strip()
    relation = str(form.get("relation") or "").strip()

    errors: list[str] = []
    target: Asset | None = None
    if parse_id(to_raw) is None:
        errors.append("Choose the asset to link to.")
    elif parse_id(to_raw) == asset.id:
        errors.append("An asset cannot be linked to itself.")
    else:
        target = db.get(Asset, parse_id(to_raw)) if parse_id(to_raw) else None
        if (target is None or target.company_id != asset.company_id or user.company_id != asset.company_id
                or target.merged_into_asset_id is not None):
            errors.append("Choose the asset to link to.")
    if relation not in constants.LINK_RELATIONS:
        errors.append("Choose a relation.")

    if target is not None and relation in constants.LINK_RELATIONS:
        existing = (
            db.query(AssetLink)
            .filter(
                AssetLink.from_asset_id == asset.id,
                AssetLink.to_asset_id == target.id,
                AssetLink.relation == relation,
            )
            .first()
        )
        if existing is not None:
            errors.append("That link already exists.")

    if errors:
        return render(
            request,
            "asset_detail.html",
            nav="assets",
            **_detail_context(
                db, asset, "relationships", error="; ".join(errors), user=user,
                entitlement_state=entitlements.current(request),
            ),
            **discussion.thread_context(db, request, user, "asset", asset.id, history_card=True),
        )

    assert target is not None
    link = AssetLink(from_asset_id=asset.id, to_asset_id=target.id, relation=relation)
    db.add(link)
    try:
        db.flush()
    except IntegrityError:
        # The same link added twice at once (a double click): the first one stands (2.12.0).
        db.rollback()
        request.session["flash"] = "That link already exists."
        return RedirectResponse(f"/assets/{asset.id}?tab=relationships", status_code=303)
    audit.record(
        db,
        user.email,
        "link_add",
        "asset",
        asset.id,
        f"Linked {asset.asset_tag} to {target.asset_tag} ({constants.LINK_RELATIONS[relation]})",
        changes={"related_asset_id": [None, target.id]},
    )
    from app.platform import extensions

    mirror = extensions.load().capability("links.mirror_manual_asset_links")
    if callable(mirror):
        mirror(db, asset.id, target.id)  # 3.11.0: the relationship graph too
    db.commit()
    request.session["flash"] = f"Link to {target.asset_tag} added."
    return RedirectResponse(f"/assets/{asset.id}?tab=relationships", status_code=303)


@router.post("/assets/{asset_id}/links/{link_id}/delete")
def delete_link(
    request: Request,
    asset_id: int,
    link_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    from app.platform import extensions

    asset = _get_asset_or_404(db, asset_id, user)
    link = db.get(AssetLink, link_id)
    if link is None or link.from_asset_id != asset.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Link not found")
    if link.made_by:
        # 2.42.0: a connector keeps its own links in step on every sync, so removing one by hand would only last
        # until the next sync. It goes when the connector stops reporting it.
        labels_fn = extensions.load().capability("links.connector_labels")
        labels = labels_fn() if callable(labels_fn) else {}
        label = labels.get(link.made_by, link.made_by)
        request.session["flash"] = (f"{label} made this link and keeps it in step on every sync, so it cannot be "
                                    f"removed here. It goes when {label} no longer reports it.")
        return RedirectResponse(f"/assets/{asset.id}?tab=relationships", status_code=303)
    other = db.get(Asset, link.to_asset_id)
    audit.record(
        db,
        user.email,
        "link_delete",
        "asset",
        asset.id,
        f"Removed link from {asset.asset_tag} to {other.asset_tag if other else link_id}",
        changes={"related_asset_id": [None, link.to_asset_id]},
    )
    db.delete(link)
    db.flush()
    mirror = extensions.load().capability("links.mirror_manual_asset_links")
    if callable(mirror):
        mirror(db, link.from_asset_id, link.to_asset_id)  # 3.11.0: the graph too
    db.commit()
    request.session["flash"] = "Link removed."
    return RedirectResponse(f"/assets/{asset.id}?tab=relationships", status_code=303)
