"""Each adapter uses permitted rows before evaluating filters, paging and counting.

Core's tests. Those that need ee/ are in ee/tests/test_register_lists.py.
"""

import csv

from app.collaboration.services import selection
from app.models import Company, Team, User
from tests.test_admin_lists import column_headers  # noqa: F401
from tests.test_asset_grouped import query, term  # noqa: F401


def test_contract_matches_on_page_in_api_download_and_selection(db, admin_client, make_contract):
    other = Company(name="Other", name_key="other")
    db.add(other)
    db.flush()
    kept = make_contract(name="London support")
    make_contract(name="London private", company_id=other.id)
    make_contract(name="Paris support")
    raw = query(term("name", "matches", "Lon*"))
    page = admin_client.get("/contracts?" + raw + "&columns=status,name")
    assert page.status_code == 200 and "London support" in page.text
    assert "London private" not in page.text and "Paris support" not in page.text
    headers = column_headers(page.text)
    assert headers.index("Status") < headers.index("Name")
    api = admin_client.get("/api/v1/contracts?" + raw)
    assert [row["id"] for row in api.json()["items"]] == [kept.id]
    admin = db.query(User).filter_by(email="admin@example.test").one()
    assert selection.matching_ids(db, admin, "contract", raw) == [kept.id]
    response = admin_client.get("/export/contracts.csv?" + raw + "&projection=visible&columns=status,name")
    rows = list(csv.reader(response.text.lstrip(chr(65279)).splitlines()))
    assert rows == [["Status", "Name"], ["upcoming", "London support"]]


def test_teams_paging_and_match_count(db, admin_client):
    db.add_all([Team(name=f"Team {i:03}", name_key=f"team {i:03}") for i in range(65)])
    db.commit()
    page = admin_client.get("/teams?" + query(term("name", "starts_with", "Team")) + "&page=2")
    assert "Team 064" in page.text and "Team 001" not in page.text and "65 matches" in page.text
