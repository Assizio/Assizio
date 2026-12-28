"""Multi-role supplier portfolio filtering, compact scope UI, calm review dates and CSV parity (DDR-027, #693)."""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta

import pytest
from fastapi import HTTPException
from lxml.html import document_fromstring
from starlette.datastructures import QueryParams

from app.connectors.services import software_catalogue as catalogue
from app.models import AccessLimit, AssetTag, AuditEvent, ListView, Supplier, Tag, Team, TeamMember, today_utc
from app.register.services import supplier_list, supplier_policy as policy
from app.templating import review_badge
from tests.helpers_collector_foundation import _company, _connection  # noqa: F401
from tests.html_query import one, text  # noqa: F401
from tests.test_custom_role_routes import _person  # noqa: F401
from tests.test_saas_database import seed_saas  # noqa: F401
from tests.test_side_panels_pages import _client, _user  # noqa: F401
from tests.test_software_inventory import feed, grant, product  # noqa: F401


def _names(html: str) -> list[str]:
    doc = document_fromstring(html)
    tables = [t for t in doc.xpath("//main//table") if "supplier-portfolio" in t.classes]
    if not tables:
        return []
    return [text(td) for td in tables[0].xpath("./tbody/tr/td[@data-card='title']")]


def _rows_by_name(html: str) -> dict[str, dict[str, str]]:
    doc = document_fromstring(html)
    table = one([t for t in doc.xpath("//main//table") if "supplier-portfolio" in t.classes], "suppliers table")
    headings = [text(th) for th in table.xpath("./thead/tr/th[@scope='col']")]
    result = {}
    for tr in table.xpath("./tbody/tr"):
        tds = tr.xpath("./td[not(contains(@class, 'card-chip') or contains(@class, 'card-summary'))]")
        cells = dict(zip(headings, [text(td) for td in tds], strict=True))
        result[cells["Name"]] = cells
    return result


def _csv_rows(response) -> tuple[list[str], list[dict[str, str]]]:
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    reader = csv.reader(io.StringIO(response.text.lstrip("\ufeff")))
    rows = list(reader)
    assert rows
    headers = rows[0]
    return headers, [dict(zip(headers, r, strict=True)) for r in rows[1:]]


def _seed_multi_role(db):
    """Create a multi-role portfolio in Company 1 with visible and hidden devices."""
    from dataclasses import replace

    connection = _connection(db, "defender")
    scope = grant(connection)
    feed(db, connection, [
        replace(product(publisher="Omni Tools", device="dev-omni"), name="Omni Desk"),
        replace(product(publisher="Unlinked Pub", device="dev-omni"), name="Mystery App"),
    ], device="dev-omni", serial="S-OMNI")
    feed(db, connection, [replace(product(publisher="Quayside Systems", device="dev-quay"), name="Quayside Dispatch")],
         device="dev-quay", serial="S-QUAY")

    omni = Supplier(
        name="Omni Corp",
        review_outcome="approved",
        country="United Kingdom",
        criticality=3,
        contact_email="sec@omni.example",
        grc_reference="GRC-OMNI",
        notes="Internal review note",
        next_review_date=today_utc() + timedelta(days=165),
    )
    quayside = Supplier(
        name="Quayside Systems",
        review_outcome="in_progress",
        country="Ireland",
        next_review_date=today_utc() + timedelta(days=45),
    )
    wharf = Supplier(
        name="Channel Wharf",
        review_outcome="approved_conditions",
        next_review_date=today_utc() + timedelta(days=12),
    )
    standalone = Supplier(
        name="Standalone Vendor",
        next_review_date=today_utc() - timedelta(days=5),
    )
    db.add_all([omni, quayside, wharf, standalone])
    db.flush()

    profiles = policy.directory(db, scope)
    omni_pub = next(p for p in profiles.values() if p.name == "Omni Tools")
    policy.link(db, scope, next(iter(omni_pub.publishers)), omni.id, "publisher",
                actor="admin@example.test", reason="Publisher", version=omni_pub.version)

    quay_pub = next(p for p in policy.directory(db, scope).values() if p.name == "Quayside Systems")
    pub_key = next(iter(quay_pub.publishers))
    policy.link(db, scope, pub_key, quayside.id, "publisher",
                actor="admin@example.test", reason="Publisher", version=quay_pub.version)

    quay_after = policy.directory(db, scope)[f"s-{quayside.id}"]
    policy.link(db, scope, pub_key, wharf.id, "reseller",
                actor="admin@example.test", reason="Reseller", version=quay_after.version)

    quay_after2 = policy.directory(db, scope)[f"s-{quayside.id}"]
    policy.link(db, scope, pub_key, omni.id, "operator",
                actor="admin@example.test", reason="Service operator", version=quay_after2.version)

    db.commit()
    return dict(connection=connection, scope=scope, omni=omni, quayside=quayside, wharf=wharf, standalone=standalone)


# ------------------------------------------------------------------ unit tests


def test_review_badge_calm_urgency_rule():
    today = date(2026, 12, 15)
    assert review_badge(None, today=today) == {"tone": "muted", "text": "Not set", "quiet": True}
    assert review_badge(today - timedelta(days=5), today=today) == {"tone": "bad", "text": "Overdue 5 days", "quiet": False}
    assert review_badge(today - timedelta(days=1), today=today) == {"tone": "bad", "text": "Overdue 1 day", "quiet": False}
    assert review_badge(today, today=today) == {"tone": "warn", "text": "Due today", "quiet": False}
    assert review_badge(today + timedelta(days=1), today=today) == {"tone": "warn", "text": "1 day left", "quiet": False}
    assert review_badge(today + timedelta(days=30), today=today) == {"tone": "warn", "text": "30 days left", "quiet": False}
    assert review_badge(today + timedelta(days=31), today=today) == {"tone": "info", "text": "31 days left", "quiet": False}
    assert review_badge(today + timedelta(days=90), today=today) == {"tone": "info", "text": "90 days left", "quiet": False}
    assert review_badge(today + timedelta(days=91), today=today) == {"tone": "", "text": "91 days left", "quiet": True}
    assert review_badge(today + timedelta(days=165), today=today) == {"tone": "", "text": "165 days left", "quiet": True}


def test_parse_roles_and_matches_roles():
    assert supplier_list.parse_roles(QueryParams("")) == ([], "any")
    assert supplier_list.parse_roles(QueryParams("role=reseller&role=publisher&role=reseller")) == (
        ["publisher", "reseller"], "any"
    )
    assert supplier_list.parse_roles(QueryParams("role=publisher&role=operator&role_match=all")) == (
        ["publisher", "operator"], "all"
    )
    with pytest.raises(HTTPException) as exc:
        supplier_list.parse_roles(QueryParams("role=unknown"))
    assert exc.value.status_code == 400
    for bad in ("role_match=xor", "role_match=any&role_match=all"):
        with pytest.raises(HTTPException) as exc:
            supplier_list.parse_roles(QueryParams(bad))
        assert exc.value.status_code == 400

    assert supplier_list.matches_roles({"supplier"}, [], "any") is True
    assert supplier_list.matches_roles({"supplier", "publisher"}, ["publisher", "reseller"], "any") is True
    assert supplier_list.matches_roles({"supplier", "publisher"}, ["publisher", "reseller"], "all") is False
    assert supplier_list.matches_roles({"supplier", "publisher", "reseller"}, ["publisher", "reseller"], "all") is True


# ------------------------------------------------------------------ route & contract tests


def test_multi_role_any_and_all_deduplication_and_counts(db, admin_client):
    _seed_multi_role(db)

    # Default page: no standalone 274 px "Software portfolio" card; compact Portfolio & roles menu present.
    home = admin_client.get("/suppliers")
    assert home.status_code == 200
    assert "Show portfolio" not in home.text
    assert "<legend>Software portfolio</legend>" not in home.text
    assert "Portfolio &amp; roles" in home.text
    assert _names(home.text) == ["Channel Wharf", "Omni Corp", "Quayside Systems", "Standalone Vendor", "Unlinked Pub"]
    doc = document_fromstring(home.text)
    assert text(one(doc.xpath("//output[@data-matches]"), "matches")) == "5 matches"

    # Match any (default): publisher OR operator matches Omni Corp ONCE (never duplicated), Quayside, Unlinked Pub.
    any_res = admin_client.get("/suppliers?role=publisher&role=operator")
    assert any_res.status_code == 200
    assert _names(any_res.text) == ["Omni Corp", "Quayside Systems", "Unlinked Pub"]
    assert text(one(document_fromstring(any_res.text).xpath("//output[@data-matches]"), "matches")) == "3 matches"
    assert "Role is any of Publisher, Service operator" in any_res.text

    # Match all: only Omni Corp holds BOTH publisher and operator simultaneously.
    all_res = admin_client.get("/suppliers?role=publisher&role=operator&role_match=all")
    assert all_res.status_code == 200
    assert _names(all_res.text) == ["Omni Corp"]
    assert text(one(document_fromstring(all_res.text).xpath("//output[@data-matches]"), "matches")) == "1 match"
    assert "Role is all of Publisher, Service operator" in all_res.text

    # Reseller filter matches Channel Wharf (which has no publisher profile of its own).
    reseller = admin_client.get("/suppliers?role=reseller&columns=name,role")
    assert reseller.status_code == 200
    rows = _rows_by_name(reseller.text)
    assert list(rows) == ["Channel Wharf"]
    assert rows["Channel Wharf"]["Role"] == "Supplier, Reseller"

    # Supplier + Publisher (Match all) excludes unlinked discovered publishers.
    both = admin_client.get("/suppliers?role=supplier&role=publisher&role_match=all&columns=name,role")
    assert both.status_code == 200
    rows = _rows_by_name(both.text)
    assert list(rows) == ["Omni Corp", "Quayside Systems"]
    assert rows["Omni Corp"]["Role"] == "Supplier, Publisher, Service operator"
    assert rows["Quayside Systems"]["Role"] == "Supplier, Publisher"

    # Invalid role/match params return 400.
    assert admin_client.get("/suppliers?role=bogus").status_code == 400
    assert admin_client.get("/suppliers?role_match=bogus").status_code == 400


def test_portfolio_isolation_across_delivery_and_companies(db, admin_client, make_asset):
    _seed_multi_role(db)
    saas = seed_saas(db, make_asset)
    second_company = _company(db, "Second company")
    db.commit()

    # In SaaS delivery, installed PublisherLinks (reseller/publisher) do not bleed in; only SaaS operator matches.
    saas_op = admin_client.get("/suppliers?delivery=saas&role=operator")
    assert saas_op.status_code == 200
    assert _names(saas_op.text) == [saas.operator.name]
    assert "Delivery: SaaS" in saas_op.text

    saas_reseller = admin_client.get("/suppliers?delivery=saas&role=reseller")
    assert saas_reseller.status_code == 200
    assert _names(saas_reseller.text) == []
    assert "No suppliers match these filters" in saas_reseller.text

    # Company 2 has no publisher links from Company 1.
    other_co = admin_client.get(f"/suppliers?company_id={second_company.id}&role=reseller")
    assert other_co.status_code == 200
    assert _names(other_co.text) == []
    assert f"Company: {second_company.name}" in other_co.text


def test_restricted_tag_viewer_and_no_assets_role_cannot_infer_hidden_roles(app, db):
    seeded = _seed_multi_role(db)
    editor = _user(db, "editor")
    tag = Tag(name="OmniOnly", name_key="omnionly")
    db.add(tag)
    db.flush()
    omni_asset = next(
        item.asset_id for item in catalogue.evidence(db, seeded["scope"])
        if item.observation.device == "dev-omni"
    )
    db.add_all([AssetTag(asset_id=omni_asset, tag_id=tag.id), AccessLimit(user_id=editor.id, tag_id=tag.id)])
    db.commit()

    limited = _client(app, editor)
    # Quayside's device is hidden, so neither Channel Wharf (reseller) nor Omni Corp (operator on Quayside) holds those roles.
    assert _names(limited.get("/suppliers?role=reseller").text) == []
    assert _names(limited.get("/suppliers?role=operator").text) == []
    assert _names(limited.get("/suppliers?role=publisher&role=operator&role_match=all").text) == []
    # Omni Corp's own publisher device IS visible.
    assert _names(limited.get("/suppliers?role=publisher").text) == ["Omni Corp", "Unlinked Pub"]

    # CSV export respects the exact same tag limit.
    _, limited_csv = _csv_rows(limited.get("/suppliers.csv?role=reseller"))
    assert limited_csv == []

    # Custom role with suppliers: view only (no assets access) sees shared suppliers only, never hidden inventory roles.
    sup_only = _client(app, _person(db, {"areas": {"suppliers": "view"}}, "suponly@example.test"))
    assert _names(sup_only.get("/suppliers").text) == [
        "Channel Wharf", "Omni Corp", "Quayside Systems", "Standalone Vendor"
    ]
    assert "Portfolio &amp; roles" not in sup_only.get("/suppliers").text
    assert _names(sup_only.get("/suppliers?role=publisher").text) == []
    headers, csv_rows = _csv_rows(sup_only.get("/suppliers.csv"))
    assert [r["Name"] for r in csv_rows] == ["Channel Wharf", "Omni Corp", "Quayside Systems", "Standalone Vendor"]
    for hidden_col in ("Portfolio", "Products", "Devices", "Assets", "Contact email", "GRC reference", "Notes"):
        assert hidden_col not in headers


def test_calm_urgency_next_review_dates_on_suppliers_list(db, admin_client):
    _seed_multi_role(db)
    page = admin_client.get("/suppliers")
    assert page.status_code == 200
    doc = document_fromstring(page.text)
    table = one([t for t in doc.xpath("//main//table") if "supplier-portfolio" in t.classes], "suppliers table")
    headings = [text(th) for th in table.xpath("./thead/tr/th[@scope='col']")]
    next_idx = headings.index("Next review")

    cells = {}
    for tr in table.xpath("./tbody/tr"):
        tds = tr.xpath("./td[not(contains(@class, 'card-chip') or contains(@class, 'card-summary'))]")
        cells[text(tds[0])] = tds[next_idx]

    # Overdue (-5d): red .badge.bad
    assert cells["Standalone Vendor"].xpath(".//span[contains(@class, 'badge') and contains(@class, 'bad')]")
    # Due within 30d (+12d): amber .badge.warn
    assert cells["Channel Wharf"].xpath(".//span[contains(@class, 'badge') and contains(@class, 'warn')]")
    # 31-90d (+45d): subtle .badge.info
    assert cells["Quayside Systems"].xpath(".//span[contains(@class, 'badge') and contains(@class, 'info')]")
    # >90d (+165d): quiet plain text (.badge.quiet), NO .badge.ok green pill
    omni_cell = cells["Omni Corp"]
    assert not omni_cell.xpath(".//span[contains(@class, 'badge') and contains(@class, 'ok')]")
    assert "165 days left" in text(one(omni_cell.xpath(".//span[contains(@class, 'quiet')]"), "quiet text"))


def test_saved_views_and_csv_export_parity_and_viewer_redaction(app, db, admin_client):
    _seed_multi_role(db)
    second_company = _company(db, "Other Co")
    admin = db.query(Team).first()
    del admin
    viewer_user = _user(db, "viewer")
    admin_user = db.query(type(viewer_user)).filter_by(email="admin@example.test").one()
    team = Team(name="Procurement", name_key="procurement")
    db.add(team)
    db.flush()
    db.add_all([TeamMember(team_id=team.id, user_id=admin_user.id),
                TeamMember(team_id=team.id, user_id=viewer_user.id)])
    db.commit()

    # Admin saves a shared view with multi-role Match all + Partner use context.
    save_res = admin_client.post(
        "/list-views?action=/suppliers",
        data={
            "csrf_token": admin_client.csrf_token,
            "key": "suppliers",
            "name": "Multi-role partners",
            "team_id": str(team.id),
            "query": "context=partner&delivery=installed&role=publisher&role=operator&role_match=all",
        },
        follow_redirects=False,
    )
    assert save_res.status_code == 303
    saved = db.query(ListView).filter_by(list_key="suppliers", name="Multi-role partners").one()

    # Opening saved view restores all filters and counts for admin AND viewer.
    viewer = _client(app, viewer_user)
    for client in (admin_client, viewer):
        page = client.get(f"/suppliers?saved_view={saved.id}")
        assert page.status_code == 200
        assert _names(page.text) == ["Omni Corp"]
        assert "Use context: Partner" in page.text and "Role is all of Publisher, Service operator" in page.text

    # Admin full CSV export includes editor-only due-diligence fields and full ISO dates.
    admin_headers, admin_rows = _csv_rows(admin_client.get(f"/suppliers.csv?saved_view={saved.id}"))
    assert [r["Name"] for r in admin_rows] == ["Omni Corp"]
    assert admin_rows[0]["Contact email"] == "sec@omni.example"
    assert admin_rows[0]["GRC reference"] == "GRC-OMNI"
    assert admin_rows[0]["Notes"] == "Internal review note"
    assert admin_rows[0]["Next review"] == (today_utc() + timedelta(days=165)).isoformat()
    assert db.query(AuditEvent).filter_by(entity_type="supplier", action="export").count() >= 1

    # Viewer full CSV export matches rows/counts identically, with editor-only columns redacted.
    viewer_headers, viewer_rows = _csv_rows(viewer.get(f"/suppliers.csv?saved_view={saved.id}"))
    assert [r["Name"] for r in viewer_rows] == ["Omni Corp"]
    for secret_col in ("Website", "Contact name", "Contact email", "Company number",
                       "Processes personal data", "Data processing agreement", "Certifications",
                       "Last review date", "GRC reference", "Notes"):
        assert secret_col not in viewer_headers
    assert "sec@omni.example" not in viewer.get(f"/suppliers.csv?saved_view={saved.id}").text

    # Visible-column projection preserves exact column order.
    vis_headers, vis_rows = _csv_rows(
        admin_client.get("/suppliers.csv?role=publisher&role=operator&role_match=all&projection=visible&columns=name,role,next_review")
    )
    assert vis_headers == ["Name", "Role", "Next review"]
    assert vis_rows == [{
        "Name": "Omni Corp",
        "Role": "Supplier, Publisher, Service operator",
        "Next review": (today_utc() + timedelta(days=165)).isoformat(),
    }]

    # A shared view pointing at another company is denied (403) when opened by a non-owner viewer.
    cross_view = ListView(
        company_id=viewer_user.company_id,
        user_id=admin_user.id,
        team_id=team.id,
        list_key="suppliers",
        name="Other co view",
        name_key="other co view",
        query=f"company_id={second_company.id}&role=reseller",
    )
    db.add(cross_view)
    db.commit()
    assert viewer.get(f"/suppliers?saved_view={cross_view.id}").status_code == 403
    assert viewer.get(f"/suppliers.csv?saved_view={cross_view.id}").status_code == 403
