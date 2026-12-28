"""Shared 09A asset predicates and 09C controls for Home and Suggestions."""
from contextlib import contextmanager
from importlib.util import find_spec
from urllib.parse import parse_qsl, urlencode
import json

from sqlalchemy import event, false
from sqlalchemy.orm import with_loader_criteria
from starlette.datastructures import QueryParams

from app.models import Asset, Contract
from app.register.services import asset_filters, filter_values
from app.register.services.search_scope import scope_for

EXPIRY = {"asset": "Asset", "field": "Field", "date": "Date", "status": "Status"}
RENEWALS = {"contract": "Contract", "kind": "Kind", "ends": "Ends", "notice": "Notice by", "cost": "Annual cost"}


def _available(module):
    return find_spec("app.register.services." + module) is not None


class WorkFilter:
    def __init__(self, db, user, params, key):
        self.model = None
        self.active = False
        self.error = ""
        self.expiry, self.renewals = list(EXPIRY), list(RENEWALS)
        self.params = params
        self.condition = Asset.company_id == user.company_id
        self.key = key
        self.path = "/" if key == "home" else "/suggestions"
        scope = scope_for(user)
        try:
            if not scope.allows("asset") or not _available("asset_fields"):
                if "expr" in params or "saved_view" in params or params.get("q") or params.get("columns"):
                    raise ValueError("Asset filters are unavailable for this view.")
                return
            from app.register.services import asset_fields, list_filters

            extras = {}
            if _available("list_views"):
                from app.register.services import list_views

                params = list_views.resolve(db, user, key, params)
                extras = list_views.options(db, user, key, self.path)
            elif "saved_view" in params:
                raise ValueError("Saved views are unavailable.")
            extras["all_url"] = self.path + "?all=1"
            kept = {"expr", "q", "columns", "view", "tier", "severity", "check", "dismissed",
                    "owner", "team", "company", "all", "list"}
            self.params = QueryParams([(k, v) for k, v in params.multi_items() if k in kept])
            subset = QueryParams([(k, v) for k, v in self.params.multi_items() if k in ("expr", "q")])
            permitted = filter_values.permitted("assets", subset, scope, strict=True)
            parsed = asset_filters.parse(db, permitted, strict=True)
            query = asset_filters.asset_query(db, parsed)
            self.active = bool(subset.get("q") or "expr" in subset)
            if query.whereclause is not None:
                self.condition = self.condition & query.whereclause
            fields = asset_fields.fields_for(db, scope)
            columns = []
            if key == "home":
                available = EXPIRY | RENEWALS if scope.allows("contract") else EXPIRY
                columns = [list_filters.Column(k, v, k in {"asset", "contract"})
                           for k, v in available.items()]
            self.model = list_filters.controls(key, self.path, self.params, fields, columns,
                                               [c.key for c in columns], 0, **extras)
            self.expiry = [k for k in self.model["selected"] if k in EXPIRY]
            self.renewals = [k for k in self.model["selected"] if k in RENEWALS]
        except ValueError as exc:
            self.error = str(exc)
            self.condition = false()

    def link(self, url):
        if not self.active or url.split("?")[0].split("#")[0] not in {"/assets", "/suggestions", "/suggestions/inbox"}:
            return url
        path, divider, fragment = url.partition("#")
        route, _, query = path.partition("?")
        items = parse_qsl(query, keep_blank_values=True)
        extra = [(k, v) for k, v in self.params.multi_items() if k in ("expr", "q")]
        if "expr" in dict(items) and "expr" in dict(extra):
            # A custom saved tile and the page may each constrain the same population.
            roots = [json.loads(v)["root"] for k, v in items + extra if k == "expr"]
            combined = {"v": 1, "root": {"match": "all", "children": roots}}
            items = [(k, v) for k, v in items + extra if k != "expr"]
            extra = [("expr", json.dumps(combined, separators=(",", ":")))]
        return route + "?" + urlencode(items + extra) + divider + fragment

    @contextmanager
    def install(self, db, user):
        """Narrow all ORM asset reads, including aggregate queries, for this page only."""
        company = user.company_id
        previous = db.info.get("work_filter_active", False)
        db.info["work_filter_active"] = self.active

        def narrow(state):
            if state.is_select:
                state.statement = state.statement.options(
                    with_loader_criteria(Asset, self.condition, include_aliases=True),
                    with_loader_criteria(Contract, Contract.company_id == company, include_aliases=True))

        event.listen(db, "do_orm_execute", narrow)
        try:
            yield
        finally:
            db.info["work_filter_active"] = previous
            event.remove(db, "do_orm_execute", narrow)
