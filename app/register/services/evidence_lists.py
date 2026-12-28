"""List adapters share the asset builder and apply its SQL before deriving software or graph counts."""
from importlib.util import find_spec
from urllib.parse import urlencode

from fastapi import HTTPException
from sqlalchemy import select
from starlette.datastructures import QueryParams

from app.models import Asset
from app.register.services.search_scope import scope_for


def resolve(db, user, key, params):
    if find_spec("app.register.services.list_views") is None:
        return params
    from app.register.services import list_views
    resolved = list_views.resolve(db, user, key, params)
    if "all" in resolved:
        if resolved.getlist("all") != ["1"]:
            raise HTTPException(400, "Choose All to clear the view.")
        return QueryParams([(k, v) for k, v in resolved.multi_items() if k != "all"])
    return resolved


def resolved_request(request, db, user, key):
    """Resolve once, before parsing dates and filters, without changing the caller's request."""
    from starlette.requests import Request
    params = resolve(db, user, key, request.query_params)
    if params is request.query_params:
        return request
    return Request({**request.scope, "query_string": str(params).encode("utf-8")})


def company_reader(db, user, company):
    from dataclasses import replace
    from app.register.services import software_query
    reader = scope_for(user)
    if company is None or str(company) == str(user.company_id):
        return reader
    # Only the catalogue grant may authorise a company switch. Never derive one from a URL alone.
    grant = software_query.reader(db, user, {"company_id": company})
    return replace(reader, company_id=grant.company) if hasattr(reader, "company_id") else reader


def fields(db, user, *, options=True, company=None):
    if find_spec("app.register.services.asset_fields") is None:
        raise HTTPException(400, "Asset filters are unavailable. Clear the filter or try again later.")
    from app.register.services.asset_fields import fields_for
    from app.register.services import link_evidence, software_query
    from app.register.services.list_filters import Field
    from app.register.services.link_evidence import ORIGINS

    def source(op, values):
        scope = software_query.reader(db, user, {"company_id": company or user.company_id})
        dates = link_evidence.source_dates(db, scope)
        negative = op in ("none_of", "is_not")
        return Asset.id.in_([i for i, sources in dates.items() if bool(set(sources).intersection(values)) != negative])

    reader = company_reader(db, user, company)
    result = fields_for(db, reader, options=options)
    if company is not None and str(company) != str(user.company_id):
        # Remote lookup URLs are confined to the home company.
        from dataclasses import replace
        result = [replace(field, search_url=None) if field.search_url else field for field in result]
    if result:
        result.append(Field("evidence_source", "Relationship evidence source", "choice", None,
                            tuple(ORIGINS.items()), "Tools", compile=source,
                            operators=("is", "is_not", "any_of", "none_of")))
    return result


def predicate(db, user, params, *, company=None):
    if "expr" not in params:
        return True
    allowed = fields(db, user, options=False, company=company)
    from app.register.services import list_filters
    try:
        return list_filters.predicate(list_filters.parse(params, allowed), allowed)
    except list_filters.FilterError as exc:
        raise HTTPException(400, str(exc)) from None


def matching(db, user, company, params):
    """None means no additional predicate. An empty set is an actual empty result."""
    if "expr" not in params:
        return None
    reader = company_reader(db, user, company)
    if not reader.allows("asset"):
        return frozenset()
    return frozenset(db.scalars(select(Asset.id).where(Asset.company_id == company,
                                                      reader.asset_clause(),
                                                      predicate(db, user, params, company=company))))


def model(db, user, key, path, params, labels, count, *, required=(), defaults=None, **extras):
    if find_spec("app.register.services.asset_fields") is None:
        if "expr" in params or "columns" in params:
            raise HTTPException(400, "List controls are unavailable. Clear the view or try again later.")
        return None
    from app.register.services import list_filters as filters

    options = {}
    if find_spec("app.register.services.list_views") is not None:
        from app.register.services import list_views
        options = list_views.options(db, user, key, path)
    columns = [filters.Column(k, label, k in required) for k, label in labels.items()]
    context = {k: v for k, v in params.items() if k in {
        "company_id", "context", "delivery", "tab", "comparison_at", "direction", "depth",
        "tenant_id", "workspace_id", "product", "version", "unknown_version", "from_report",
        "seen_by", "not_seen_by", "expected_only", "device_view", "product_q", "include_disposed", "period", "company"}}
    options["all_url"] = path + "?" + urlencode({**context, "all": 1})
    options.update(extras)
    try:
        allowed = fields(db, user, options=key != "explorer", company=params.get("company_id"))
        if key == "print_register":
            allowed = [f for f in allowed if f.key != "evidence_source"]
        return filters.controls(key, path, QueryParams(params), allowed, columns,
                                list(labels) if defaults is None else defaults, count, **options)
    except filters.FilterError as exc:
        raise HTTPException(400, str(exc)) from None


def page_url(path, params, number):
    return path + "?" + urlencode({**params, "page": number})


class Subset:
    """Narrow the Explorer's existing search scope throughout every hop and service path."""
    def __init__(self, reader, ids):
        self.reader = reader
        self.ids = ids

    def __getattr__(self, name):
        return getattr(self.reader, name)

    def asset_clause(self):
        from sqlalchemy import and_
        return and_(self.reader.asset_clause(), Asset.id.in_(self.ids))

    def restrict(self, kind, query):
        scoped = self.reader.restrict(kind, query)
        return scoped.filter(Asset.id.in_(self.ids)) if kind == "asset" else scoped


def graph_scope(db, user, company, params, *, search_key="q"):
    reader = company_reader(db, user, company)
    ids = matching(db, user, company, params)
    if len(params.getlist(search_key)) > 1 or len(params.get(search_key, "")) > 300:
        raise HTTPException(400, "Choose one asset search of at most 300 characters.")
    term = params.get(search_key, "").strip()
    if term:
        from sqlalchemy import or_
        from app.register.services.assets import like_pattern
        pattern = like_pattern(term)
        query = select(Asset.id).where(Asset.company_id == company, reader.asset_clause(),
                                        or_(Asset.asset_tag.ilike(pattern, escape="\\"),
                                            Asset.name.ilike(pattern, escape="\\")))
        if ids is not None:
            query = query.where(Asset.id.in_(ids))
        ids = frozenset(db.scalars(query))
    return reader if ids is None else Subset(reader, ids)
