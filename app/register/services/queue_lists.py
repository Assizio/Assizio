"""Count and page a scoped queue using the same SQL for tabs, grouped filters and search."""
from urllib.parse import urlencode

from fastapi import HTTPException
from sqlalchemy import func, or_
from starlette.datastructures import QueryParams

from app.ids import parse_id
from app.models import Asset, AssetMove, AssetRepair
from app.register.services import list_filters, list_views
from app.register.services.list_filters import Column, Field
from app.register.services.search_scope import scope_for


def queue(db, user, request, key, query, fields, labels, search, order, *, tabs=None, tab="state", include=(), download=False, defaults=None):
    path = request.url.path
    params = list_views.resolve(db, user, key, request.query_params)
    active = QueryParams([(k, v) for k, v in params.multi_items() if k in ("q", "columns", "expr", tab, *include)])
    if active.get("q", "").strip():
        query = query.filter(or_(*(col.icontains(active["q"].strip(), autoescape=True) for col in search)))
    try:
        query = query.filter(list_filters.predicate(list_filters.parse(active, fields), fields))
    except list_filters.FilterError as exc:
        raise HTTPException(400, f"View paused. {exc}") from None
    if download:
        if tabs:
            raise ValueError("Select the tab before exporting.")
        return query.order_by(*order).all()
    pairs = [(k, v) for k, v in active.multi_items() if k != tab]
    items = []
    if tabs:
        chosen = params.get(tab, next(iter(tabs)))
        if chosen not in tabs:
            raise HTTPException(400, "View paused. Choose an available tab.")
        counts = query.with_entities(*(func.count().filter(condition) for _, condition in tabs.values())).one()
        for (value, (label, clause)), count in zip(tabs.items(), counts):
            extra = [(tab, value)] if value else []
            href = path + "?" + (urlencode(pairs + extra) or "all=1")
            items.append(dict(href=href, label=label, count=count, current=value == chosen, key=value))
        query = query.filter(tabs[chosen][1])
        total = counts[list(tabs).index(chosen)]
    else:
        total = query.count()
    page = min(parse_id(params.get("page")) or 1, max(1, (total + 49) // 50))
    rows = query.order_by(*order).offset((page - 1) * 50).limit(50).all()
    columns = [Column(k, label, i == 0) for i, (k, label) in enumerate(labels.items())]
    model = list_filters.controls(key, path, active, fields, columns, list(defaults or labels), total,
                                  all_url=path + "?all=1", **list_views.options(db, user, key, path))

    # Resolve saved and default views before deciding whether this is a filtered miss.
    # Keep the tab when clearing a search. A tab on its own clears back to All.
    filtered = bool(model["q"].strip() or model["expr"])
    reset = [(k, v) for k, v in active.multi_items()
             if k in ("columns", *include) or (tabs and filtered and k == tab)]
    model["queue_filtered"] = filtered or bool(items and not items[0]["current"])
    model["queue_clear"] = path + "?" + urlencode([("all", "1"), *reset])

    def url(number):
        return path + "?" + urlencode(active.multi_items() + [("page", number)])

    return dict(rows=rows, controls=model, tabs=items, queue_page=page, queue_total=total,
                queue_prev=url(page - 1) if page > 1 else None, queue_next=url(page + 1) if page * 50 < total else None)


def operations(db, user, request, key):
    from sqlalchemy.orm import contains_eager, joinedload

    scope = scope_for(user)
    fields = [Field("asset_tag", "Asset ID", "text", Asset.asset_tag), Field("name", "Name", "text", Asset.name)]
    search = [Asset.name, Asset.asset_tag]
    if key == "moves":
        model = AssetMove
        query = db.query(model)
        labels = dict(asset="Asset", moved_on="Date", location="Location", person="Person",
                      status="Status", reason="Reason", moved_by="By")
        fields += [Field("moved_on", "Date", "date", model.moved_on), Field("reason", "Reason", "text", model.reason),
                   Field("status", "Status", "choice", model.status,
                         (("in_transit", "In transit"), ("done", "Done"), ("received", "Received")))]
        if not scope.allows("person"):
            labels.pop("person")
            labels.pop("moved_by")
        tabs = {"": ("All", True), "transit": ("In transit", model.status == "in_transit")}
        order = (model.status != "in_transit", model.created_at.desc(), model.id.desc())
        search.append(model.reason)
    else:
        model = AssetRepair
        query = db.query(model).options(joinedload(model.supplier))
        labels = dict(asset="Asset", fault="Fault", supplier="Repaired by", rma="RMA", sent_on="Sent",
                      days="Days out", status="Status", cost="Cost")
        if not scope.allows("supplier"):
            labels.pop("supplier")
        fields += [Field("fault", "Fault", "text", model.fault), Field("rma", "RMA", "text", model.rma_reference),
                   Field("sent_on", "Sent", "date", model.sent_on), Field("cost", "Cost", "number", model.cost),
                   Field("open", "Open", "boolean", model.closed_at.is_(None))]
        tabs = {"": ("All", True), "open": ("Open", model.closed_at.is_(None)),
                "closed": ("Closed", model.closed_at.is_not(None))}
        order = (model.closed_at.is_not(None), func.coalesce(model.sent_on, func.date(model.opened_at)), model.id.desc())
        search.extend((model.fault, model.rma_reference))
    query = query.join(model.asset).options(contains_eager(model.asset)).filter(scope.asset_clause())
    return queue(db, user, request, key, query, fields, labels, search, order, tabs=tabs)
