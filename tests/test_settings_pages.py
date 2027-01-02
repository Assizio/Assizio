"""Settings and admin pages (2.28.0, in progress): the connectors panel, the audit log and the sync runs table.

Core's tests. Those that need ee/ are in ee/tests/test_settings_pages.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from lxml.html import document_fromstring

from app.models import AuditEvent, Integration, utcnow
from tests.html_query import one, text  # noqa: F401


def _rows(doc):
    """One table row per connection, all connectors together (#628)."""
    return [row for row in doc.iter("tr") if "connection" in row.classes]


def test_the_review_due_filter_keeps_only_connections_with_an_open_review(admin_client, db):
    from app.models import AccessReview, User

    # Two readable connections, including in the exported Core build.
    db.add(Integration(kind="intune", name="North", name_key="north", enabled=True, settings={}))
    intune = Integration(kind="intune", name="South", name_key="south", enabled=True, settings={})
    db.add(intune)
    db.commit()
    admin = db.query(User).first()
    db.add(AccessReview(company_id=intune.company_id, kind="integration", subject_id=intune.id, owner_id=admin.id,
                        purpose="Assets", next_review=utcnow().date() + timedelta(days=90)))
    db.commit()
    doc = document_fromstring(admin_client.get("/integrations").text)
    segment = one(doc.xpath("//nav[@aria-label='Filter connections']"), "filter")
    assert [text(a) for a in segment.xpath("./a")] == ["All (2)", "Review due (1)"]
    due = document_fromstring(admin_client.get("/integrations", params={"review": "due"}).text)
    assert [text(r.find_class("connection__name")[0]) for r in _rows(due)] == ["North"]
    current = one(due.xpath("//nav[@aria-label='Filter connections']/a[@aria-current='true']"), "current")
    assert text(current) == "Review due (1)"


def test_every_connection_row_has_sync_and_test_and_one_more_menu(admin_client, db):
    db.add(Integration(kind="intune", name="North", name_key="north", enabled=True, settings={},
                       last_status="error", last_run_at=utcnow()))
    db.add(Integration(kind="intune", enabled=True, settings={}))
    db.commit()
    page = admin_client.get("/integrations").text
    rows = _rows(document_fromstring(page))
    assert len(rows) == 2
    for row in rows:
        actions = one(row.find_class("row-actions"), "connection actions")
        buttons = actions.xpath("./form/button")
        assert [b.text for b in buttons] == ["Sync now", "Test"]
        assert all({"btn", "secondary", "small"} <= b.classes for b in buttons)
        assert [form.get("method") for form in actions.xpath("./form")] == ["post", "post"]
        assert all(form.xpath("./input[@name='csrf_token']") for form in actions.xpath("./form"))
        menu = one(actions.xpath("./details[contains(@class, 'menu')]"), "more menu")
        name = text(row.find_class("connection__name")[0])
        assert one(menu.xpath("./summary"), "menu button").get("aria-label") == f"More for {name}"
        for suffix in menu.find_class("visually-hidden"):
            suffix.drop_tree()
        assert [text(a) for a in menu.xpath(".//a")] == ["Runs", "Edit"]
        # The phone card keeps the same commands in its own More menu.
        assert one(row.xpath(".//td[@data-card='actions']/div[contains(@class, 'more-menu')]"), "phone menu")
    css = (Path(__file__).resolve().parents[1] / "app/static/css/app.css").read_text(encoding="utf-8")
    assert ".conn-table th.conn-actions-col" in css


def test_the_audit_log_keeps_the_time_on_one_line_and_opens_changes_from_a_disclosure(admin_client, db):
    db.add(AuditEvent(at=datetime(2026, 1, 5, 10, 30), actor="alice@example.test", action="update",
                      entity_type="asset", entity_id=1, summary="Renamed the laptop",
                      changes={"name": ["Old name", "New name"], "notes": [None, "Added"]}))
    db.add(AuditEvent(at=datetime(2026, 1, 5, 11, 0), actor="alice@example.test", action="login",
                      entity_type="user", entity_id=2, summary="Signed in"))
    db.commit()
    page = admin_client.get("/audit").text
    table = one([t for t in document_fromstring(page).iter("table") if "audit" in t.classes], "audit log")
    update = one([row for row in table.xpath("./tbody/tr") if "Renamed the laptop" in text(row)], "asset update")
    assert any("c-when" in td.classes and text(td).startswith("5 Jan") for td in update.findall("td"))
    changes = one(update.xpath(".//details[summary]"), "changes")
    assert text(changes.find("summary")) == "2 fields changed"
    assert "Not set" in map(text, changes.iter("td")) and "&amp;mdash;" not in page
    login = one([row for row in table.xpath("./tbody/tr") if "Signed in" in text(row)], "login")
    assert "None recorded" in map(text, login.find_class("quiet"))
