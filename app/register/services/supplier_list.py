"""Shared suppliers with company-specific, filtered portfolios (DDR-027)."""
from collections import Counter, defaultdict
from dataclasses import replace
from math import ceil
from urllib.parse import urlencode

from fastapi import HTTPException, Response
from sqlalchemy import func, or_

from app import constants
from app.models import Asset, Supplier
from app.platform.services import audit, csvio, permissions
from app.register.services import (
    evidence_lists as lists,
    list_filters,
    list_views,
    supplier_directory,
    supplier_policy as policy,
)
from app.register.services.assets import like_pattern
from app.register.services.search_scope import scope_for

PER_PAGE = 50

EDITOR_EXPORT_COLUMNS = (
    ("website", "Website"),
    ("contact_name", "Contact name"),
    ("contact_email", "Contact email"),
    ("company_number", "Company number"),
    ("processes_personal_data", "Processes personal data"),
    ("dpa_in_place", "Data processing agreement"),
    ("certifications", "Certifications"),
    ("last_review_date", "Last review date"),
    ("grc_reference", "GRC reference"),
    ("notes", "Notes"),
)


def narrowed(profile, selected):
    products = [replace(p, devices=p.devices & selected) for p in profile.products if p.devices & selected]
    # Several publishers can map to one supplier, even on the same product.
    devices = {key: ids & selected for key, ids in profile.publisher_devices.items() if ids & selected}
    publishers = {key: profile.publishers[key] for key in devices}
    links = {key: target for key, target in profile.links.items() if key[0] in publishers}
    labels = {key: label for key, label in profile.link_labels.items() if key in links}
    return replace(profile, products=products, devices=profile.devices & selected,
                   publisher_devices=devices, publishers=publishers, links=links, link_labels=labels,
                   roles=[*profile.roles[:1], *dict.fromkeys(labels.values())],
                   counts=Counter(p.outcome for p in products), exceptions=sum(p.override for p in products))


def parse_roles(params) -> tuple[list[str], str]:
    """Validate optional multi-value ``role`` and ``role_match`` parameters (DDR-027)."""
    if hasattr(params, "getlist"):
        raw_roles = params.getlist("role")
        raw_match = params.getlist("role_match")
    else:
        raw = params.get("role")
        raw_roles = [] if raw is None else ([raw] if isinstance(raw, str) else list(raw))
        m = params.get("role_match")
        raw_match = [] if m is None else ([m] if isinstance(m, str) else list(m))

    chosen: set[str] = set()
    for token in raw_roles:
        value = str(token).strip()
        if not value:
            continue
        if value not in policy.DIRECTORY_ROLES:
            raise HTTPException(400, "Choose a valid supplier role.")
        chosen.add(value)
    selected = [key for key in policy.DIRECTORY_ROLES if key in chosen]

    if len(raw_match) > 1:
        raise HTTPException(400, "Choose Match any or Match all for supplier roles.")
    role_match = (raw_match[0].strip() if raw_match else "") or "any"
    if role_match not in policy.ROLE_MATCHES:
        raise HTTPException(400, "Choose Match any or Match all for supplier roles.")
    return selected, role_match


def role_sets(profiles, shared_keys, delivery: str) -> dict[str, set[str]]:
    """Derive each visible organisation's roles strictly from visible evidence in the active portfolio."""
    roles: dict[str, set[str]] = defaultdict(set)
    for key in shared_keys:
        roles[key].add("supplier")
    for key, profile in profiles.items():
        if delivery == "saas":
            roles[key].add("operator")
        else:
            roles[key].add("publisher")
            for (_, link_role), target_id in profile.links.items():
                if link_role in policy.ROLES:
                    roles[f"s-{target_id}"].add(link_role)
    return roles


def format_roles(roles: set[str]) -> str:
    """Human-readable role summary ordered consistently by DIRECTORY_ROLES."""
    ordered = [label for key, label in policy.DIRECTORY_ROLES.items() if key in roles]
    return ", ".join(ordered) if ordered else "Supplier"


def matches_roles(roles: set[str], selected_roles: list[str], role_match: str) -> bool:
    """DDR-027: Match any by default, Match all when requested, no restriction when empty."""
    if not selected_roles:
        return True
    wanted = set(selected_roles)
    return wanted <= roles if role_match == "all" else bool(roles & wanted)


def _labels_and_defaults(inventory, active_policy):
    labels = {"name": "Name", "role": "Role", "outcome": "Last review outcome"}
    if inventory.allowed():
        labels.update(portfolio="Portfolio", products="Products", devices="Devices", **active_policy.OUTCOMES)
    labels.update(country="Country", criticality="Criticality", next_review="Next review")
    if inventory.allowed():
        labels["assets"] = "Assets"
    # DDR-020: the usual columns fit at 1440 px; Role, Portfolio, Products, Devices and the decision counts stay
    # under Columns.
    moved = {"role", "portfolio", "products", "devices", *active_policy.OUTCOMES}
    defaults = [k for k in labels if k not in moved]
    if inventory.allowed():
        labels["darktrace_last_seen"] = "Last seen by Darktrace"
    return labels, defaults


def _directory_data(db, user, params, q=None, *, resolve_views=True):
    """Single scoped projection shared by /suppliers HTML and /suppliers.csv exports."""
    params = lists.resolve(db, user, "suppliers", params) if resolve_views else list_views.explicit(db, user, "suppliers", params)
    q = params.get("q", q)
    view = supplier_directory.filters(db, user, params)
    inventory = view["scope"]
    profiles = supplier_directory.profiles(db, view)
    ids_filter = lists.matching(db, user, inventory.company, params)
    if ids_filter is not None:
        profiles = {key: narrowed(p, ids_filter) for key, p in profiles.items() if p.devices & ids_filter}
    tab = params.get("tab", "all")
    if tab not in ("all", "approved", "discovered"):
        raise HTTPException(400, "Choose a supplier tab.")
    selected_roles, role_match = parse_roles(params)

    # Search contacts only where the shared supplier page would show them. Combine just the names
    # and keys with visible publisher profiles before paging, then load details for the current page.
    scope = scope_for(user)
    query = db.query(Supplier.id, Supplier.name)
    if ids_filter is not None:
        linked_ids = {tid for p in profiles.values() for tid in p.links.values()}
        direct_ids = db.query(Asset.supplier_id).filter(
            Asset.company_id == inventory.company, Asset.id.in_(ids_filter))
        if linked_ids:
            query = query.filter(or_(Supplier.id.in_(direct_ids), Supplier.id.in_(linked_ids)))
        else:
            query = query.filter(Supplier.id.in_(direct_ids))
    needle = q.strip() if q and q.strip() else None
    if needle:
        pattern = like_pattern(needle)
        names_fields = scope.list_search_fields("supplier")
        query = query.filter(or_(*(getattr(Supplier, n).ilike(pattern, escape=chr(92)) for n in names_fields))
                             if names_fields else False)
    names = {f"s-{row.id}": row.name for row in query}
    shared_keys = (set(names)
                   | {key for key in profiles if key.startswith("s-")}
                   | {f"s-{tid}" for p in profiles.values() for tid in p.links.values()})
    roles_by_key = role_sets(profiles, shared_keys, view["delivery"])

    def _tab_matches(tab_key: str) -> dict[str, str]:
        candidates = dict(names) if tab_key == "all" else {}
        for key, profile in profiles.items():
            if tab_key == "approved" and not (profile.counts["approved"] or profile.counts["conditional"]):
                continue
            if needle and key not in names:
                terms = [profile.name, *profile.publishers.values(), *(p.title for p in profile.products)]
                if not any(needle.casefold() in term.casefold() for term in terms):
                    continue
            candidates[key] = profile.name
        return {
            key: name for key, name in candidates.items()
            if matches_roles(roles_by_key.get(key, set()), selected_roles, role_match)
        }

    by_tab = {tab_key: _tab_matches(tab_key) for tab_key in ("all", "approved", "discovered")}
    matched = by_tab[tab]
    tab_counts = {tab_key: len(items) for tab_key, items in by_tab.items()}
    sorted_keys = sorted(matched, key=lambda k: (matched[k].casefold(), k))
    labels, defaults = _labels_and_defaults(inventory, view["policy"])

    return dict(
        params=params, q=q or "", view=view, inventory=inventory, profiles=profiles, ids_filter=ids_filter,
        tab=tab, selected_roles=selected_roles, role_match=role_match, roles_by_key=roles_by_key,
        matched=matched, tab_counts=tab_counts, sorted_keys=sorted_keys, labels=labels, defaults=defaults,
    )


def _load_rows(db, keys, data, *, include_last_seen=False):
    inventory = data["inventory"]
    profiles = data["profiles"]
    ids_filter = data["ids_filter"]
    matched = data["matched"]
    roles_by_key = data["roles_by_key"]
    view = data["view"]
    params = data["params"]

    ids = [int(key[2:]) for key in keys if key.startswith("s-")]
    shared = {f"s-{s.id}": s for s in db.query(Supplier).filter(Supplier.id.in_(ids))} if ids else {}
    counts = dict(db.query(Asset.supplier_id, func.count(Asset.id))
                  .filter(Asset.supplier_id.in_(ids), supplier_directory.asset_filter(inventory),
                          True if ids_filter is None else Asset.id.in_(ids_filter))
                  .group_by(Asset.supplier_id).all()) if ids else {}

    selection = dict(company_id=inventory.company, context=view["context"], delivery=view["delivery"])
    default_scope = (inventory.company == data["user"].company_id
                     and view["context"] == "internal" and view["delivery"] == "installed")
    dates = None
    if include_last_seen and inventory.allowed():
        from app.register.services import link_evidence
        dates = link_evidence.source_dates(db, inventory)

    rows = []
    for key in keys:
        href = (f"/suppliers/{shared[key].id}" if default_scope and key in shared else
                supplier_directory.profile_url(key, **selection))
        if ids_filter is not None and "expr" in params:
            href += ("&" if "?" in href else "?") + urlencode({"expr": params["expr"]})
        row_roles = roles_by_key.get(key, {"supplier"} if key.startswith("s-") else {"publisher"})
        row = dict(
            key=key,
            name=matched[key],
            href=href,
            supplier=shared.get(key),
            profile=profiles.get(key),
            roles=row_roles,
            role_label=format_roles(row_roles),
        )
        if dates is not None:
            assets = row["profile"].devices if row["profile"] else ()
            row["last_seen"] = max((dates[i]["darktrace"] for i in assets if "darktrace" in dates.get(i, {})),
                                   default=None)
        rows.append(row)
    return rows, counts, selection, default_scope


def context(db, user, params, q=None, page="1", error=None):
    data = _directory_data(db, user, params, q=q, resolve_views=True)
    data["user"] = user
    params = data["params"]
    view = data["view"]
    inventory = data["inventory"]
    tab = data["tab"]
    selected_roles = data["selected_roles"]
    role_match = data["role_match"]
    sorted_keys = data["sorted_keys"]
    labels = data["labels"]
    defaults = data["defaults"]
    total = len(sorted_keys)
    pages = max(1, ceil(total / PER_PAGE))
    try:
        page_number = min(pages, max(1, int(page)))
    except (TypeError, ValueError):
        page_number = 1
    page_keys = sorted_keys[(page_number - 1) * PER_PAGE:page_number * PER_PAGE]

    selection = dict(company_id=inventory.company, context=view["context"], delivery=view["delivery"])
    default_scope = (inventory.company == user.company_id
                     and view["context"] == "internal" and view["delivery"] == "installed")

    def build_pairs(*, current_tab=tab, target_page=1, search=data["q"], company_id=inventory.company,
                    ctx=view["context"], delivery=view["delivery"], roles=selected_roles,
                    match=role_match, include_expr=True, include_columns=True, extra=()):
        pairs: list[tuple[str, str]] = []
        is_default = company_id == user.company_id and ctx == "internal" and delivery == "installed"
        if not is_default:
            pairs.extend([("company_id", str(company_id)), ("context", ctx), ("delivery", delivery)])
        if include_expr and "expr" in params:
            pairs.append(("expr", params["expr"]))
        if include_columns and "columns" in params:
            pairs.append(("columns", params["columns"]))
        if current_tab != "all":
            pairs.append(("tab", current_tab))
        for role_key in roles:
            pairs.append(("role", role_key))
        if len(roles) >= 2 and match == "all":
            pairs.append(("role_match", "all"))
        if target_page > 1:
            pairs.append(("page", str(target_page)))
        if search:
            pairs.append(("q", search))
        pairs.extend(extra)
        return pairs

    def list_url(current=tab, target=1, search=data["q"], **overrides):
        pairs = build_pairs(current_tab=current, target_page=target, search=search, **overrides)
        return "/suppliers" + ("?" + urlencode(pairs) if pairs else "")

    export_base_pairs = build_pairs(include_columns=False)
    full_export_url = "/suppliers.csv" + ("?" + urlencode(export_base_pairs) if export_base_pairs else "")
    clear_url = list_url(
        current=tab,
        search="",
        company_id=user.company_id,
        ctx="internal",
        delivery="installed",
        roles=[],
        match="any",
        include_expr=False,
    )
    all_url = list_url(
        current=tab,
        search="",
        company_id=user.company_id,
        ctx="internal",
        delivery="installed",
        roles=[],
        match="any",
        include_expr=False,
        extra=[("all", "1")],
    )

    controls = (
        lists.model(
            db, user, "suppliers", "/suppliers", params, labels, total,
            required=("name",), defaults=defaults,
            full_export_url=full_export_url, clear_url=clear_url, all_url=all_url,
        )
        if inventory.allowed() else None
    )
    if controls:
        visible_pairs = [*export_base_pairs, ("projection", "visible"), ("columns", ",".join(controls["selected"]))]
        controls["visible_export_url"] = "/suppliers.csv?" + urlencode(visible_pairs)

    need_last_seen = bool(controls and "darktrace_last_seen" in controls["selected"])
    rows, counts, _, _ = _load_rows(db, page_keys, data, include_last_seen=need_last_seen)

    scope_chips: list[dict[str, str]] = []
    if inventory.allowed():
        if inventory.company != user.company_id:
            scope_chips.append(dict(
                label=f"Company: {view['company'].name}",
                remove_href=list_url(company_id=user.company_id),
            ))
        if view["context"] != "internal":
            scope_chips.append(dict(
                label=f"Use context: {policy.CONTEXTS[view['context']]}",
                remove_href=list_url(ctx="internal"),
            ))
        if view["delivery"] != "installed":
            scope_chips.append(dict(
                label=f"Delivery: {policy.DELIVERIES[view['delivery']]}",
                remove_href=list_url(delivery="installed"),
            ))
        if selected_roles:
            role_names = ", ".join(policy.DIRECTORY_ROLES[r] for r in selected_roles)
            if len(selected_roles) == 1:
                role_chip_label = f"Role is {role_names}"
            elif role_match == "all":
                role_chip_label = f"Role is all of {role_names}"
            else:
                role_chip_label = f"Role is any of {role_names}"
            scope_chips.append(dict(
                label=role_chip_label,
                remove_href=list_url(roles=[], match="any"),
            ))

    scope_parts: list[str] = []
    if len(view["companies"]) > 1:
        scope_parts.append(view["company"].name)
    scope_parts.extend([policy.CONTEXTS[view["context"]], policy.DELIVERIES[view["delivery"]]])
    if selected_roles:
        role_summary = (
            policy.DIRECTORY_ROLES[selected_roles[0]]
            if len(selected_roles) == 1
            else f"{len(selected_roles)} roles ({'all' if role_match == 'all' else 'any'})"
        )
        scope_parts.append(role_summary)

    hidden_pairs = [*selection.items(), ("tab", tab), *(("role", r) for r in selected_roles)]
    if len(selected_roles) >= 2 and role_match == "all":
        hidden_pairs.append(("role_match", "all"))

    view.update(
        controls=controls, labels=labels, rows=rows, tab=tab, tab_counts=data["tab_counts"],
        list_url=list_url, clear_url=clear_url, full_export_url=full_export_url,
        hidden=hidden_pairs, total=total, page=page_number, pages=pages,
        prev_url=list_url(target=page_number - 1) if page_number > 1 else None,
        next_url=list_url(target=page_number + 1) if page_number < pages else None,
        asset_counts=counts, q=data["q"], error=error,
        selected_roles=selected_roles, role_match=role_match,
        scope_chips=scope_chips, scope_summary=" · ".join(scope_parts),
        scope_active=bool(scope_chips),
        filtered=bool(data["q"].strip() or selected_roles or "expr" in params or not default_scope),
    )
    return view


def _cell_value(key: str, row: dict, counts: dict, active_policy) -> str:
    supplier = row["supplier"]
    profile = row["profile"]
    if key == "name":
        return row["name"]
    if key == "role":
        return row["role_label"]
    if key == "outcome":
        return constants.SUPPLIER_REVIEW_OUTCOMES.get(supplier.review_outcome, "Not reviewed") if supplier else "Not reviewed"
    if key == "portfolio":
        return profile.rule if profile else "No rule"
    if key == "products":
        return str(len(profile.products) if profile else 0)
    if key == "devices":
        return str(len(profile.devices) if profile else 0)
    if key in active_policy.OUTCOMES:
        return str(profile.counts[key] if profile else 0)
    if key == "country":
        return (supplier.country or "") if supplier else ""
    if key == "criticality":
        if supplier and supplier.criticality:
            return f"{supplier.criticality}: {constants.RATING_LABELS.get(supplier.criticality, 'Not rated')}"
        return ""
    if key == "next_review":
        return supplier.next_review_date.isoformat() if supplier and supplier.next_review_date else ""
    if key == "assets":
        return str(counts.get(supplier.id, 0) if supplier else 0)
    if key == "darktrace_last_seen":
        return row.get("last_seen") or ""
    if not supplier:
        return ""
    if key == "processes_personal_data":
        return "Yes" if supplier.processes_personal_data else "No"
    if key == "dpa_in_place":
        return "In place" if supplier.dpa_in_place else "Not in place"
    if key == "certifications":
        return ", ".join(str(c) for c in (supplier.certifications or []))
    if key == "last_review_date":
        return supplier.last_review_date.isoformat() if supplier.last_review_date else ""
    value = getattr(supplier, key, None)
    return "" if value is None else str(value)


def export_csv(db, user, params, q=None) -> Response:
    """Scoped CSV export mirroring /suppliers filters, counts and viewer-vs-editor redaction (DDR-027)."""
    data = _directory_data(db, user, params, q=q, resolve_views=False)
    data["user"] = user
    params = data["params"]
    inventory = data["inventory"]
    labels = data["labels"]
    defaults = data["defaults"]
    active_policy = data["view"]["policy"]

    projection = params.get("projection", "")
    if projection not in ("", "visible"):
        raise HTTPException(400, "Choose a valid export view.")

    if projection == "visible" or "columns" in params:
        columns = [list_filters.Column(k, label, k == "name") for k, label in labels.items()]
        chosen = list_filters.selected_columns(params, columns, defaults)
        export_columns = [(k, labels[k]) for k in chosen]
    else:
        base_keys = [k for k in labels if k != "darktrace_last_seen"]
        export_columns = [(k, labels[k]) for k in base_keys]
        if permissions.can(db, user, "suppliers", "edit"):
            export_columns.extend(EDITOR_EXPORT_COLUMNS)

    need_last_seen = any(k == "darktrace_last_seen" for k, _ in export_columns)
    rows, counts, _, _ = _load_rows(db, data["sorted_keys"], data, include_last_seen=need_last_seen)

    headers = [label for _, label in export_columns]
    csv_rows = ([_cell_value(k, row, counts, active_policy) for k, _ in export_columns] for row in rows)
    text = csvio.to_csv(headers, csv_rows)

    audit.record(
        db,
        user.email,
        "export",
        "supplier",
        None,
        f"Exported {len(rows)} suppliers for company {inventory.company}",
    )
    db.commit()
    return Response(
        content=text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="suppliers.csv"'},
    )
