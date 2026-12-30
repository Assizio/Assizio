"""Tests for the people, suppliers and locations directory routes."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import AuditEvent, Asset, Contract, Location, Supplier, User
from tests.html_query import one, text
from tests import paid_rows


@pytest.fixture()
def editor_client(app, db):
    """Signed-in editor client with a csrf_token attribute."""
    c = TestClient(app, follow_redirects=False)
    editor = User(email="editor@example.test", display_name="Editor Person", role="editor", is_active=True)
    db.add(editor)
    db.commit()
    response = c.post(f"/test/sign-in/{editor.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


@pytest.fixture()
def viewer_client(app, db):
    """Signed-in viewer client with a csrf_token attribute."""
    c = TestClient(app, follow_redirects=False)
    viewer = User(email="viewer@example.test", display_name="View Only", role="viewer", is_active=True)
    db.add(viewer)
    db.commit()
    response = c.post(f"/test/sign-in/{viewer.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


def audit_events(db, entity_type: str, action: str) -> list[AuditEvent]:
    db.expire_all()
    return db.query(AuditEvent).filter_by(entity_type=entity_type, action=action).all()


# ---------------------------------------------------------------------------
# List pages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path, heading", [("/people", "People"), ("/suppliers", "Suppliers"), ("/locations", "Locations")])
def test_list_pages_ok_for_viewer(viewer_client, path, heading):
    response = viewer_client.get(path)
    assert response.status_code == 200
    assert heading in response.text


@pytest.mark.parametrize("path", ["/people/9999", "/suppliers/9999", "/locations/9999"])
def test_unknown_ids_are_404(viewer_client, path):
    assert viewer_client.get(path).status_code == 404


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


def test_person_create_makes_staff_without_password(admin_client, db):
    response = admin_client.post(
        "/people/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": "Alice@Example.test",
            "display_name": "Alice",
            "department": "IT",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/people"
    db.expire_all()
    person = db.query(User).filter_by(email="alice@example.test").one()
    assert person.display_name == "Alice"
    assert person.department == "IT"
    assert person.role == "staff"  # 2.20.0: constants.DEFAULT_NEW_ROLE
    assert person.password_hash is None
    assert person.is_active is True
    events = audit_events(db, "person", "create")
    assert len(events) == 1
    assert events[0].entity_id == person.id


def test_person_duplicate_email_refused(admin_client, db):
    db.add(User(email="dup@example.test", display_name="Dup", role="viewer", is_active=True))
    db.commit()
    before = db.query(User).count()
    response = admin_client.post(
        "/people/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": "dup@example.test",
            "display_name": "Dup Two",
            "department": "",
        },
    )
    assert response.status_code == 200
    assert "already exists" in response.text
    db.expire_all()
    assert db.query(User).count() == before


def test_editor_cannot_change_person_email(admin_client, editor_client, db):
    person = User(email="carol@example.test", display_name="Carol", role="viewer", is_active=True)
    db.add(person)
    db.commit()
    response = editor_client.post(
        f"/people/{person.id}/edit",
        data={
            "csrf_token": editor_client.csrf_token,
            "email": "hacker@example.test",
            "display_name": "Carol Updated",
            "department": "Ops",
        },
    )
    assert response.status_code == 303
    db.expire_all()
    assert person.email == "carol@example.test"
    assert person.display_name == "Carol Updated"
    assert person.department == "Ops"
    assert db.query(User).filter_by(email="hacker@example.test").first() is None


def test_admin_can_change_person_email(admin_client, db):
    person = User(email="dave@example.test", display_name="Dave", role="viewer", is_active=True)
    db.add(person)
    db.commit()
    response = admin_client.post(
        f"/people/{person.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": "dave.new@example.test",
            "display_name": "Dave",
            "department": "",
        },
    )
    assert response.status_code == 303
    db.expire_all()
    assert person.email == "dave.new@example.test"


def test_person_delete_refused_when_owning_asset(admin_client, db, make_asset):
    person = User(email="own@example.test", display_name="Owner", role="viewer", is_active=True)
    db.add(person)
    db.commit()
    make_asset(owner_id=person.id)
    response = admin_client.post(f"/people/{person.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "referenced" in response.text
    db.expire_all()
    assert db.get(User, person.id) is not None


def test_person_delete_refused_when_contract_owner(admin_client, db, make_contract):
    person = User(email="contract-owner@example.test", display_name="Contract Owner", role="viewer", is_active=True)
    db.add(person)
    db.commit()
    make_contract(owner_id=person.id)
    response = admin_client.post(f"/people/{person.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    db.expire_all()
    assert db.get(User, person.id) is not None


def test_person_delete_refused_for_admin_users(admin_client, db):
    other_admin = User(email="boss@example.test", display_name="Boss", role="admin", is_active=True)
    db.add(other_admin)
    db.commit()
    response = admin_client.post(f"/people/{other_admin.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "admin" in response.text.lower()
    db.expire_all()
    assert db.get(User, other_admin.id) is not None


def test_person_delete_refused_for_self(admin_client, db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    response = admin_client.post(f"/people/{admin.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "your own" in response.text
    db.expire_all()
    assert db.get(User, admin.id) is not None


def test_person_delete_works_and_audits(admin_client, db):
    person = User(email="gone@example.test", display_name="Gone", role="viewer", is_active=True)
    db.add(person)
    db.commit()
    person_id = person.id
    response = admin_client.post(f"/people/{person.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    db.expire_all()
    assert db.query(User.id).filter_by(id=person_id).first() is None
    events = audit_events(db, "person", "delete")
    assert len(events) == 1
    assert events[0].entity_id == person_id


def test_people_list_shows_owned_asset_count(admin_client, viewer_client, db, make_asset):
    person = User(email="counter@example.test", display_name="Counter", role="viewer", is_active=True)
    db.add(person)
    db.commit()
    make_asset(owner_id=person.id)
    make_asset(owner_id=person.id)
    response = viewer_client.get("/people")
    assert response.status_code == 200
    assert f"/assets?owner={person.id}" in response.text


def test_people_list_and_person_page_show_access_levels_by_name(admin_client, db):
    """#134 People pages show the raw access level code: both pages use the Account page's labels."""
    from app import constants

    person = User(email="levels@example.test", display_name="Levels", role="staff", is_active=True)
    db.add(person)
    db.commit()
    listing = admin_client.get("/people").text
    doc = document_fromstring(listing)
    row = one(doc.xpath("//tbody/tr[td//a[@href=$url]]", url=f"/people/{person.id}"), "Levels row")
    # Any badge: DDR-020 shows Staff, the usual role, as quiet text (badge quiet) rather than a chip.
    badges = [node for node in doc.iter("*") if "badge" in node.classes]
    assert any(text(badge) == constants.ROLE_LABELS["staff"] and row in badge.iterancestors()
               for badge in badges)
    assert "staff" not in [text(badge) for badge in badges]
    page = admin_client.get(f"/people/{person.id}").text
    # An admin sees the role once, in the Sign-in card; the Person card does not repeat it.
    assert page.count(constants.ROLE_LABELS["staff"]) >= 1
    assert "staff" not in [text(value) for value in document_fromstring(page).iter("dd")]


# ---------------------------------------------------------------------------
# Suppliers
# ---------------------------------------------------------------------------


def test_supplier_create_and_audit(editor_client, db):
    response = editor_client.post(
        "/suppliers/new",
        data={
            "csrf_token": editor_client.csrf_token,
            "name": "Acme Ltd",
            "website": "https://acme.example",
            "contact_name": "Bob",
            "contact_email": "bob@acme.example",
            "notes": "Main vendor",
        },
    )
    assert response.status_code == 303
    db.expire_all()
    supplier = db.query(Supplier).filter_by(name="Acme Ltd").one()
    assert supplier.website == "https://acme.example"
    assert supplier.contact_name == "Bob"
    events = audit_events(db, "supplier", "create")
    assert len(events) == 1
    assert events[0].entity_id == supplier.id


def test_supplier_bad_website_refused(editor_client, db):
    response = editor_client.post(
        "/suppliers/new",
        data={
            "csrf_token": editor_client.csrf_token,
            "name": "NoScheme",
            "website": "acme.example",
            "contact_name": "",
            "contact_email": "",
            "notes": "",
        },
    )
    assert response.status_code == 200
    assert "http" in response.text
    db.expire_all()
    assert db.query(Supplier).filter_by(name="NoScheme").first() is None


def test_supplier_edit_writes_diff(editor_client, db):
    supplier = Supplier(name="Beta", website=None)
    db.add(supplier)
    db.commit()
    response = editor_client.post(
        f"/suppliers/{supplier.id}/edit",
        data={
            "csrf_token": editor_client.csrf_token,
            "name": "Beta",
            "website": "http://beta.example",
            "contact_name": "Cara",
            "contact_email": "",
            "notes": "",
        },
    )
    assert response.status_code == 303
    db.expire_all()
    assert supplier.website == "http://beta.example"
    assert supplier.contact_name == "Cara"
    events = audit_events(db, "supplier", "update")
    assert len(events) == 1
    assert events[0].changes["website"] == [None, "http://beta.example"]


def test_supplier_delete_refused_when_referenced(admin_client, db, make_asset):
    supplier = Supplier(name="Referenced")
    db.add(supplier)
    db.commit()
    make_asset(supplier_id=supplier.id)
    response = admin_client.post(f"/suppliers/{supplier.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "referenced" in response.text
    db.expire_all()
    assert db.get(Supplier, supplier.id) is not None


def test_supplier_delete_refused_when_contract_references(admin_client, db, make_contract):
    supplier = Supplier(name="Contract supplier")
    db.add(supplier)
    db.commit()
    make_contract(supplier_id=supplier.id)
    response = admin_client.post(f"/suppliers/{supplier.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    db.expire_all()
    assert db.get(Supplier, supplier.id) is not None


def test_supplier_delete_works(admin_client, db):
    supplier = Supplier(name="Free")
    db.add(supplier)
    db.commit()
    supplier_id = supplier.id
    response = admin_client.post(f"/suppliers/{supplier.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    db.expire_all()
    assert db.query(Supplier.id).filter_by(id=supplier_id).first() is None
    assert len(audit_events(db, "supplier", "delete")) == 1


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def test_location_create_and_edit(editor_client, db):
    response = editor_client.post(
        "/locations/new",
        data={
            "csrf_token": editor_client.csrf_token,
            "name": "Head Office",
            "kind": "Office",
            "address": "1 High Street",
        },
    )
    assert response.status_code == 303
    db.expire_all()
    location = db.query(Location).filter_by(name="Head Office").one()
    assert location.kind == "Office"
    assert location.address == "1 High Street"

    response = editor_client.post(
        f"/locations/{location.id}/edit",
        data={
            "csrf_token": editor_client.csrf_token,
            "name": "Head Office",
            "kind": "Office",
            "address": "2 High Street",
        },
    )
    assert response.status_code == 303
    db.expire_all()
    assert location.address == "2 High Street"
    events = audit_events(db, "location", "update")
    assert len(events) == 1
    assert events[0].changes["address"] == ["1 High Street", "2 High Street"]


def test_location_delete_refused_when_referenced(admin_client, db, make_asset):
    location = Location(name="Busy site")
    db.add(location)
    db.commit()
    make_asset(location_id=location.id)
    response = admin_client.post(f"/locations/{location.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "referenced" in response.text
    db.expire_all()
    assert db.get(Location, location.id) is not None


def test_location_delete_works(admin_client, db):
    location = Location(name="Quiet site")
    db.add(location)
    db.commit()
    location_id = location.id
    response = admin_client.post(f"/locations/{location.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    db.expire_all()
    assert db.query(Location.id).filter_by(id=location_id).first() is None
    assert len(audit_events(db, "location", "delete")) == 1


def test_location_duplicate_name_refused(editor_client, db):
    db.add(Location(name="Same"))
    db.commit()
    response = editor_client.post(
        "/locations/new",
        data={"csrf_token": editor_client.csrf_token, "name": "Same", "kind": "", "address": ""},
    )
    assert response.status_code == 200
    assert "already exists" in response.text
    db.expire_all()
    assert db.query(Location).count() == 1


# ---------------------------------------------------------------------------
# Person erasure (pseudonymisation) and the subject-access export (#498; docs/HOUSEKEEPING-SPEC.md)
# ---------------------------------------------------------------------------

import io
import json
import re
import secrets
import zipfile
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import models
from app.db import Base
from app.platform import extensions
from app.platform.services import permissions, pseudonymise
from app.register.services import person_erasure, tags

HAS_INTELLIGENCE = extensions.load().has("ee.intelligence")  # its tables exist only when it is installed (#1007)

TENANT = "11111111-1111-1111-1111-111111111111"
SUBJECT = ("tara.target@erase.test", "Tara Target", "aaaaaaaa-0000-0000-0000-000000000001",
           "aaaaaaaa-0000-0000-0000-000000000002")
BYSTANDER = ("bea.bystander@erase.test", "Bea Bystander", "bbbbbbbb-0000-0000-0000-000000000001",
             "bbbbbbbb-0000-0000-0000-000000000002")
# Where the person's name may stay: an asset's name is free text the register cannot search by name.
NAME_MAY_STAY = {("assets", "name")}
# Configuration is never edited, only reported.
LEFT_ALONE = {("app_settings", "value")}


def _new_person(db, who):
    email, name, oid, _alt = who
    person = User(email=email, display_name=name, department="Ops", role="editor", entra_tenant_id=TENANT,
                  entra_object_id=oid, description=f"About {name}", notes="n")
    db.add(person)
    db.flush()
    return person


def _fill(db, person, who, admin):
    """One row of every kind of record in the map for ``person``, each holding their name or address."""
    e, n, oid, alt = who
    alt_email = f"adm-{e}"
    now = datetime(2026, 12, 1, 9, 0)
    p = person.id
    asset = models.Asset(asset_tag=f"HW-9{p:05d}", name=f"Laptop {p}", category="hardware", owner_id=p,
                         notes=f"Ask {e} first", attributes={"contact": e})
    other = models.Asset(asset_tag=f"HW-8{p:05d}", name=f"{n}'s desk", category="hardware", custodian_id=p)
    db.add_all([asset, other])
    db.flush()
    tag = tags.create_tag(db, f"tag-{p}", "test")
    team = models.Team(name=f"Team {p}", name_key=f"team {p}", notes=f"lead {e}")
    db.add_all([models.Contract(name=f"Contract {p}", kind="subscription", owner_id=p, notes=e),
                models.Supplier(name=f"Supplier {p}", contact_name=n, contact_email=e), team])
    db.flush()
    comment = models.Comment(asset_id=asset.id, author_id=p, body=f"Mail {e}")
    page_comment = models.Comment(person_id=p, author_id=admin.id, body=f"{n} is on leave")
    request = models.SoftwareRequest(application_name=f"App {p}", decision="approved", requester_email=e,
                                     application_owner=n, owner_id=p, created_by=e)
    db.add_all([comment, page_comment, request])
    db.flush()
    report = models.ProblemReport(uid=secrets.token_hex(16), kind="problem", body=f"I am {n}, reach me on {e}",
                                  app_version="3.6.1", created_by_id=p, reporter_email=e, reporter_name=n)
    db.add(report)
    db.flush()
    product = models.LicenceProduct(tenant_id=TENANT, sku_id=f"sku-{p}")
    app_row = models.DirectoryApp(tenant_id=TENANT, object_id=f"app-{p}", kind="app", owner_object_ids=[oid])
    site = models.SharePointSite(tenant_id=TENANT, site_id=f"site-{p}", owner_object_ids=[oid])
    alert = models.CoverageAlert(name=f"Alert {p}", name_key=f"alert {p}", created_by=e, updated_by=e, recipients=[e])
    alerts = models.AlertList(name=f"List {p}", name_key=f"list {p}", kinds={}, created_by=e, updated_by=e, recipients=[e])
    db.add_all([product, app_row, site, alert, alerts, models.StockTake(started_by=e, finished_by=e, status="finished")])
    db.flush()
    stock = db.query(models.StockTake).filter_by(started_by=e).one()
    db.add_all([
        models.TeamMember(team_id=team.id, user_id=p),
        models.SavedFilter(user_id=p, name="Mine", name_key="mine", query=f"owner={e}"),
        models.ListView(user_id=p, company_id=person.company_id, list_key="assets", name="Saved assets",
                        name_key="saved assets", query="columns=name,asset_tag"),
        models.LabelPreference(user_id=p, preset="a4", fields=[]),
        models.AccessLimit(tag_id=tag.id, user_id=p),
        models.StockTakeItem(stock_take_id=stock.id, asset_id=asset.id, asset_tag=asset.asset_tag, seen_by=e),
        models.AssetConfirmation(asset_id=asset.id, kind="owner", user_id=p, actor=e),
        models.SoftwareMapping(company_id=asset.company_id, kind="publisher", lookup="example ltd", target="example",
                               actor=e, changed_at=now, detail={}),
        models.AssetCheckout(asset_id=other.id, user_id=p, recipient_email=e, recipient_name=n, checked_out_at=now,
                             checked_out_by=admin.email, notes=f"given to {e}"),
        models.SoftwareReview(request_id=request.id, stage="infrastructure", reviewer=n),
        models.CommentMention(comment_id=comment.id, user_id=p),
        models.RecordFollow(user_id=p, asset_id=asset.id),
        models.Notification(user_id=p, kind="mention", event="mentioned", asset_id=asset.id),
        models.NotificationPreference(user_id=p, kind="mention", channel="off"),
        models.ServiceRequest(sender_id=p, sender_email=e, recipients=[e, "desk@example.test"]),
        models.SuggestionDismissal(check_key="leaver", subject_key=f"account:{TENANT}:{oid}", dismissed_by=e),
        models.DirectoryAccount(tenant_id=TENANT, entra_object_id=oid, user_id=p, display_name=n, email=e),
        models.DirectoryAccount(tenant_id=TENANT, entra_object_id=alt, user_id=p, display_name=f"{n} (admin)", email=alt_email),
        models.PersonDirectoryLink(person_id=p, tenant_id=TENANT, entra_object_id=alt, created_by=admin.email),
        models.DirectoryRoleAssignment(tenant_id=TENANT, principal_object_id=alt, role_definition_id="r1",
                                       role_name="Global Administrator"),
        models.LicenceHolder(product_id=product.id, entra_object_id=oid, user_id=p, display_name=n, email=e),
        models.Mailbox(tenant_id=TENANT, object_id=oid, person_id=p, display_name=n, user_principal_name=e,
                       primary_smtp=e, kind="user"),
        models.Mailbox(tenant_id=TENANT, object_id=f"shared-{p}", display_name="Shared", kind="shared", full_access=[e, "x@example.test"]),
        models.DirectoryAppAssignment(directory_app_id=app_row.id, principal_object_id=oid),
        models.SharePointSiteMember(sharepoint_site_id=site.id, entra_object_id=oid),
        models.SourceRecord(source="intune", external_id=f"dev-{p}", asset_id=asset.id,
                            payload={"hostname": "h1", "assigned_user_email": e}),
        models.AuditEvent(actor=e, action="update", entity_type="asset", entity_id=asset.id, summary=f"Updated HW by {n}"),
        models.AuditEvent(actor=admin.email, action="update", entity_type="person", entity_id=p,
                          summary=f"Updated person {n} ({e})", changes={"display_name": ["Old", n], "email": [e, e]}),
        models.AuditEvent(actor=admin.email, action="create", entity_type="asset", entity_id=asset.id,
                          summary=f"Handed to {e}", changes={"owner": {"new": e}}),
        models.EmailLog(template_key="invite", recipient=e, subject=f"Welcome {n}", transport="smtp", status="sent",
                        actor=admin.email),
        models.ProblemReply(report_id=report.id, body=f"Replying to {e}", author_label="Support"),
        models.ApiToken(name="feed", token_sha256=models.hash_token(secrets.token_hex(8)), created_by=p),
        models.UserInvitation(user_id=p, token_sha256=models.hash_token(secrets.token_hex(8)),
                              expires_at=now + timedelta(days=3), created_by=admin.email),
        models.UserRecoveryCode(user_id=p, code_index="abcd", code_hash="h"),
        models.PasswordReset(user_id=p, token_sha256=models.hash_token(secrets.token_hex(8)), expires_at=now),
        models.Job(kind="import", actor=e),
        models.AppSetting(key=f"note-{p}", value={"by": "x"}, updated_by=e),
        models.CoverageAlertPerson(alert_id=alert.id, user_id=p),
        models.AlertListPerson(alert_list_id=alerts.id, user_id=p),
        models.AlertSend(kind="coverage", source_id=alert.id, run_key=f"r{p}", address=e),
        models.CoverageAlertExclusion(asset_id=asset.id, tool="defender", created_by=e),
        models.Dashboard(owner_id=p, tiles=[], updated_by=e),
        models.Report(name=f"Report {p}", record_type="assets", owner_id=p),
    ])
    db.flush()
    if HAS_INTELLIGENCE:
        from ee.intelligence.ai.models import AssistantGrant, QuickAnswerDraft, QuickAnswerLookup

        draft = QuickAnswerDraft(report_id=report.id, requested_by=admin.email, text=f"Hi {n}, thanks")
        db.add(draft)
        db.flush()
        db.add_all([
            QuickAnswerLookup(draft_id=draft.id, tool="search", arguments={"q": e}),
            AssistantGrant(user_id=p, client_id="c", client_name="Helper", resource="r", via="password", stamp="s"),
        ])
        db.flush()


@pytest.fixture()
def erasure_world(app, db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    subject = _new_person(db, SUBJECT)
    bystander = _new_person(db, BYSTANDER)
    _fill(db, subject, SUBJECT, admin)
    _fill(db, bystander, BYSTANDER, admin)
    db.add(models.AppSetting(key="reply_to", value={"address": SUBJECT[0]}, updated_by="admin@example.test"))
    db.commit()
    return admin, subject, bystander


def _signed_in(app, user):
    c = TestClient(app, follow_redirects=False)
    response = c.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


def _rows(db, table):
    return [dict(r._mapping) for r in db.execute(select(table)).all()]


def _text(value) -> str:
    return json.dumps(value, default=str, ensure_ascii=False).casefold()


def _all_rows(db):
    return {t.name: [_text(r) for r in _rows(db, t)] for t in Base.metadata.sorted_tables}


def _traces(db, needles, skip_columns=frozenset()):
    """(table, column) of every cell anywhere in the database that still holds one of ``needles``."""
    found = set()
    for table in Base.metadata.sorted_tables:
        for row in _rows(db, table):
            for column, value in row.items():
                if (table.name, column) in skip_columns:
                    continue
                if any(needle.casefold() in _text(value) for needle in needles):
                    found.add((table.name, column))
    return found


def _erase(client, person, name=None):
    return client.post(f"/people/{person.id}/erase",
                       data={"csrf_token": client.csrf_token, "confirm_name": name or person.display_name})


def test_erasure_the_erase_action_names_the_person_and_says_it_cannot_be_undone(admin_client, erasure_world):
    _admin, subject, _b = erasure_world
    page = admin_client.get(f"/people/{subject.id}/erase").text
    assert "Tara Target" in page and "This cannot be undone" in page and "What will happen" in page
    target = f"/people/{subject.id}/erase"
    form = one(document_fromstring(page).xpath("//form[@action=$url]", url=target), "erasure form")
    assert form.get("method") == "post" and form.xpath(".//input[@name='confirm_name']")
    detail = document_fromstring(admin_client.get(f"/people/{subject.id}").text)
    assert text(one(detail.xpath("//a[@href=$url]", url=target), "erasure link")) == "Erase this person…"


def test_erasure_erasing_needs_the_name_typed(admin_client, db, erasure_world):
    _admin, subject, _b = erasure_world
    response = _erase(admin_client, subject, name="someone else")
    assert response.status_code == 200 and "Type the person" in response.text
    db.expire_all()
    assert db.get(User, subject.id).email == SUBJECT[0]


def test_erasure_every_record_in_the_map_is_pseudonymised_and_nothing_of_the_person_is_left(admin_client, db, erasure_world):
    _admin, subject, _b = erasure_world
    before = {t: len(rows) for t, rows in _all_rows(db).items()}
    assert _erase(admin_client, subject).status_code == 303
    db.expire_all()
    person = db.get(User, subject.id)
    assert person.email.endswith("@erased.invalid") and person.display_name.startswith("Erased person ")
    assert person.is_active is False and person.account is None
    assert (person.department, person.description, person.notes) == (None, "", "")
    needles = [SUBJECT[0], f"adm-{SUBJECT[0]}", SUBJECT[2], SUBJECT[3]]
    assert _traces(db, needles, LEFT_ALONE) == set()
    assert _traces(db, [SUBJECT[1]], LEFT_ALONE | NAME_MAY_STAY) == set()
    # Records that are history stay: the same number of rows, except what existed only for the person.
    after = {t: len(rows) for t, rows in _all_rows(db).items()}
    kept = ("audit_events", "email_log", "problem_reports", "asset_confirmations", "asset_checkouts", "stock_takes",
            "stock_take_items", "source_records", "comments", "software_requests", "assets", "contracts", "suppliers")
    for table in kept:
        # the audit log only grows (the erasure entry, and the hand-over of their reports and dashboard)
        assert (after[table] >= before[table] + 1) if table == "audit_events" else (after[table] == before[table]), table
    for table in ("sign_in_accounts", "api_tokens", "saved_filters", "list_views", "team_members", "directory_accounts", "licence_holders",
                  "user_recovery_codes", "password_resets", "user_invitations", "notifications", "record_follows",
                  "access_limits", "label_preferences", "coverage_alert_people", "alert_list_people",
                  "alert_sends", "directory_role_assignments", "person_directory_links", "directory_app_assignments",
                  "sharepoint_site_members", "notification_preferences",
                  *(("assistant_grants",) if HAS_INTELLIGENCE else ())):
        assert after[table] < before[table], table


def test_erasure_retains_repeated_view_conditions_without_the_address(admin_client, db, erasure_world):
    from urllib.parse import parse_qsl, urlencode

    admin, subject, other = erasure_world
    pairs = [("stage", "active"), ("stage", "loan"), ("q", subject.email)]
    view = models.ListView(user_id=other.id, company_id=other.company_id, list_key="assets",
                           name=subject.email, name_key=subject.email.lower(), query=urlencode(pairs))
    db.add(view)
    db.commit()
    assert _erase(admin_client, subject).status_code == 303
    db.expire_all()
    assert view.user_id == other.id and subject.email.endswith("@erased.invalid")
    assert parse_qsl(view.query) == pairs[:2] + [("q", subject.email)]
    assert pairs[-1][1] not in view.name and view.name_key == view.name.lower()


def test_erasure_one_reference_runs_through_every_record_so_the_history_still_reads(admin_client, db, erasure_world):
    _admin, subject, _b = erasure_world
    _erase(admin_client, subject)
    db.expire_all()
    ref = db.get(User, subject.id).display_name.removeprefix("Erased person ")
    assert re.fullmatch(r"[0-9a-f]{12}", ref)
    token = f"erased-{ref}@erased.invalid"
    assert db.query(models.AuditEvent).filter_by(actor=token).count() == 1
    assert db.query(models.EmailLog).filter_by(recipient=token).count() == 1
    assert db.query(models.AssetConfirmation).filter_by(actor=token).count() == 1
    assert db.query(models.SoftwareMapping).filter_by(actor=token).one().target == "example"
    assert db.query(models.StockTake).filter_by(started_by=token).count() == 1
    report = db.query(models.ProblemReport).filter_by(created_by_id=subject.id).one()
    assert (report.reporter_email, report.reporter_name) == (token, f"Erased person {ref}")
    assert token in report.body and f"Erased person {ref}" in report.body
    assert db.query(models.SourceRecord).filter_by(external_id=f"dev-{subject.id}").one().payload["assigned_user_email"] == token
    checkout = db.query(models.AssetCheckout).filter_by(user_id=subject.id).one()
    assert (checkout.recipient_email, checkout.recipient_name) == (token, f"Erased person {ref}")
    # the asset they owned still points at them, and the person page still opens
    assert db.query(models.Asset).filter_by(owner_id=subject.id).count() == 1
    assert db.query(models.Report).filter_by(owner_id=subject.id).count() == 0  # handed to the administrator
    assert admin_client.get(f"/people/{subject.id}").status_code == 200


def test_erasure_the_token_is_random_and_not_derived_from_the_person(db, erasure_world):
    _admin, subject, _b = erasure_world
    a = pseudonymise.ident_of(db, subject)
    b = pseudonymise.ident_of(db, subject)
    assert a.ref != b.ref and re.fullmatch(r"[0-9a-f]{12}", a.ref)
    assert "tara" not in a.token_email and "target" not in a.token_name.casefold()
    import hashlib
    for text in (SUBJECT[0], SUBJECT[1], str(subject.id)):
        assert a.ref != hashlib.sha256(text.encode()).hexdigest()[:12]


def test_erasure_nothing_about_another_person_changes(admin_client, db, erasure_world):
    _admin, subject, bystander = erasure_world

    def mine():
        rows = {}
        for table in Base.metadata.sorted_tables:
            for row in _rows(db, table):
                text = _text(row)
                if BYSTANDER[0] in text or BYSTANDER[1].casefold() in text or text.count(f'"{bystander.id}"') or \
                        (table.name == "sign_in_accounts" and row["person_id"] == bystander.id):
                    rows.setdefault(table.name, []).append(text)
        return {k: sorted(v) for k, v in rows.items()}

    before = mine()
    assert len(before) > 25  # the bystander really is in the map's tables
    _erase(admin_client, subject)
    db.expire_all()
    after = mine()
    changed = {t for t in set(before) | set(after) if before.get(t) != after.get(t)}
    # The erasure's own audit entry never mentions the bystander; shared rows (the audit log of the subject's
    # person page) are the only thing that may differ, and none holds the bystander's data.
    assert changed == set(), changed
    other = db.get(User, bystander.id)
    assert other.email == BYSTANDER[0] and other.display_name == BYSTANDER[1] and other.account is not None


def test_erasure_the_erasure_is_audited_without_the_persons_details(admin_client, db, erasure_world):
    admin, subject, _b = erasure_world
    _erase(admin_client, subject)
    db.expire_all()
    event = db.query(models.AuditEvent).filter_by(action="erase").one()
    assert event.actor == admin.email and event.entity_type == "person" and event.entity_id == subject.id
    assert event.at is not None and event.summary.startswith("Erased Erased person ")
    blob = _text([event.summary, event.changes])
    assert SUBJECT[0] not in blob and SUBJECT[1].casefold() not in blob
    assert event.changes["records_changed"]["audit_log"] >= 3
    assert event.changes["settings_still_naming_address"] == 1  # reported, never edited
    assert db.get(models.AppSetting, "reply_to").value == {"address": SUBJECT[0]}


def test_erasure_a_failure_part_way_leaves_everything_as_it_was(app, db, erasure_world, monkeypatch):
    _admin, subject, _b = erasure_world
    before = _all_rows(db)
    kinds = list(person_erasure.ALL_KINDS)
    last = len(kinds) - 1
    from dataclasses import replace as dc_replace

    def boom(session, ident):
        raise RuntimeError("the last step fails")

    kinds[last] = dc_replace(kinds[last], scrub=boom)  # the person's own record, after every other kind has run
    monkeypatch.setattr(person_erasure, "ALL_KINDS", tuple(kinds))
    client = _signed_in(app, db.query(User).filter_by(email="admin@example.test").one())
    client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    token = client.post(f"/test/sign-in/{admin.id}").json()["csrf"]
    response = client.post(f"/people/{subject.id}/erase", data={"csrf_token": token, "confirm_name": SUBJECT[1]})
    assert response.status_code == 500
    db.expire_all()
    assert _all_rows(db) == before


@pytest.mark.parametrize("who", ["editor", "viewer", "staff", "custom", "limited"])
def test_erasure_nobody_but_an_unlimited_admin_can_erase_or_export(app, db, erasure_world, who):
    _admin, subject, _b = erasure_world
    people = {
        "editor": User(email="ed@erase.test", display_name="Ed Editor", role="editor"),
        "viewer": User(email="vi@erase.test", display_name="Vi Viewer", role="viewer"),
        "staff": User(email="st@erase.test", display_name="Sam Staff", role="staff"),
        "limited": User(email="lim@erase.test", display_name="Lim Admin", role="admin"),
    }
    role = models.CustomRole(name="Helpdesk", name_key="helpdesk", permissions=permissions.to_json(
        permissions.Grants(areas={"people": "edit", "assets": "edit"}, actions=frozenset())))
    db.add(role)
    db.flush()
    people["custom"] = User(email="desk@erase.test", display_name="Dee Desk", role="custom", custom_role_id=role.id)
    db.add_all(people.values())
    db.flush()
    office = tags.create_tag(db, "Office A", "test")
    paid_rows.set_limits(db, [office.id], "test", user=people["limited"])
    db.commit()
    before = _all_rows(db)
    client = _signed_in(app, people[who])
    assert client.get(f"/people/{subject.id}/erase").status_code == 403
    assert _erase(client, subject).status_code == 403
    assert client.post(f"/people/{subject.id}/export", data={"csrf_token": client.csrf_token}).status_code == 403
    db.expire_all()
    assert _all_rows(db) == before  # no data changed and no export was audited


def test_erasure_the_erase_and_export_routes_refuse_a_missing_csrf_token(admin_client, db, erasure_world):
    _admin, subject, _b = erasure_world
    assert admin_client.post(f"/people/{subject.id}/erase", data={"confirm_name": SUBJECT[1]}).status_code == 403
    assert admin_client.post(f"/people/{subject.id}/export").status_code == 403
    assert db.get(User, subject.id).email == SUBJECT[0]


def test_erasure_an_admin_a_self_and_an_erased_person_cannot_be_erased(admin_client, db, erasure_world):
    admin, subject, _b = erasure_world
    other_admin = User(email="adm2@erase.test", display_name="Other Admin", role="admin")
    db.add(other_admin)
    db.commit()
    for target in (admin, other_admin):
        assert _erase(admin_client, target).status_code == 303
        db.expire_all()
        assert "@erased.invalid" not in db.get(User, target.id).email
    _erase(admin_client, subject)
    again = _erase(admin_client, subject, name=db.get(User, subject.id).display_name)
    assert again.status_code == 303 and db.query(models.AuditEvent).filter_by(action="erase").count() == 1


def _workbook(body: bytes) -> dict[str, list[list[str]]]:
    """The sheets of an xlsx as {sheet name: rows of text} (the file is a zip of XML; no spreadsheet library needed)."""
    z = zipfile.ZipFile(io.BytesIO(body))
    shared = [re.sub(r"<[^>]+>", "", si) for si in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode(), re.S)]
    import html
    shared = [html.unescape(s) for s in shared]
    names = re.findall(r'<sheet name="([^"]+)" sheetId="(\d+)"', z.read("xl/workbook.xml").decode())
    out = {}
    for name, sheet_id in names:
        xml = z.read(f"xl/worksheets/sheet{sheet_id}.xml").decode()
        rows = []
        for row in re.findall(r"<row [^>]*>(.*?)</row>", xml, re.S):
            rows.append([shared[int(v)] for v in re.findall(r'<c [^>]*t="s"[^>]*><v>(\d+)</v>', row)])
        out[html.unescape(name)] = rows
    return out


def test_erasure_the_export_holds_each_kind_of_record_and_is_audited(admin_client, db, erasure_world):
    admin, subject, bystander = erasure_world
    response = admin_client.post(f"/people/{subject.id}/export", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "attachment" in response.headers["content-disposition"] and "no-store" in response.headers["cache-control"]
    book = _workbook(response.content)
    about = " ".join(" ".join(r) for r in book["About this export"])
    assert SUBJECT[1] in about and "Not included" in about
    body = _text(book)
    # every kind that has rows for this person has its own sheet, and the sheet holds them
    expected = pseudonymise.stored_kinds(db, person_erasure.all_kinds())
    sheets = {name.split(" ", 1)[1]: rows for name, rows in book.items() if name != "About this export"}
    for kind in expected:
        if kind.key in ("comment_mentions",):
            continue
        assert kind.title[:28].rstrip() in " ".join(sheets) or kind.title[:28] in about, kind.key
    assert len(sheets) >= 30
    must_have = [SUBJECT[0], "Laptop", "Global Administrator", "HW-9"]
    if any(k.key == "assistant_grants" for k in expected):
        must_have.append("Helper")
    for must in must_have:
        assert must.casefold() in body, must
    assert BYSTANDER[0] not in body and BYSTANDER[1].casefold() not in body  # nothing of anyone else
    # credentials are never exported
    assert "password_hash" not in body and "token_sha256" not in body and "mfa_secret" not in body
    db.expire_all()
    event = db.query(models.AuditEvent).filter_by(action="export").one()
    assert event.actor == admin.email and event.entity_id == subject.id
    assert db.get(User, subject.id).email == SUBJECT[0]  # an export changes nothing


def test_erasure_the_map_in_the_spec_lists_every_kind():
    from pathlib import Path

    spec_path = Path("docs/HOUSEKEEPING-SPEC.md")
    if not spec_path.is_file():
        pytest.skip("Internal housekeeping spec is not part of the public Core export")
    spec = spec_path.read_text(encoding="utf-8")
    kinds = person_erasure.all_kinds()
    for kind in kinds:
        assert f"(`{kind.key}`)" in spec, kind.key
    assert len({k.key for k in kinds}) == len(kinds)


def test_erasure_every_column_that_names_a_person_is_in_the_map_or_excused():
    """A new column that holds an address or a name must be added to the map (or excused here, with the reason), so
    erasure cannot silently miss it. Columns are found by name."""
    from sqlalchemy import String, Text
    covered = set()
    for kind in person_erasure.all_kinds():
        covered.add(pseudonymise._table_name(kind.model))
    pattern = re.compile(r"(email|actor|_by$|recipient|sender|reporter|author|principal|smtp|requester|reviewer|contact_)")
    excused = {
        # configuration or system-written values, not records about a person
        ("integrations", "created_by"), ("collectors", "created_by"), ("job_runs", "message"),
        ("telemetry_events", "person"), ("assistant_clients", "name"),
        ("service_desk_addresses", "address"), ("email_log", "transport"), ("directory_apps", "owner_tenant_id"),
        ("collector_uploads", "run_key"), ("support_operators", "email"), ("support_operators", "display_name"),
        ("users", "email"), ("quick_answer_drafts", "requested_by"), ("alert_sends", "address"),
        ("asset_checkouts", "recipient_name"),
        ("problem_report_replies", "author_label"), ("assistant_clients", "redirect_uris"), ("asset_links", "made_by"),
    }
    missing = []
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, (String, Text)) and pattern.search(column.name):
                if table.name not in covered and (table.name, column.name) not in excused:
                    missing.append((table.name, column.name))
    assert missing == []


def test_erasure_a_namesake_is_never_changed(admin_client, db, erasure_world):
    _admin, subject, _b = erasure_world
    twin = User(email="tara.two@erase.test", display_name=SUBJECT[1], role="viewer")
    db.add(twin)
    db.flush()
    db.add(models.SoftwareRequest(application_name="Twin app", decision="approved", application_owner=SUBJECT[1],
                                  decided_by=SUBJECT[1], owner_id=twin.id))
    db.commit()
    _erase(admin_client, subject)
    db.expire_all()
    request = db.query(models.SoftwareRequest).filter_by(application_name="Twin app").one()
    assert (request.application_owner, request.decided_by) == (SUBJECT[1], SUBJECT[1])
    assert db.get(User, twin.id).display_name == SUBJECT[1]


def test_erasure_a_session_the_person_already_had_stops_working(app, db, erasure_world, admin_client):
    _admin, subject, _b = erasure_world
    theirs = _signed_in(app, subject)
    assert theirs.get("/people").status_code == 200
    _erase(admin_client, subject)
    assert theirs.get("/people").status_code != 200


def test_erasure_covers_the_person_who_asked_for_an_exchange_import(admin_client, db, erasure_world):
    """#856 Include Exchange job requesters in person erasure and export: the queued job and the worker's record."""
    _admin, subject, bystander = erasure_world
    for person in (subject, bystander):
        address = person.email.upper() if person is subject else person.email  # matched whatever the case
        db.add_all([models.Job(kind="exchange_import", actor=person.email),
                    models.ExchangeWorkerJob(tenant_id=TENANT, status="done", requested_by=address,
                                             message="Read 3 private mailboxes", counts={"read": 3},
                                             result_key_hash="a" * 64)])
    db.commit()
    before = {row.id: (row.status, row.message, row.counts, row.created_at, row.requested_by)
              for row in db.query(models.ExchangeWorkerJob)}
    kind = one([k for k in person_erasure.all_kinds() if k.key == "exchange_worker_jobs"], "kind")
    book = _workbook(admin_client.post(f"/people/{subject.id}/export",
                                     data={"csrf_token": admin_client.csrf_token}).content)
    sheet = one([rows for name, rows in book.items() if kind.title[:20] in name], "Exchange sheet")
    written = json.dumps(sheet, default=str)
    assert SUBJECT[0].upper() in written and BYSTANDER[0] not in written
    assert "private mailboxes" not in written and TENANT not in written and "a" * 64 not in written
    assert _erase(admin_client, subject).status_code == 303
    db.expire_all()
    token = db.get(User, subject.id).email
    after = {row.id: (row.status, row.message, row.counts, row.created_at, row.requested_by)
             for row in db.query(models.ExchangeWorkerJob)}
    assert {i: v[:4] for i, v in after.items()} == {i: v[:4] for i, v in before.items()}
    assert sorted(v[4] for v in after.values()) == sorted([token, BYSTANDER[0]])
    actors = [a for (a,) in db.query(models.Job.actor).filter_by(kind="exchange_import")]
    assert sorted(actors) == sorted([token, BYSTANDER[0]])


# ------------------------------------------------------------------ after a register goes back to Core (#1005, Task 2.6)
IDENTITY_KINDS = ("directory_accounts", "directory_links", "directory_roles", "directory_app_assignments", "mailboxes",
                  "directory_app_owners", "sharepoint_site_members", "sharepoint_site_owners", "exchange_worker_jobs")
AI_KINDS = ("assistant_previews", "assistant_calls", "assistant_codes", "assistant_grants", "quick_answer_drafts",
            "quick_answer_lookups")


@pytest.fixture()
def core_client(settings, db, erasure_world, tmp_path):
    """An Owner signed in to Core with no commercial package, on a database that Identity and Intelligence filled."""
    from dataclasses import replace

    from app.main import create_app
    from app.platform import extensions
    from tests.conftest import _test_router

    admin, subject, _b = erasure_world
    db.add(models.ExchangeWorkerJob(tenant_id=TENANT, status="done", requested_by=subject.email, message="",
                                    counts={}, result_key_hash="b" * 64))
    db.commit()
    extensions.reset_for_tests(allow_ee=False)
    try:
        application = create_app(replace(settings, licence_key="", data_dir=str(tmp_path)))
        application.include_router(_test_router)
        assert not application.state.extensions.extensions
        yield _signed_in(application, admin)
        application.state.engine.dispose()
    finally:
        extensions.reset_for_tests(allow_ee=True)


def _held(db, person) -> dict[str, int]:
    """How many rows each kind finds for the person: what the export would hold."""
    from app.register.services import person_export

    db.expire_all()
    return {section.key: len(section.rows) for section in person_export.sections_for(db, person)[1]}


def test_erasure_in_core_covers_every_identity_and_assistant_kind(core_client):
    keys = [k.key for k in person_erasure.all_kinds()]
    assert set(IDENTITY_KINDS) | set(AI_KINDS) <= set(keys) and len(set(keys)) == len(keys) and keys[-1] == "person"


def test_erasure_in_core_exports_then_leaves_nothing_behind(core_client, db, erasure_world):
    _admin, subject, bystander = erasure_world
    held, others = _held(db, subject), _held(db, bystander)
    assert all(held[key] for key in IDENTITY_KINDS), held
    book = _workbook(core_client.post(f"/people/{subject.id}/export", data={"csrf_token": core_client.csrf_token}).content)
    titles = " ".join(book)
    for kind in person_erasure.all_kinds():
        if kind.key in IDENTITY_KINDS:
            assert kind.title[:20] in titles, kind.key
    assert BYSTANDER[0] not in _text(book)
    assert _erase(core_client, subject).status_code == 303
    db.expire_all()
    assert _traces(db, [SUBJECT[0], f"adm-{SUBJECT[0]}", SUBJECT[2], SUBJECT[3]], LEFT_ALONE) == set()
    assert _traces(db, [SUBJECT[1]], LEFT_ALONE | NAME_MAY_STAY) == set()
    assert _held(db, bystander) == others  # and nobody else's rows went with them


def test_erasure_in_core_finds_accounts_nobody_linked_to_the_person(core_client, db, erasure_world):
    """The import that links an account to a person is Identity's, so after going back to Core a person can have accounts
    that only their address ties to them. Their roles, apps and sites are kept by object id."""
    _admin, _subject, bystander = erasure_world
    person = User(email="uma@erase.test", display_name="Uma Unlinked", role="viewer")
    db.add(person)
    db.flush()
    oid = "cccccccc-0000-0000-0000-000000000001"
    app_row, site = db.query(models.DirectoryApp).first(), db.query(models.SharePointSite).first()
    asset = models.Asset(asset_tag="MB-000001", name="Uma Unlinked", category="hardware")
    db.add(asset)
    db.flush()
    db.add_all([
        models.DirectoryAccount(tenant_id=TENANT, entra_object_id=oid, display_name="Uma Unlinked", email="Uma@Erase.test"),
        models.DirectoryRoleAssignment(tenant_id=TENANT, principal_object_id=oid, role_definition_id="r1", role_name="Reader"),
        models.DirectoryAppAssignment(directory_app_id=app_row.id, principal_object_id=oid),
        models.SharePointSiteMember(sharepoint_site_id=site.id, entra_object_id=oid),
        models.Mailbox(tenant_id=TENANT, object_id=oid, display_name="Uma Unlinked", kind="user", asset_id=asset.id,
                       user_principal_name="uma@erase.test", primary_smtp="u.unlinked@erase.test"),
        models.Mailbox(tenant_id=TENANT, object_id="shared-uma", display_name="Sales", kind="shared",
                       primary_smtp="sales@erase.test", full_access=["Uma Unlinked", "Someone Else"]),
    ])
    site.owner_object_ids = [oid]
    db.commit()
    others = _held(db, bystander)
    assert _erase(core_client, person).status_code == 303
    db.expire_all()
    assert _traces(db, [oid, "uma@erase.test", "u.unlinked@erase.test", "Uma Unlinked"]) == set()
    shared = db.query(models.Mailbox).filter_by(object_id="shared-uma").one()
    assert (shared.display_name, shared.primary_smtp) == ("Sales", "sales@erase.test")
    assert shared.full_access[1] == "Someone Else"
    assert _held(db, bystander) == others


def test_erasure_leaves_a_mailbox_that_is_linked_to_someone_else(db, erasure_world):
    """An address reused after someone left: the mailbox that is linked to another person stays theirs."""
    admin, subject, bystander = erasure_world
    box = db.query(models.Mailbox).filter_by(person_id=bystander.id).one()
    box.primary_smtp = SUBJECT[0]
    db.commit()
    person_erasure.erase(db, subject, admin)
    db.commit()
    db.refresh(box)
    assert (box.display_name, box.object_id, box.user_principal_name) == (BYSTANDER[1], BYSTANDER[2], BYSTANDER[0])
    assert box.primary_smtp == SUBJECT[0]


def test_erasure_leaves_accounts_and_licences_at_a_reused_address_that_are_linked_to_someone_else(db, erasure_world):
    from app.register.services import person_export

    admin, subject, bystander = erasure_world
    account = db.query(models.DirectoryAccount).filter_by(entra_object_id=BYSTANDER[2]).one()
    holder = db.query(models.LicenceHolder).filter_by(entra_object_id=BYSTANDER[2]).one()
    account.email = holder.email = SUBJECT[0]
    db.commit()
    kept = [(account.id, models.DirectoryAccount), (holder.id, models.LicenceHolder)]
    _ident, sections = person_export.sections_for(db, subject)
    by_key = {section.key: _text(section.rows) for section in sections}
    assert BYSTANDER[2].casefold() not in by_key["directory_accounts"] + by_key["licence_holders"]
    person_erasure.erase(db, subject, admin)
    db.commit()
    db.expire_all()
    for row_id, model in kept:
        row = db.get(model, row_id)
        assert (row.display_name, row.email, row.user_id) == (BYSTANDER[1], SUBJECT[0], bystander.id)


def _person(db, name, email):
    person = User(email=email, display_name=name, role="viewer")
    db.add(person)
    db.flush()
    return person


def _box(db, oid, name="Shared", kind="shared", **fields):
    box = models.Mailbox(tenant_id=TENANT, object_id=oid, display_name=name, kind=kind, **fields)
    db.add(box)
    db.commit()
    return box


def test_erasure_changes_only_their_own_entry_in_a_delegate_list(db, erasure_world):
    """Exchange gives names and addresses, and other people's contain this person's: "Ann" is not "Mary Ann Smith"."""
    ann = _person(db, "Ann", "ann@erase.test")
    others = ["Mary Ann Smith", "Ann-Marie", "ann.jones@erase.test", "joann@erase.test", "ann@erase.test.example"]
    box = _box(db, "list", full_access=["Ann", *others], send_as=[" ANN@erase.test "], send_on_behalf=others)
    untouched = _box(db, "none", full_access=others)
    done = person_erasure.erase(db, ann, erasure_world[0])
    db.commit()
    db.expire_all()
    assert box.full_access == [f"Erased person {done.ref}", *others]
    assert box.send_as == [f"erased-{done.ref}@erased.invalid"] and box.send_on_behalf == others and untouched.full_access == others


def test_erasure_never_changes_a_longer_address_that_contains_theirs(db, erasure_world):
    ann = _person(db, "Ann Short", "ann@erase.test")
    asset = models.Asset(asset_tag="HW-700001", name="Phone", category="hardware",
                         notes="Ask ann@erase.test. Not joann@erase.test, j.ann@erase.test or ann@erase.test.example")
    db.add(asset)
    db.commit()
    done = person_erasure.erase(db, ann, erasure_world[0])
    db.commit()
    db.refresh(asset)
    assert asset.notes == (f"Ask erased-{done.ref}@erased.invalid. Not joann@erase.test, j.ann@erase.test or ann@erase.test.example")


@pytest.mark.parametrize("account_left", [True, False])
def test_erasure_covers_a_leavers_mailbox_that_was_made_shared(db, erasure_world, account_left):
    """The import links user mailboxes only, so making one shared drops the link. The account may be gone by then too."""
    lee, oid = _person(db, "Lee Leaver", "lee@erase.test"), "dddddddd-0000-0000-0000-000000000001"
    asset = models.Asset(asset_tag="MB-700001", name="Lee Leaver", category="hardware")
    db.add(asset)
    if account_left:
        db.add(models.DirectoryAccount(tenant_id=TENANT, entra_object_id=oid, user_id=lee.id, display_name="Lee Leaver",
                                       email="lee@erase.test"))
    db.flush()
    _box(db, oid, "Lee Leaver", user_principal_name="lee@erase.test", primary_smtp="lee@erase.test", asset_id=asset.id)
    person_erasure.erase(db, lee, erasure_world[0])
    db.commit()
    db.expire_all()
    assert _traces(db, [oid, "lee@erase.test", "Lee Leaver"]) == set()


def test_erasure_leaves_a_shared_mailbox_that_only_had_their_address(db, erasure_world):
    sales = _box(db, "sales", "Sales", primary_smtp="kit@erase.test")
    done = person_erasure.erase(db, _person(db, "Kit Kerr", "kit@erase.test"), erasure_world[0])
    db.commit()
    db.refresh(sales)
    assert (sales.display_name, sales.object_id, sales.primary_smtp) == ("Sales", "sales", f"erased-{done.ref}@erased.invalid")


def test_erasure_leaves_a_delegate_name_that_an_unknown_account_shares(db, erasure_world):
    """Another Sam Okafor has an account but no person here, so the entry could be either of them."""
    sam = _person(db, "Sam Okafor", "sam.o@erase.test")
    db.add(models.DirectoryAccount(tenant_id=TENANT, entra_object_id="other-sam", display_name="Sam Okafor", email="s2@erase.test"))
    box = _box(db, "list", full_access=["Sam Okafor", "sam.o@erase.test"])
    done = person_erasure.erase(db, sam, erasure_world[0])
    db.commit()
    db.refresh(box)
    assert box.full_access == ["Sam Okafor", f"erased-{done.ref}@erased.invalid"]


def test_erasure_follows_a_mailbox_to_an_account_with_another_name_and_address(db, erasure_world):
    kim, oid = _person(db, "Kim Kay", "kim@erase.test"), "eeeeeeee-0000-0000-0000-000000000001"
    db.add(models.DirectoryAccount(tenant_id=TENANT, entra_object_id=oid, display_name="Kimberley Kay",
                                   email="kimberley.kay@erase.test"))
    _box(db, oid, "Kim Kay", "user", primary_smtp="kim@erase.test")
    _box(db, "list", full_access=["Kimberley Kay", "Someone Else"], send_as=["kimberley.kay@erase.test"])
    person_erasure.erase(db, kim, erasure_world[0])
    db.commit()
    assert _traces(db, [oid, "kim@erase.test", "Kim Kay", "kimberley.kay@erase.test", "Kimberley Kay"]) == set()


def test_erasure_exports_only_which_lists_they_are_in_on_someone_elses_mailbox(db, erasure_world):
    from app.register.services import person_export

    _admin, subject, bystander = erasure_world
    theirs = db.query(models.Mailbox).filter_by(person_id=bystander.id).one()
    theirs.full_access, theirs.send_as = [SUBJECT[0], "Third Party"], ["Third Party"]
    theirs.send_on_behalf = [SUBJECT[1]]
    db.commit()
    section = next(s for s in person_export.sections_for(db, subject)[1] if s.key == "mailboxes")
    rows = {row[0]: dict(zip(section.headers, row)) for row in section.rows}
    own = rows[str(db.query(models.Mailbox.id).filter_by(person_id=subject.id).scalar())]
    assert (own["display_name"], own["primary_smtp"], own["object_id"]) == (SUBJECT[1], SUBJECT[0], SUBJECT[2])
    assert {k: v for k, v in rows[str(theirs.id)].items() if v} == {
        "id": str(theirs.id), "their_access_full_access": "Full Access", "their_access_send_on_behalf": "Send on Behalf"}
    for secret in (*BYSTANDER[:3], "Third Party", "x@example.test"):
        assert secret.casefold() not in _text(section.rows)


def test_erasure_works_when_the_commercial_tables_are_not_there(core_client, db, erasure_world):
    """A register whose Identity and assistant tables were removed, or never made, still erases and exports a person."""
    from sqlalchemy import text as sql

    from app import migrate
    from app.m365 import models as m365_models

    _admin, subject, _b = erasure_world
    gone = {m.__tablename__ for m in vars(m365_models).values() if getattr(m, "__module__", "") == m365_models.__name__
            and hasattr(m, "__tablename__") and not m.__tablename__.startswith("licence_")}
    gone |= set(migrate.MOVED_TO_EXTENSIONS)
    assert {"mailboxes", "directory_accounts", "assistant_grants"} <= gone
    for table in sorted(gone):
        db.execute(sql(f'DROP TABLE IF EXISTS "{table}" CASCADE'))
    db.commit()
    held = _held(db, subject)
    assert not set(IDENTITY_KINDS) & set(held) and held["person"] == 1
    assert core_client.post(f"/people/{subject.id}/export", data={"csrf_token": core_client.csrf_token}).status_code == 200
    assert _erase(core_client, subject).status_code == 303
    db.expire_all()
    assert db.get(User, subject.id).email.endswith("@erased.invalid")


def test_erased_person_cannot_be_edited_and_hides_edit_button(admin_client, db, erasure_world):
    """#1064 / F093: GDPR-erased person records are locked against re-entering personal data."""
    _admin, subject, _b = erasure_world
    assert _erase(admin_client, subject).status_code == 303
    db.expire_all()
    erased = db.get(User, subject.id)
    original_name = erased.display_name
    detail = admin_client.get(f"/people/{subject.id}")
    assert detail.status_code == 200
    assert f"/people/{subject.id}/edit" not in detail.text
    assert admin_client.get(f"/people/{subject.id}/edit").status_code == 403
    post = admin_client.post(
        f"/people/{subject.id}/edit",
        data={"csrf_token": admin_client.csrf_token, "display_name": "Rewritten Name", "email": "new@example.test"},
    )
    assert post.status_code == 403
    db.expire_all()
    assert db.get(User, subject.id).display_name == original_name
    # /people list hides Edit link for erased person, and people_links.link refuses erased person
    listing = admin_client.get("/people").text
    assert f"/people/{subject.id}/edit" not in listing
    from app.register.services import people_links

    with pytest.raises(people_links.LinkError, match="erased"):
        people_links.link(db, erased, "11111111-2222-3333-4444-555555555555",
                          "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "admin@example.test")
