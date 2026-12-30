"""Admin and support readers use the shared grouped filter contract before paging."""

import json

from lxml.html import document_fromstring

from app.models import Company, User
from tests.html_query import one, text
from tests.test_problem_reports_pages import _make, _support, _user


def group(*children, match="all"):
    return json.dumps({"v": 1, "root": {"match": match, "children": children}})


def condition(field, op, *values):
    return {"field": field, "op": op, "values": list(values)}


def column_headers(page):
    """Read the single list header in order, including required and repeated columns."""
    doc = document_fromstring(page)
    row = one(doc.xpath("//table/thead/tr"), "list header row")
    headers = row.xpath("./th[@scope='col']")
    assert headers and headers == row.xpath("./th | ./td")
    assert headers == doc.xpath("//*[@scope='col']"), "Column outside the list header"
    return [text(header) for header in headers]


def match_total(page):
    doc = document_fromstring(page)
    count = one(doc.xpath("//*[@data-matches]"), "match total")
    one(count.xpath("ancestor::*[@data-list-controls]"), "list controls for match total")
    return text(count)


def test_groups_columns_and_company_precede_counts(admin_client, db):
    other = Company(name="Elsewhere", name_key="elsewhere")
    db.add(other)
    db.flush()
    db.add(User(display_name="LON-hidden", email="hidden@example.test", company_id=other.id, role="viewer"))
    _user(db, "name@example.test", name="LON-01")
    _user(db, "else@example.test", name="PAR-02")
    expr = group(condition("name", "matches", "lon-*"), condition("role", "any_of", "viewer", "editor"),
                 condition("active", "true"), condition("last_used", "empty"))
    page = admin_client.get("/admin/users", params={"expr": expr, "columns": "active,name,removed,email"})
    assert page.status_code == 200 and "LON-01" in page.text
    assert "LON-hidden" not in page.text and "PAR-02" not in page.text
    assert match_total(page.text) == "1 match"
    assert column_headers(page.text) == ["Actions", "Active", "Name", "Email"]
    assert "LON-01" not in admin_client.get("/admin/users", params={"q": "LON-%"}).text
    assert "LON-01" in admin_client.get("/admin/users", params={"q": "LON-"}).text
    assert "LON-01" not in admin_client.get("/admin/users", params={
        "expr": group(condition("last_used", "before", "2027-01-01"))}).text


def test_hidden_predicate_pauses_entire_view_but_old_display_column_is_omitted(admin_client, db):
    _user(db, "staff@example.test", role="staff", name="Sample Staff")
    path = "/admin/users/end-users"
    expr = group(condition("name", "contains", "Sample"), condition("emergency", "false"), match="any")
    result = admin_client.get(path, params={"expr": expr})
    assert "View paused" in result.text and "Sample Staff" not in result.text
    result = admin_client.get(path, params={"columns": "name,emergency"})
    assert "Sample Staff" in result.text
    assert column_headers(result.text) == ["Actions", "Name"]
    for bad in ({"sort": "emergency"}, {"expr": "{"}, {"expr": [expr, expr]}):
        page = admin_client.get(path, params=bad)
        assert "View paused" in page.text and "Sample Staff" not in page.text


def test_report_fields_are_specific_to_the_reader(app, db, admin_client):
    reporter = _user(db, "reporter@example.test", name="Workshop")
    _make(db, app, reporter, kind="feature", title="Inventory", body="Example text")
    support = _support(app, db)
    expr = group(condition("title", "starts_with", "inv"))
    page = admin_client.get("/admin/problem-reports", params={"expr": expr})
    assert "Example text" in page.text
    page = support.get("/support/reports", params={"expr": expr})
    assert "View paused" in page.text and "Workshop" not in page.text
    page = support.get("/support/reports", params={"columns": "title,status", "q": "workshop"})
    assert match_total(page.text) == "1 match"
    assert column_headers(page.text) == ["Report", "Status"]
    page = admin_client.get("/admin/problem-reports", params={"kind": "problem", "expr": expr})
    assert "Example text" not in page.text


def test_audit_bookmark_and_group_are_both_required(admin_client, db):
    from app.platform.services import audit

    audit.record(db, "Reviewer", "update", "person", 42, "Example review")
    db.commit()
    params = {"entity_type": "user", "expr": group(condition("actor", "ends_with", "viewer"))}
    page = admin_client.get("/audit", params=params)
    assert "Example review" in page.text
    params["action"] = "create"
    assert "Example review" not in admin_client.get("/audit", params=params).text
    page = admin_client.get("/audit", params={"expr": group(condition("changes", "not_empty"))})
    assert "View paused" in page.text and "Example review" not in page.text


def test_admin_lists_export_applies_valid_predicate(db):
    """#1072 / F066: export=True filters yielded rows through valid() identically to paged mode."""
    from starlette.datastructures import QueryParams
    from app.models import AuditEvent
    from app.platform.services import admin_lists, audit
    from app.register.services.list_filters import Column, Field

    audit.record(db, "keep@example.test", "update", "asset", 1, "Keep me")
    audit.record(db, "drop@example.test", "update", "asset", 2, "Drop me")
    db.commit()

    query = db.query(AuditEvent).order_by(AuditEvent.id.asc())
    fields = [Field("actor", "Actor", "text", AuditEvent.actor)]
    columns = [Column("actor", "Actor", True)]
    rows, ctx = admin_lists.page(
        query, "audit", "/audit", QueryParams(""), fields, columns, AuditEvent.id,
        valid=lambda ev: ev.actor == "keep@example.test",
        export=True,
    )
    exported = list(rows)
    assert ctx["total"] == 1
    assert [ev.actor for ev in exported] == ["keep@example.test"]
