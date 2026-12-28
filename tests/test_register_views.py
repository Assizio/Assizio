"""Delegated routes retain the legal record set across display, grouping and print.

Core's tests. Those that need ee/ are in ee/tests/test_register_views.py.
"""

import json
from datetime import timedelta

from app.models import today_utc


def _query():
    return {"expr": json.dumps(dict(v=1, root=dict(match="any", children=[
        dict(field="name", op="starts_with", values=["East"])])))}


def test_renewal_subset_and_subtotal(admin_client, make_contract):
    for name in ("East contract", "West contract"):
        make_contract(name=name, end_date=today_utc() + timedelta(days=10), annual_cost=100)
    page = admin_client.get("/renewals", params={**_query(), "columns": "name,end_date"})
    assert page.status_code == 200 and "East contract" in page.text and "West contract" not in page.text
    assert "Annual cost subtotal" not in page.text
    assert admin_client.get("/renewals?expr={}").status_code == 400


def test_print_register_uses_asset_filters(admin_client, make_asset):
    for name in ("East laptop", "West laptop"):
        make_asset(name=name)
    page = admin_client.get("/export/register", params={**_query(), "columns": "asset_tag,name"})
    assert page.status_code == 200 and "East laptop" in page.text and "West laptop" not in page.text
    assert "expr=%7B" in page.text and "not_stage=disposed" in page.text
    assert admin_client.get("/export/register?expr={}").status_code == 400
