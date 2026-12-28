"""Use the same scoped lines for the results page and stock-take evidence."""
from sqlalchemy import and_, case, func, literal, or_, select

from app import constants
from app.models import Asset, Company, Location, StockTakeItem as Item, StockTakeResult as Result
from app.register.services import stocktake
from app.register.services.list_filters import Field
from app.register.services.queue_lists import queue
from app.register.services.search_scope import scope_for


def page(db, user, request, st, *, download=False):
    scope = scope_for(user)
    snapshot = st.status == "finished" and st.snapshot_at is not None
    if snapshot:
        visible = Result.asset_id.in_(select(Asset.id).where(scope.asset_clause()))
        # Old snapshots lack a company for deleted assets. Only a single-company
        # register can attribute these safely.
        if scope.tag_limit is None and db.query(Company.id).limit(2).all() == [(user.company_id,)]:
            visible = or_(visible, Result.asset_id.is_(None))
        lines = (select(Result.id, Result.asset_id, Result.asset_tag, Result.asset_name, Result.location_name,
                        Result.seen_at, Result.seen_by, Result.how, Result.outcome)
                 .where(Result.stock_take_id == st.id, visible))
    else:
        match = Item.id.is_not(None)
        outcome = literal("found")
        if st.location_id is not None:
            match = or_(match, and_(Asset.location_id == st.location_id,
                                    Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES)))
            outcome = case((Item.id.is_(None), "missing"), (Asset.location_id == st.location_id, "found"),
                           else_="wrong_place")
        lines = (select(Asset.id, Asset.id.label("asset_id"), Asset.asset_tag, Asset.name.label("asset_name"),
                        func.coalesce(Location.name, "").label("location_name"), Item.seen_at,
                        func.coalesce(Item.seen_by, "").label("seen_by"), func.coalesce(Item.how, "").label("how"),
                        outcome.label("outcome")).select_from(Asset)
                 .outerjoin(Item, and_(Item.stock_take_id == st.id, Item.asset_id == Asset.id))
                 .outerjoin(Location, Location.id == Asset.location_id).where(scope.asset_clause(), match))
    c = lines.subquery().c
    outcomes = dict(found="Found", wrong_place="Wrong place", missing="Missing", removed="Removed")
    fields = [Field("asset_tag", "Asset ID", "text", c.asset_tag), Field("name", "Name", "text", c.asset_name),
              Field("location", "Recorded at", "text", c.location_name),
              Field("outcome", "Result", "choice", c.outcome, tuple(outcomes.items()))]
    labels = dict(asset_tag="Asset ID", name="Name", location="Recorded at", seen_by="Seen by",
                  seen_at="Seen at", how="How")
    if not scope.allows("person"):
        labels.pop("seen_by")
    context = queue(db, user, request, "stock_results", db.query(*c), fields, labels,
                    [c.asset_tag, c.asset_name, c.location_name], (c.outcome, c.asset_tag, c.id), download=download)
    rep = stocktake.Report([], [], [], [], snapshot, st.snapshot_at, st.snapshot_from_upgrade)
    for row in context if download else context.pop("rows"):
        getattr(rep, row.outcome).append(stocktake.Line(
            row.asset_id, row.asset_tag, row.asset_name, row.location_name, row.seen_at,
            row.seen_by if "seen_by" in labels else "", row.how))
    if download:
        return rep
    from app.register.services import list_views

    params = list_views.resolve(db, user, "stock_results", request.query_params)
    from urllib.parse import urlencode
    query = urlencode([(k, v) for k, v in params.multi_items() if k != "page"])
    context["csv_href"] = request.url.path + ".csv" + ("?" + query if query else "")
    return rep, context
