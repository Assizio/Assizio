"""Asset adapter for grouped filters. The base scope is always outside the expression."""
from sqlalchemy import Date, String, and_, cast, false, func, or_, select

from app.connectors.services import sightings
from app.models import Asset, AssetTag, Location, Tag, Team, User
from app.register.services import asset_filters, assets, custom_fields, filter_builder, filter_values
from app.register.services.list_filters import Field, OPS
from app.register.services.search_scope import LEVEL_REGISTER
from app.reporting.services.field_registry import custom_field_sql_column, is_blank_expr


def tag_clause(op, values):
    links = AssetTag.__table__.c
    matches = select(links.asset_id)
    if op in ("tagged", "untagged"):
        tagged = Asset.id.in_(matches)
        return tagged if op == "tagged" else ~tagged
    ids = {int(v) for v in values}
    matches = matches.where(links.tag_id.in_(ids))
    if op == "has_all":
        matches = matches.group_by(links.asset_id).having(func.count(func.distinct(links.tag_id)) == len(ids))
    found = Asset.id.in_(matches)
    return ~found if op == "has_none" else found


def person_clause(op, values):
    """The People preview and the full list both exclude merged records."""
    unmerged = Asset.merged_into_asset_id.is_(None)
    blank = and_(Asset.owner_id.is_(None), Asset.assigned_user_id.is_(None))
    if op == "empty":
        return and_(unmerged, blank)
    if op == "not_empty":
        return and_(unmerged, ~blank)
    ids = [int(value) for value in values]
    match = or_(Asset.owner_id.in_(ids), Asset.assigned_user_id.in_(ids))
    if op in ("is_not", "none_of"):
        return and_(unmerged, or_(blank, ~match.is_(True)))
    return and_(unmerged, match.is_(True))


def team_clause(op, values):
    """Match owner_group identically to teams.team_counts (case-insensitive, trimmed; DDR-005)."""
    blank = is_blank_expr(Asset.owner_group, "text")
    if op in ("empty", "not_empty"):
        return blank if op == "empty" else ~blank
    keys = {v.strip().lower() for v in values if v.strip()}
    found = func.lower(func.btrim(Asset.owner_group)).in_(keys) if keys else false()
    return or_(blank, ~found) if op in ("is_not", "none_of") else and_(~blank, found)


def _custom_checkbox_clause(cf):
    """Checkbox custom fields omit unticked boxes from JSONB; treat missing keys as False."""
    col = custom_field_sql_column(cf)

    def compile_cb(op, _values):
        if op in ("true", "not_empty"):
            return col.is_(True)
        return col.is_(False)

    return compile_cb


def _custom_person_clause(cf):
    """Match custom person field stored as integer user id in attributes['custom'][key]."""
    col = custom_field_sql_column(cf)

    def compile_person(op, values):
        blank = col.is_(None)
        if op in ("empty", "not_empty"):
            return blank if op == "empty" else ~blank
        ids = [int(v) for v in values]
        found = col.in_(ids)
        return or_(blank, ~found) if op in ("is_not", "none_of") else and_(~blank, found)

    return compile_person


def _team_choices(db, scope, q=""):
    if not scope.allows("asset") or not scope.allows("team") or scope.level != LEVEL_REGISTER:
        return []
    by_key: dict[str, str] = {}
    teams_q = db.query(Team.name_key, Team.name)
    if q:
        teams_q = teams_q.filter(Team.name.ilike(assets.like_pattern(q[:100]), escape="\\"))
    for key, name in teams_q.order_by(Team.name, Team.id).limit(50):
        by_key[key] = name
    if len(by_key) < 50:
        visible_q = scope.restrict(
            "asset",
            db.query(Asset.owner_group).filter(Asset.owner_group.is_not(None), func.btrim(Asset.owner_group) != ""),
        ).distinct()
        if q:
            visible_q = visible_q.filter(Asset.owner_group.ilike(assets.like_pattern(q[:100]), escape="\\"))
        for (raw,) in visible_q.order_by(Asset.owner_group).limit(50):
            cleaned = raw.strip()
            if cleaned and cleaned.lower() not in by_key:
                by_key[cleaned.lower()] = cleaned
    ordered = sorted(by_key.values(), key=lambda name: (name.casefold(), name))[:50]
    return [(name, name) for name in ordered]


def _team_validator(db, scope):
    def valid(values):
        keys = {v.strip().lower() for v in values if v.strip()}
        if not keys:
            return False
        known = {k for (k,) in db.query(Team.name_key).filter(Team.name_key.in_(keys)).all()}
        missing = keys - known
        if not missing:
            return True
        norm = func.lower(func.btrim(Asset.owner_group))
        visible = {
            k for (k,) in scope.restrict("asset", db.query(norm).filter(norm.in_(missing))).distinct().all()
        }
        return missing <= visible

    return valid


def _team_labels(db, scope, values):
    keys = {v.strip().lower() for v in values if v.strip()}
    if not keys:
        return []
    by_key = dict(db.query(Team.name_key, Team.name).filter(Team.name_key.in_(keys)).all())
    missing = keys - set(by_key)
    if missing:
        norm = func.lower(func.btrim(Asset.owner_group))
        for k, raw in (scope.restrict("asset", db.query(norm, Asset.owner_group).filter(norm.in_(missing)))
                       .order_by(Asset.owner_group).all()):
            by_key.setdefault(k, raw.strip())
    return [(v, by_key[v.strip().lower()]) for v in values if v.strip().lower() in by_key]


def choice_query(db, scope, key):
    if not scope.allows("asset") or scope.level != LEVEL_REGISTER:
        return None
    if key == "tags":
        query = db.query(Tag.id, Tag.name)
        if scope.tag_limit is not None:
            query = query.filter(Tag.id.in_(scope.tag_limit))
        return query
    if key in ("owner", "person") and scope.allows("person"):
        return db.query(User.id, User.display_name).filter(User.company_id == scope.company_id)
    if key == "location" and scope.allows("location"):
        return db.query(Location.id, Location.name)
    if key in ("department", "subtype", "team") and (key != "team" or scope.allows("team")):
        col = {"department": Asset.department, "subtype": Asset.subtype, "team": Asset.owner_group}[key]
        return scope.restrict("asset", db.query(col, col).filter(col.is_not(None), col != "")).distinct()
    return None


def choices(db, scope, key, q=""):
    if key == "team":
        return _team_choices(db, scope, q)
    query = choice_query(db, scope, key)
    if query is None:
        return []
    value, label = (item["expr"] for item in query.column_descriptions)
    if q:
        query = query.filter(label.ilike(assets.like_pattern(q[:100]), escape="\\"))
    return [(str(v), name) for v, name in query.order_by(label, value).limit(50)]


def _labels(query, values):
    col = query.column_descriptions[0]["expr"]
    return [(str(v), name) for v, name in query.filter(cast(col, String).in_(values)).limit(len(values))]


def _validator(query):
    col = query.column_descriptions[0]["expr"]

    def valid(values):
        return set(values) == {str(v) for v, _ in query.filter(cast(col, String).in_(values)).limit(51)}

    return valid


def fields_for(db, scope, *, options=True):
    if scope is None or not scope.allows("asset") or scope.level != LEVEL_REGISTER:
        return []
    all_custom = custom_fields.active_fields(db)
    custom = [f for f in all_custom if f.type in custom_fields.FILTERABLE_TYPES]
    context = {"custom_fields": custom, "several_companies": False}
    fields = [Field("asset_tag", "Asset ID", "text", Asset.asset_tag),
              Field("last_seen", "Last seen", "date", cast(Asset.last_seen, Date)),
              Field("discovered", "Discovered", "boolean", Asset.discovered)]
    people = choices(db, scope, "owner") if options else ()  # Owner and Owner or assigned user offer the same people
    owner_query = choice_query(db, scope, "owner")
    for key, label, column in (("tags", "Tags", None), ("location", "Location", Asset.location_id),
                               ("owner", "Owner", Asset.owner_id),
                               ("person", "Owner or assigned user", None), ("team", "Team", Asset.owner_group),
                               ("department", "Department", Asset.department), ("subtype", "Subtype", Asset.subtype)):
        if key == "team":
            if scope.allows("team"):
                fields.append(Field("team", "Team", "choice", Asset.owner_group,
                                    _team_choices(db, scope) if options else (), "The asset",
                                    "/assets/filter-values/team", _team_validator(db, scope),
                                    compile=team_clause,
                                    resolve_labels=lambda values, db=db, scope=scope: _team_labels(db, scope, values)))
            continue
        query = choice_query(db, scope, key)
        if query is not None:
            fields.append(Field(key, label, "tags" if key == "tags" else "choice", column,
                                people if key in ("owner", "person") else choices(db, scope, key) if options else (),
                                "The asset", f"/assets/filter-values/{key}", _validator(query),
                                compile={"tags": tag_clause, "person": person_clause}.get(key),
                                resolve_labels=lambda values, query=query: _labels(query, values)))
    seen_cf_keys: set[str] = set()
    for item in filter_builder.fields_for("assets", scope, context):
        key = item.key
        if key in asset_filters.TEXT_FIELDS:
            fields.append(Field(key, item.label, "text", asset_filters.TEXT_FIELDS[key], group=item.group))
        elif key in asset_filters.DATE_FIELDS:
            fields.append(Field(key, item.label, "date", asset_filters.DATE_FIELDS[key], group=item.group))
        elif key in ("stage", "category", "classification", "source"):
            pairs = filter_values.static_pairs(db, "assets", key, context)
            fields.append(Field(key, item.label, "choice", asset_filters._COLUMNS[key], pairs, item.group))
        elif key.startswith("cf_"):
            cf = next(f for f in custom if f.key == key[3:])
            seen_cf_keys.add(cf.key)
            if cf.type == "checkbox":
                fields.append(Field(key, cf.label, "boolean", custom_field_sql_column(cf), group=item.group,
                                    compile=_custom_checkbox_clause(cf)))
            else:
                fields.append(Field(key, cf.label, "choice", custom_field_sql_column(cf),
                                    asset_filters.custom_options(cf), item.group))
    # Expose the remaining 6 custom field types (text, long_text, url, number, date, person) in grouped filters.
    for cf in all_custom:
        if cf.key in seen_cf_keys:
            continue
        key = f"cf_{cf.key}"
        if cf.type in ("text", "long_text", "url"):
            fields.append(Field(key, cf.label, "text", custom_field_sql_column(cf), group=filter_builder.CUSTOM_GROUP))
        elif cf.type == "number":
            fields.append(Field(key, cf.label, "number", custom_field_sql_column(cf), group=filter_builder.CUSTOM_GROUP))
        elif cf.type == "date":
            fields.append(Field(key, cf.label, "date", custom_field_sql_column(cf), group=filter_builder.CUSTOM_GROUP))
        elif cf.type == "person" and owner_query is not None:
            fields.append(Field(key, cf.label, "choice", None, people, filter_builder.CUSTOM_GROUP,
                                "/assets/filter-values/owner", _validator(owner_query),
                                compile=_custom_person_clause(cf),
                                resolve_labels=lambda values, query=owner_query: _labels(query, values)))
    def seen(op, values):
        periods = sightings.periods(db, scope.company_id)
        match = or_(*(sightings.seen_clause(v, sightings.cutoff(periods[v])) for v in values))
        if op in ("is_not", "none_of"):
            any_seen = or_(*(sightings.seen_clause(v, sightings.cutoff(days)) for v, days in periods.items()))
            return and_(any_seen, ~match)
        return match

    fields.append(Field("seen_by", "Seen by", "choice", None, sightings.filter_choices(), "Tools",
                        compile=seen, operators=OPS["choice"]))
    return fields
