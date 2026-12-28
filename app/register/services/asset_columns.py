"""Shared ordered asset projection for the table and the visible-columns download."""
from collections import defaultdict
from urllib.parse import urlencode

from sqlalchemy.orm import load_only, selectinload

from app import constants
from app.connectors.services import device_security, sightings
from app.models import Asset, AssetTag, Tag
from app.register.services import area_columns, categories, custom_fields, lifecycle, list_filters
from app.register.services.list_filters import Column

BASE = (
    Column("asset_tag", "Asset ID", True), Column("name", "Name", True), Column("tags", "Tags"),
    Column("category", "Category"), Column("owner", "Owner"), Column("stage", "Stage"),
    Column("warranty", "Warranty"), Column("review", "Next review"), Column("tools", "Seen by"),
    Column("health", "Health"), Column("days_in_stage", "Days in stage"), Column("team", "Team"),
    Column("department", "Department"), Column("location", "Location"), Column("last_seen", "Last seen"),
    Column("model", "Model"), Column("serial_number", "Serial number"), Column("manufacturer", "Manufacturer"),
)
STYLES = {"asset_tag": "tag", "category": "cat", "owner": "user"}
# DDR-020: the default columns fit at 1440 px with the side panel open; Tags, Category (shown under the name
# instead), Next review and the rest stay one click away under Columns.
DEFAULTS = ("asset_tag", "name", "owner", "stage", "warranty", "tools", "health")


def configuration(db, scope, area, params):
    columns = [c for c in BASE if c.key not in ("owner", "team") or scope.allows("person")]
    columns += [Column("cf_" + f.key, f.label) for f in custom_fields.active_fields(db)
                if f.type != "person"]
    defaults = [c.key for c in columns if c.key in DEFAULTS and c.key not in area_columns.hidden_for(area)]
    selected = list_filters.selected_columns(params, columns, defaults)
    return columns, defaults, selected


def project(query, selected):
    loading = {Asset.id, Asset.asset_tag, Asset.name, Asset.hostname, Asset.category, Asset.subtype,
               Asset.lifecycle_stage, Asset.warranty_end, Asset.company_id}
    related = []
    for key in selected:
        if key == "owner":
            related.append(selectinload(Asset.owner))
            loading.update([Asset.owner_group, Asset.owner_id])
        elif key == "location":
            related.append(selectinload(Asset.location))
            loading.add(Asset.location_id)
        elif key.startswith("cf_"):
            loading.add(Asset.attributes)
        elif key not in ("tools", "health", "tags"):
            name = {"stage": "lifecycle_stage", "review": "next_review", "warranty": "warranty_end",
                    "team": "owner_group", "days_in_stage": "stage_changed_at"}.get(key, key)
            loading.add(getattr(Asset, name))
    return query.options(load_only(*loading), *related)


def assignments(db, ids):
    rows = (db.query(AssetTag.asset_id, Tag.id, Tag.name, AssetTag.rule_id).join(Tag, Tag.id == AssetTag.tag_id)
            .filter(AssetTag.asset_id.in_(ids)).order_by(Tag.name, Tag.id))
    by_id = defaultdict(dict)
    for ident, key, name, rule in rows:
        entry = by_id[ident].setdefault(key, dict(id=key, name=name, manual=False, rule=False))
        entry["manual" if rule is None else "rule"] = True
    return {ident: list(tags.values()) for ident, tags in by_id.items()}


def tag_link(params, expr, key):
    term = dict(field="tags", op="has_any", values=[str(key)])
    if expr is None:
        children = [term]
    elif expr["root"]["match"] == "all":
        children = [*expr["root"]["children"], term]
    else:
        children = [expr["root"], term]
    pairs = [(k, v) for k, v in params.multi_items() if k not in ("expr", "page", "ids", "all_matching", "select_page")]
    pairs.append(("expr", list_filters.encode(dict(v=1, root=dict(match="all", children=children)))))
    return "/assets?" + urlencode(pairs)


def cell(asset, key):
    if key == "team":
        return asset.owner_group
    if key == "location":
        return asset.location.name if asset.location else None
    if key == "days_in_stage":
        return lifecycle.days_in_stage(asset)
    if key.startswith("cf_"):
        return custom_fields.values_of(asset).get(key[3:])
    return getattr(asset, key)


def export_rows(db, query, selected, tools):
    from itertools import batched

    registry = categories.registry(db)
    for batch in batched(project(query, selected).yield_per(250), 250):
        ids = [a.id for a in batch]
        tags = assignments(db, ids) if "tags" in selected else {}
        seen = sightings.for_assets(db, ids, tools.compared_at, company_id=tools.company_id) if "tools" in selected else {}
        health = device_security.health_for_assets(db, ids) if "health" in selected else {}
        for asset in batch:
            values = {"tags": ", ".join(t["name"] for t in tags.get(asset.id, [])),
                      "category": registry.label(asset.category),
                      "stage": constants.LIFECYCLE_STAGES.get(asset.lifecycle_stage, asset.lifecycle_stage),
                      "tools": ", ".join(sightings.TOOL_LABELS[t] for t in sightings.seen_kinds(seen.get(asset.id, {}))),
                      "health": health[asset.id].text if asset.id in health else None,
                      "warranty": asset.warranty_end}
            if "review" in selected:
                values["review"] = asset.next_review
            if "owner" in selected:
                values["owner"] = asset.owner.display_name if asset.owner else asset.owner_group
            yield [values[k] if k in values else cell(asset, k) for k in selected]
