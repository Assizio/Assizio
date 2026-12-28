"""Tests for the integrations admin pages, discovered triage and the CLI sync.

The real connector registry is pointed at ``FakeConnector`` (defined here) by
monkeypatching ``registry._CLASSES``, so the production
``get_connector_class`` / ``available_kinds`` / ``build_connector`` code paths
run unchanged. ``FakeConnector._config`` is a per-test dict that drives what
its ``test()`` / ``fetch_devices()`` return.

Core's tests. Those that need ee/ are in ee/tests/test_integrations.py.
"""

from __future__ import annotations

from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.connectors import registry
from app.connectors.base import Connector, FieldSpec
from app.models import Asset, AuditEvent, User
from tests.html_query import one, text  # noqa: F401
from tests.template_files import product_code  # noqa: F401


SECRET = "super-secret-value-123"


class FakeConnector(Connector):
    """Stand-in for all four real connectors, driven by ``_config``."""

    kind = "fake"
    label = "Fake source"
    fields = (
        FieldSpec("tenant_id", "Tenant ID", required=True, help="The tenant identifier."),
        FieldSpec(
            "environment", "Environment", required=False,
            choices=("production", "staging"), help="Which environment to point at.",
        ),
        FieldSpec("client_secret", "Client secret", secret=True, required=True,
                  help="The application secret."),
        FieldSpec("notes", "Notes", required=False),
    )
    provides_software = False

    _config: dict = {}

    def test(self) -> str:
        if self._config.get("test_error"):
            raise self._config["test_error"]
        return self._config.get("test_message", "Connected: fake API reachable")

    def fetch_devices(self):
        if self._config.get("fetch_error"):
            raise self._config["fetch_error"]
        yield from self._config.get("devices", ())


@pytest.fixture()
def fake_registry(monkeypatch):
    """Point every connector kind at FakeConnector; reset its config per test."""
    monkeypatch.setattr(
        registry, "_CLASSES",
        {kind: ("tests.test_integrations", "FakeConnector") for kind in registry._all_classes()},
    )
    FakeConnector._config = {}
    yield FakeConnector
    FakeConnector._config = {}


@pytest.fixture()
def editor_client(app, db) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    editor = User(email="editor@example.test", display_name="Erin Editor",
                  role="editor", is_active=True)
    db.add(editor)
    db.commit()
    response = client.post(f"/test/sign-in/{editor.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]  # type: ignore[attr-defined]
    return client


@pytest.fixture()
def viewer_client(app, db) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    viewer = User(email="viewer@example.test", display_name="Vic Viewer",
                  role="viewer", is_active=True)
    db.add(viewer)
    db.commit()
    response = client.post(f"/test/sign-in/{viewer.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]  # type: ignore[attr-defined]
    return client


def save_config(client, kind: str = "defender", tenant: str = "tenant-1",
                secret: str = SECRET, environment: str = "production") -> TestClient.Response:
    """POST the configuration form for `kind` and return the response."""
    return client.post(f"/integrations/{kind}", data={
        "csrf_token": client.csrf_token,  # type: ignore[attr-defined]
        "tenant_id": tenant,
        "environment": environment,
        "client_secret": secret,
        "notes": "from tests",
    })


def make_discovered_asset(db, **kwargs) -> Asset:
    defaults = dict(
        name="Discovered laptop",
        asset_tag="DISC-0001",
        category="laptop",
        source="defender",
        discovered=True,
        notes="Seen by the connector",
        last_seen=datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc),
    )
    defaults.update(kwargs)
    asset = Asset(**defaults)
    db.add(asset)
    db.commit()
    return asset


# ------------------------------------------------------------ integrations


def test_integrations_requires_admin(client, editor_client, admin_client, fake_registry):
    response = client.get("/integrations")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")
    assert editor_client.get("/integrations").status_code == 403
    assert editor_client.get("/integrations/defender").status_code == 403
    assert save_config(editor_client).status_code == 403
    response = admin_client.get("/integrations")
    assert response.status_code == 200


def test_missing_encryption_key_is_described_as_not_set_everywhere():
    """#132: one wording for a missing encryption key across services, routes and templates."""
    offenders = [str(p) for p in product_code(".py", ".html")
                 if "ENCRYPTION_KEY is not configured" in p.read_text(encoding="utf-8")]
    assert offenders == []


def test_test_endpoint_unconfigured_404(admin_client, fake_registry):
    assert admin_client.post("/integrations/intune/test",
                             data={"csrf_token": admin_client.csrf_token}).status_code == 404  # type: ignore[attr-defined]


# ---------------------------------------------------------- discovered


def test_discovered_access_and_listing(client, viewer_client, editor_client, db):
    response = client.get("/discovered")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")
    assert viewer_client.get("/discovered").status_code == 403
    make_discovered_asset(db, asset_tag="DISC-0001")
    response = editor_client.get("/discovered")
    assert response.status_code == 200
    assert "DISC-0001" in response.text
    assert "Discovered laptop" in response.text


def test_accept_sets_owner_and_classification(editor_client, db):
    asset = make_discovered_asset(db)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    response = editor_client.post(f"/discovered/{asset.id}/accept", data={
        "csrf_token": editor_client.csrf_token,  # type: ignore[attr-defined]
        "owner_id": str(admin.id),
        "classification": "Confidential",
        "next": "/discovered",
    })
    assert response.status_code == 303
    assert response.headers["location"] == "/discovered"
    db.expire_all()
    assert asset.discovered is False
    assert asset.owner_id == admin.id
    assert asset.classification == "Confidential"
    event = (
        db.query(AuditEvent)
        .filter(AuditEvent.action == "triage", AuditEvent.entity_id == asset.id)
        .one()
    )
    assert event.changes["discovered"] == [True, False]


def test_accept_invalid_classification_changes_nothing(editor_client, db):
    asset = make_discovered_asset(db)
    response = editor_client.post(f"/discovered/{asset.id}/accept", data={
        "csrf_token": editor_client.csrf_token,  # type: ignore[attr-defined]
        "owner_id": "",
        "classification": "Top Secret",
        "next": "/discovered",
    })
    assert response.status_code == 303
    db.expire_all()
    assert asset.discovered is True
    assert asset.classification is None
    page = editor_client.get("/discovered")
    assert "must be one of" in page.text


def test_accept_non_discovered_404(editor_client, db):
    asset = make_discovered_asset(db, discovered=False, asset_tag="DISC-0002")
    response = editor_client.post(f"/discovered/{asset.id}/accept", data={
        "csrf_token": editor_client.csrf_token,  # type: ignore[attr-defined]
        "next": "/discovered",
    })
    assert response.status_code == 404
    db.expire_all()
    assert asset.discovered is False


def test_retire_discovered_asset(editor_client, db):
    asset = make_discovered_asset(db)
    response = editor_client.post(f"/discovered/{asset.id}/retire", data={
        "csrf_token": editor_client.csrf_token,  # type: ignore[attr-defined]
        "next": "/discovered",
    })
    assert response.status_code == 303
    db.expire_all()
    assert asset.discovered is False
    assert asset.lifecycle_stage == "retired"
    event = (
        db.query(AuditEvent)
        .filter(AuditEvent.action == "triage", AuditEvent.entity_id == asset.id)
        .one()
    )
    assert event.changes["lifecycle_stage"] == ["in_use", "retired"]


def test_retire_non_discovered_404(editor_client, db):
    asset = make_discovered_asset(db, discovered=False, asset_tag="DISC-0003")
    response = editor_client.post(f"/discovered/{asset.id}/retire", data={
        "csrf_token": editor_client.csrf_token,  # type: ignore[attr-defined]
    })
    assert response.status_code == 404


def test_next_redirect_allowlist(editor_client, db):
    asset = make_discovered_asset(db)
    other = make_discovered_asset(db, asset_tag="DISC-0004")
    response = editor_client.post(f"/discovered/{asset.id}/accept", data={
        "csrf_token": editor_client.csrf_token,  # type: ignore[attr-defined]
        "next": "https://evil.example/phish",
    })
    assert response.headers["location"] == "/discovered"

    response = editor_client.post(f"/discovered/{other.id}/accept", data={
        "csrf_token": editor_client.csrf_token,  # type: ignore[attr-defined]
        "next": f"/assets/{other.id}",
    })
    assert response.headers["location"] == f"/assets/{other.id}"

    asset = make_discovered_asset(db, asset_tag="DISC-0005")
    response = editor_client.post(f"/discovered/{asset.id}/accept", data={
        "csrf_token": editor_client.csrf_token,  # type: ignore[attr-defined]
        "next": "/assets/1x",
    })
    assert response.headers["location"] == "/discovered"


def _raw_triage_form(page):
    """Keep the original source, including comments, between the triage form's own boundaries."""
    offsets = [0] + [i + 1 for i, char in enumerate(page) if char == "\n"]

    class TriageBounds(HTMLParser):
        start = end = None

        def position(self):
            line, column = self.getpos()
            return offsets[line - 1] + column

        def handle_starttag(self, tag, attrs):
            if tag == "form" and self.start is not None and self.end is None:
                raise AssertionError("Nested form in triage")
            if tag == "form" and dict(attrs).get("id") == "triage":
                assert self.start is None, "Duplicate triage form"
                self.start = self.position()

        def handle_endtag(self, tag):
            if tag == "form" and self.start is not None and self.end is None:
                self.end = self.position()

    bounds = TriageBounds()
    bounds.feed(page)
    bounds.close()
    assert bounds.start is not None and bounds.end is not None
    return page[bounds.start:bounds.end]


def test_the_discovered_page_is_one_triage_form_with_a_tick_box_per_row(editor_client, db):
    """#324 (3.1.0): rows are one line, ticked rows go to the bulk endpoint, a row's own buttons post row=<id>."""
    asset = make_discovered_asset(db)
    page = editor_client.get("/discovered").text
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@action='/discovered/bulk']"), "triage form")
    assert form.get("method") == "post" and form.get("id") == "triage"
    assert {"bulk-form", "triage"} <= set(form.classes)
    row = one(form.xpath(".//tbody/tr[td//a[@href=$url]]", url=f"/assets/{asset.id}"), asset.asset_tag)
    box = one(row.xpath(".//input[@name='ids']"), "asset selection")
    assert box.get("type") == "checkbox" and box.get("value") == str(asset.id)
    label = one(box.xpath("./parent::label"), "selection label")  # it wraps the box, so it is the click target (#878)
    assert text(label) == f"Select {asset.asset_tag} {asset.name}"
    for op in ("accept", "retire"):
        url = f"/discovered/bulk?op={op}"
        button = one(row.xpath(".//button[@formaction=$url]", url=url), op)
        assert button.get("type") == "submit" and text(button) == op.title()
        assert button.get("name") == "row" and button.get("value") == str(asset.id)
    for field in ("triage-owner", "triage-classification"):
        control = one(doc.xpath("//*[@id=$id]", id=field), field)
        assert control.tag == "select" and form in control.iterancestors()
        assert text(one(form.xpath(".//label[@for=$id]", id=field), field))
    assert "/accept" not in _raw_triage_form(page)
    for destination in form.xpath(".//@action | .//@formaction"):
        assert "/accept" not in unquote(destination), destination
    assert "js/bulk-select.js" in page and "js/discovered.js" in page


def _bulk(client, op, **fields):
    data = {"csrf_token": client.csrf_token, **fields}  # type: ignore[attr-defined]
    return client.post(f"/discovered/bulk?op={op}", data=data)


def test_bulk_accept_applies_owner_and_classification_to_every_ticked_row(editor_client, db):
    first = make_discovered_asset(db, asset_tag="DISC-0101")
    second = make_discovered_asset(db, asset_tag="DISC-0102")
    left = make_discovered_asset(db, asset_tag="DISC-0103")
    admin = db.query(User).filter_by(email="admin@example.test").one()
    response = _bulk(editor_client, "accept", ids=[str(first.id), str(second.id)], row="",
                     owner_id=str(admin.id), classification="Confidential")
    assert response.status_code == 303 and response.headers["location"] == "/discovered"
    db.expire_all()
    for asset in (first, second):
        assert asset.discovered is False and asset.owner_id == admin.id and asset.classification == "Confidential"
    assert left.discovered is True
    events = db.query(AuditEvent).filter(AuditEvent.action == "triage").all()
    assert sorted(e.entity_id for e in events) == sorted([first.id, second.id])
    assert "2 assets marked as triaged." in editor_client.get("/discovered").text


def test_a_rows_own_accept_takes_only_that_row(editor_client, db):
    first = make_discovered_asset(db, asset_tag="DISC-0111")
    ticked = make_discovered_asset(db, asset_tag="DISC-0112")
    response = _bulk(editor_client, "accept", ids=[str(ticked.id)], row=["", str(first.id)])
    assert response.status_code == 303
    db.expire_all()
    assert first.discovered is False and ticked.discovered is True


def test_select_all_on_this_page_without_script_uses_the_page_ids(editor_client, db):
    one = make_discovered_asset(db, asset_tag="DISC-0121")
    two = make_discovered_asset(db, asset_tag="DISC-0122")
    response = _bulk(editor_client, "retire", select_page="1", page_ids=f"{one.id},{two.id}")
    assert response.status_code == 303
    db.expire_all()
    assert one.lifecycle_stage == "retired" and two.lifecycle_stage == "retired"
    assert not one.discovered and not two.discovered


def test_bulk_accept_with_a_bad_classification_changes_nothing(editor_client, db):
    asset = make_discovered_asset(db, asset_tag="DISC-0131")
    _bulk(editor_client, "accept", ids=str(asset.id), classification="Top Secret")
    db.expire_all()
    assert asset.discovered is True
    assert "must be one of" in editor_client.get("/discovered").text


def test_bulk_triage_skips_triaged_assets_and_refuses_nothing_ticked(editor_client, db):
    done = make_discovered_asset(db, asset_tag="DISC-0141", discovered=False)
    response = _bulk(editor_client, "retire", ids=str(done.id))
    assert response.status_code == 303
    db.expire_all()
    assert done.lifecycle_stage != "retired"
    assert "Tick at least one asset first." in editor_client.get("/discovered").text
    assert _bulk(editor_client, "delete", ids=str(done.id)).status_code == 400


def test_bulk_triage_needs_an_editor_and_the_csrf_token(viewer_client, editor_client, db):
    asset = make_discovered_asset(db, asset_tag="DISC-0151")
    assert _bulk(viewer_client, "retire", ids=str(asset.id)).status_code == 403
    response = editor_client.post("/discovered/bulk?op=retire", data={"ids": str(asset.id)})
    assert response.status_code in (400, 403)
    db.expire_all()
    assert asset.discovered is True
