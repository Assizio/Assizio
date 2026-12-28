"""Resolve one report view for its tabs, both pagers and the unpaged download."""
from urllib.parse import urlencode

from fastapi import HTTPException
from sqlalchemy import or_
from starlette.datastructures import QueryParams, URL

from app.models import Asset, AssetCheckout
from app.register.services import list_filters, list_views
from app.register.services.list_filters import Column, Field
from app.register.services.search_scope import scope_for


class ReportView:
    def __init__(self, db, user, request, key, states):
        self.key = key
        self.path = "/reports/" + key
        self.tab = "state" if key == "checkouts" else "status"
        self.params = list_views.resolve(db, user, key, request.query_params)
        self.chosen = self.params.get(self.tab, "")
        if self.chosen and self.chosen not in states:
            raise HTTPException(400, "View paused. Choose an available status.")
        self.active = QueryParams([(k, v) for k, v in self.params.multi_items()
                                   if k in {"q", "expr", "columns", self.tab}])
        self.fields = [Field("asset_tag", "Asset ID", "text", Asset.asset_tag),
                       Field("name", "Name", "text", Asset.name)]
        search = [Asset.asset_tag, Asset.name]
        if key == "checkouts":
            self.labels = dict(asset="Asset", recipient="To", date="Checked out", actor="By",
                               returned="Returned", due="Due back", accepted="Accepted")
            self.fields.extend([Field("due", "Due back", "date", AssetCheckout.expected_return_date),
                                Field("returned", "Returned", "boolean", AssetCheckout.returned_at.is_not(None))])
            if scope_for(user).allows("person"):
                self.fields.append(Field("recipient", "Recipient", "text", AssetCheckout.recipient_name))
                search.append(AssetCheckout.recipient_name)
            else:
                self.labels.pop("recipient")
                self.labels.pop("actor")
        else:
            self.labels = dict(asset="Asset", owner="Owner", status="Status", due="Next due", last="Last confirmation")
            self.fields.append(Field("due", "Next due", "date", Asset.next_review))
        try:
            self.clause = list_filters.predicate(list_filters.parse(self.active, self.fields), self.fields)
        except list_filters.FilterError as exc:
            raise HTTPException(400, f"View paused. {exc}") from None
        q = self.active.get("q", "").strip()
        if q:
            self.clause = self.clause & or_(*(c.icontains(q, autoescape=True) for c in search))

    def context(self, db, user, tabs, total):
        pairs = [(k, v) for k, v in self.active.multi_items() if k != self.tab]
        for item in tabs:
            tab = QueryParams(item["href"].partition("?")[2]).get(self.tab)
            query = urlencode(pairs + ([(self.tab, tab)] if tab else []))
            item["href"] = self.path + "?" + (query or "all=1")
        cols = [Column(k, label, i == 0) for i, (k, label) in enumerate(self.labels.items())]
        controls = list_filters.controls(self.key, self.path, self.active, self.fields, cols, self.labels, total,
                                         all_url=self.path + "?all=1",
                                         **list_views.options(db, user, self.key, self.path))
        return dict(controls=controls, report_url=URL(self.path).replace(query=str(self.active)),
                    csv_href=self.path + ".csv" + ("?" + str(self.active) if self.active else ""))
