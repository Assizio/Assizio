"""Search (2.32.0 asset search for the command palette; 2.37.0 search that finds everything).

Every route here passes the signed-in user to services/search_scope.scope_for and searches only through that scope
(docs/SEARCH-SPEC.md, design calls 6 to 12):
- GET /search?q=...&type=...&page=... is the results page, grouped by type; ``type`` lists one kind, PAGE_SIZE to a
  page. Staff level, so a Staff account sees only its own items; a support session has no register user and is sent
  to sign in.
- GET /search/all?q=... answers JSON for the palette: up to PALETTE_LIMIT results per type, each with its label, one
  line of detail and its link, and the link to the results page. Staff level, scoped the same way.
- GET /search/assets?q=... (2.32.0) answers JSON with at most MAX_RESULTS assets matching q exactly as the asset list's
  search matches it (the shared filter), in tag order, through the scope's asset rule. Viewer level, like the list.
All answers are GET only, never cached, and outside /api/, so the bearer-token rules do not apply.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.ids import parse_id
from app.models import Asset, User
from app.register.services import asset_filters, search
from app.register.services.search_scope import scope_for
from app.templating import render
from app.deps import get_db, user_dep

router = APIRouter()

MAX_RESULTS = 6
MAX_PAGE = 200  # 10,000 results deep at 50 a page; a larger ?page= is brought back to it (#402)
STATEMENT_TIMEOUT_MS = 8000
NO_STORE = {"Cache-Control": "no-store"}
TIMEOUT_MESSAGE = "The search took too long to run. Try more specific words."


def _set_timeout(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        # A search that runs long is stopped for this request's transaction only (#402).
        db.execute(text(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}"))


def _active_kinds(db: Session, scope) -> tuple[str, ...]:
    from app.platform.services import modules

    if modules.enabled(db, "software_requests"):
        return tuple(k for k in search.KINDS if scope.allows(k))
    return tuple(k for k in search.KINDS if k != "request" and scope.allows(k))


def _software_results(db, user, scope, results, limit, offset=0):
    """Search the same visible products as the Discovered tab and preserve opaque keys."""
    from app.register.services import saas_catalogue, software_query

    _, words = search.words(results.query)
    if not words or user.role == "staff" or not scope.allows("asset"):
        return
    grant = software_query.reader(db, user, {})
    if not grant.allowed():
        return
    matches, total = [], 0
    # Installed products by name only: the palette searches on each keystroke, so it must not read installations.
    products = [(p, "") for p in software_query.names(db, grant)] if software_query.has_feed(db, grant) else []
    products.extend((p, "&delivery=saas") for p in saas_catalogue.products(db, grant, {"delivery": "saas"}) if p.rows)
    products.sort(key=lambda pair: (pair[0].title.casefold(), pair[0].publisher.casefold(), pair[0].key))
    for product, suffix in products:
        text = f"{product.title} {product.publisher}".lower()
        if all(word in text for word in words):
            total += 1
            if not offset < total <= offset + limit:
                continue
            matches.append(search.Hit("software", product.key, product.title, product.publisher,
                                      f"/software/{product.key}?company_id={grant.company}{suffix}"))
    if matches:
        results.groups.append(search.Group("software", "Software", matches, total > offset + limit, total))


@router.get("/search")
def search_page(request: Request, q: str = "", type: str = "", page: str = "1", db: Session = Depends(get_db),
                user: User = Depends(user_dep("staff"))) -> Response:
    from urllib.parse import urlencode

    from sqlalchemy import literal, select, union_all
    from starlette.datastructures import QueryParams

    from app.register.services import list_filters, list_views

    params = list_views.resolve(db, user, "search", request.query_params)
    q, type, page = (params.get(k, "") for k in ("q", "type", "page"))
    scope = scope_for(user)
    allowed_kinds = _active_kinds(db, scope)
    labels = {**search.KIND_LABELS, "software": "Software"}
    available = list(allowed_kinds)
    if user.role != "staff" and scope.allows("asset"):
        available.append("software")
    if type and type not in available:
        raise HTTPException(400, "View paused. Choose an available record type.")
    kind = type or None
    selected = set(available)
    values = union_all(*(select(literal(k).label("key")) for k in available or [""])).subquery()
    fields = [list_filters.Field("type", "Record type", "choice", values.c.key, [(k, labels[k]) for k in available])]
    try:
        expr = list_filters.parse(params, fields)
    except list_filters.FilterError as exc:
        raise HTTPException(400, f"View paused. {exc}") from None
    if expr:
        selected &= set(db.scalars(select(values.c.key).where(list_filters.predicate(expr, fields))))
    allowed_kinds = tuple(k for k in allowed_kinds if k in selected)
    active = QueryParams([(k, v) for k, v in params.multi_items() if k in ("q", "expr", "type")])
    def page_href(text, target=None, number=1):
        link = search.page_href(text, target, number)
        return link + "&" + urlencode({"expr": params["expr"]}) if expr else link
    number = min(parse_id(page) or 1, MAX_PAGE)
    query_text, words = search.words(q)
    timed_out = False
    try:
        _set_timeout(db)
        if kind and kind not in selected:
            results = search.Results(query_text)
        elif kind == "software":
            results = search.Results(query_text)
            _software_results(db, user, scope, results, search.PAGE_SIZE, (number - 1) * search.PAGE_SIZE)
        elif kind:
            results = search.run(db, scope, q, kinds=(kind,), limit=search.PAGE_SIZE,
                                 offset=(number - 1) * search.PAGE_SIZE)
        else:
            number = 1
            results = search.run(db, scope, q, kinds=allowed_kinds, limit=search.PAGE_GROUP_LIMIT)
            if "software" in selected:
                _software_results(db, user, scope, results, search.PAGE_GROUP_LIMIT)
    except OperationalError:
        db.rollback()
        timed_out = True
        results = search.Results(query_text)
    controls = list_filters.controls("search", "/search", active, fields, [], [],
                                     sum(group.total for group in results.groups), all_url="/search?all=1",
                                     **list_views.options(db, user, "search", "/search"))
    response = render(request, "search_results.html", controls=controls, nav="search", q=results.query, results=results, kind=kind,
                      page=number, kind_labels={**search.KIND_LABELS, "software": "Software"}, page_size=search.PAGE_SIZE,
                      group_limit=search.PAGE_GROUP_LIMIT, page_href=page_href,
                      searched=bool(words), timed_out=timed_out, timeout_message=TIMEOUT_MESSAGE)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/search/all")
def search_all(q: str = "", db: Session = Depends(get_db), user: User = Depends(user_dep("staff"))) -> JSONResponse:
    query_text, _ = search.words(q)
    scope = scope_for(user)
    allowed_kinds = _active_kinds(db, scope)
    try:
        _set_timeout(db)
        results = search.run(db, scope, q, kinds=allowed_kinds, limit=search.PALETTE_LIMIT)
        _software_results(db, user, scope, results, search.PALETTE_LIMIT)
    except OperationalError:
        db.rollback()
        return JSONResponse(
            {"query": query_text, "groups": [], "page": "", "timed_out": True, "message": TIMEOUT_MESSAGE},
            headers=NO_STORE,
        )
    groups = [{"kind": g.kind, "label": g.label, "more": g.more, "all": search.page_href(results.query, g.kind),
               "results": [{"label": h.label, "detail": h.detail, "href": h.href} for h in g.hits]}
              for g in results.groups]
    page = search.page_href(results.query) if groups else ""
    return JSONResponse({"query": results.query, "groups": groups, "page": page}, headers=NO_STORE)


@router.get("/search/assets")
def search_assets(q: str = "", db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))) -> JSONResponse:
    needle = q.strip()
    if not needle:
        return JSONResponse({"results": [], "more": False}, headers=NO_STORE)
    query = asset_filters.apply(db.query(Asset), asset_filters.AssetFilter(q=needle), db)
    query = scope_for(user).restrict("asset", query)
    rows = (
        query.with_entities(Asset.id, Asset.asset_tag, Asset.name, Asset.hostname)
        .order_by(Asset.asset_tag.asc())
        .limit(MAX_RESULTS + 1)
        .all()
    )
    results = [{"tag": tag, "name": name, "host": hostname or "", "href": f"/assets/{asset_id}"}
               for asset_id, tag, name, hostname in rows[:MAX_RESULTS]]
    return JSONResponse({"results": results, "more": len(rows) > MAX_RESULTS}, headers=NO_STORE)
