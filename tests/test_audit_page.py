"""Tests for the audit log page."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import AuditEvent, User
from tests.html_query import one


@pytest.fixture()
def editor_client(app, db):
    client = TestClient(app, follow_redirects=False)
    editor = User(
        email="editor@example.test",
        display_name="Editor Person",
        role="editor",
        is_active=True,
    )
    db.add(editor)
    db.commit()
    response = client.post(f"/test/sign-in/{editor.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.fixture()
def viewer_client(app, db):
    client = TestClient(app, follow_redirects=False)
    viewer = User(
        email="viewer@example.test",
        display_name="View Only",
        role="viewer",
        is_active=True,
    )
    db.add(viewer)
    db.commit()
    response = client.post(f"/test/sign-in/{viewer.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def make_event(
    db,
    at,
    actor="admin@example.test",
    action="create",
    entity_type="asset",
    entity_id=1,
    summary="event summary",
    changes=None,
):
    event = AuditEvent(
        at=at,
        actor=actor,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        summary=summary,
        changes=changes,
    )
    db.add(event)
    db.commit()
    return event


def test_viewer_forbidden(viewer_client):
    assert viewer_client.get("/audit").status_code == 403


def test_editor_can_open_page(editor_client):
    response = editor_client.get("/audit")
    assert response.status_code == 200
    assert "Audit log" in response.text
    assert "No audit events match" in response.text


def test_admin_can_open_page(admin_client):
    assert admin_client.get("/audit").status_code == 200


def test_shows_all_fields_and_links(editor_client, db):
    make_event(
        db,
        datetime(2026, 1, 5, 10, 30),
        actor="alice@example.test",
        action="update",
        entity_type="asset",
        entity_id=1,
        summary="Renamed the laptop",
        changes={"name": ["Old name", "New name"]},
    )
    make_event(
        db,
        datetime(2026, 1, 6, 11, 0),
        entity_type="contract",
        entity_id=2,
        summary="Renewed the lease",
    )
    make_event(db, datetime(2026, 1, 7, 12, 0), entity_type="user", entity_id=3, summary="Made a user")
    response = editor_client.get("/audit")
    assert response.status_code == 200
    for expected in (
        "5 Jan",
        "alice@example.test",
        "Renamed the laptop",
        "Old name",
        "New name",
        "/assets/1",
        "/contracts/2",
        "Made a user",
    ):
        assert expected in response.text


def test_entity_type_filter_narrows(editor_client, db):
    make_event(db, datetime(2026, 1, 5, 10, 0), entity_type="asset", entity_id=1, summary="asset event")
    make_event(db, datetime(2026, 1, 6, 10, 0), entity_type="contract", entity_id=2, summary="contract event")
    response = editor_client.get("/audit", params={"entity_type": "contract"})
    assert response.status_code == 200
    assert "contract event" in response.text
    assert "asset event" not in response.text
    assert "/contracts/2" in response.text
    assert "/assets/1" not in response.text


@pytest.mark.parametrize("word", ["person", "user", "Person"])
def test_person_and_user_find_the_same_history(editor_client, db, word):
    """#149: Settings records a person as "user", the People pages as "person"; either word finds both."""
    make_event(db, datetime(2026, 1, 5, 10, 0), entity_type="user", entity_id=7, summary="settings change")
    make_event(db, datetime(2026, 1, 6, 10, 0), entity_type="person", entity_id=7, summary="people change")
    make_event(db, datetime(2026, 1, 7, 10, 0), entity_type="asset", entity_id=7, summary="asset change")
    page = editor_client.get("/audit", params={"entity_type": word}).text
    assert "settings change" in page and "people change" in page and "asset change" not in page
    doc = document_fromstring(page)
    links = doc.xpath("//a[@href='/people/7']")
    assert len(links) == 2
    for summary in ("settings change", "people change"):
        row = one(doc.xpath("//tbody/tr[td[normalize-space(.)=$summary]]", summary=summary), summary)
        assert len(row.xpath("./td//a[@href='/people/7']")) == 1


def test_actor_filter_is_case_insensitive_contains(editor_client, db):
    make_event(db, datetime(2026, 1, 5, 10, 0), actor="Alice@Example.test", summary="alice event")
    make_event(db, datetime(2026, 1, 6, 10, 0), actor="bob@example.test", summary="bob event")
    response = editor_client.get("/audit", params={"actor": "aLice"})
    assert response.status_code == 200
    assert "alice event" in response.text
    assert "bob event" not in response.text


def test_action_filter_narrows(editor_client, db):
    make_event(db, datetime(2026, 1, 5, 10, 0), action="create", summary="created thing")
    make_event(db, datetime(2026, 1, 6, 10, 0), action="update", summary="updated thing")
    response = editor_client.get("/audit", params={"action": "update"})
    assert response.status_code == 200
    assert "updated thing" in response.text
    assert "created thing" not in response.text


def test_from_to_date_range_inclusive(editor_client, db):
    make_event(db, datetime(2026, 1, 1, 9, 0), summary="january event")
    make_event(db, datetime(2026, 2, 10, 12, 0), summary="february event")
    make_event(db, datetime(2026, 3, 1, 9, 0), summary="march event")
    response = editor_client.get(
        "/audit", params={"from": "2026-01-31", "to": "2026-02-10"}
    )
    assert response.status_code == 200
    assert "february event" in response.text
    assert "january event" not in response.text
    assert "march event" not in response.text


def test_to_date_includes_whole_day(editor_client, db):
    make_event(db, datetime(2026, 2, 10, 23, 59, 59), summary="end of day event")
    response = editor_client.get("/audit", params={"to": "2026-02-10"})
    assert response.status_code == 200
    assert "end of day event" in response.text


def test_invalid_dates_are_reported_not_ignored(editor_client, db):
    """1.1.1 (review pass 4): an unusable date filter shows an error and no events, never the full history."""
    make_event(db, datetime(2026, 2, 10, 12, 0), summary="kept event")
    response = editor_client.get(
        "/audit", params={"from": "not-a-date", "to": "2026-13-40"}
    )
    assert response.status_code == 200
    assert "From date must be a real date" in response.text
    assert "To date must be a real date" in response.text
    assert "kept event" not in response.text


def test_paging(editor_client, db):
    base = datetime(2026, 1, 1, 0, 0, 0)
    for index in range(105):
        make_event(
            db,
            base + timedelta(minutes=index),
            summary=f"event-{index:03d}",
        )
    first = editor_client.get("/audit")
    assert first.status_code == 200
    assert "Page 1 of 2" in first.text
    assert "105 events" in first.text
    # Newest first: the highest index appears on page 1, not the oldest.
    assert "event-104" in first.text
    assert "event-005" in first.text
    assert "event-004" not in first.text
    second = editor_client.get("/audit", params={"page": 2})
    assert second.status_code == 200
    assert "Page 2 of 2" in second.text
    assert "event-004" in second.text
    assert "event-000" in second.text
    assert "event-005" not in second.text
    # The pager preserves filters (page 1 shows the Next link with both params).
    filtered = editor_client.get("/audit", params={"action": "create"})
    assert "Page 1 of 2" in filtered.text
    assert "page=2" in filtered.text
    assert "action=create" in filtered.text
