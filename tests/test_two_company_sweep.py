"""End-to-end company boundaries on the public register (#700).

Use the same two estates as the direct-ID route walk. Include authorised IDs and
mixed selections so an empty list, broken form or blanket refusal cannot pass.
"""

from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from lxml.html import document_fromstring

from app.collaboration.services import confirmations, notification_mail, service_desk
from app.models import (
    Asset, AssetCheckout, AssetConfirmation, AssetTag, ContractAsset, DisposalBatch, Job, Notification, NotificationPreference,
    SoftwareRequest, SourceRecord, Tag, issue_token, utcnow,
)
from app.platform.services import backups, job_handlers, job_runs, mail
from app.register.services import software_query, stocktake
from tests.helpers_collector_foundation import _connection
from tests.test_company_sweep import MARKER, _client, _get_paths, _routes, _state, _text, world  # noqa: F401
from tests.test_software_inventory import feed, grant
from tests.test_supplier_policy import titles

pytestmark = pytest.mark.usefixtures("modules_on")


@pytest.fixture
def reader(app, world):
    return _client(app, world["people"]["admin"])


def _clean(reader, response):
    body = _text(reader, response)
    assert response.status_code < 500, response.url
    assert not MARKER.search(body), response.url
    assert not MARKER.search(response.headers.get("location", "")), response.url
    return body


def _shows(reader, path, expected, **kwargs):
    response = reader.get(path, **kwargs)
    assert response.status_code == 200, (path, response.status_code)
    assert expected in _clean(reader, response), path
    return response


def test_pages_and_exports_with_authorised_ids(app, db, world, reader):
    own, person = world["own"], world["people"]["editor"]
    request = SoftwareRequest(application_name="Alpha request", decision="Pending", asset_id=own.id,
                              requester_email=person.email, owner_id=person.id)
    db.add(request)
    for contract in (world["own_contract"], world["contract"]):
        db.add(ContractAsset(asset_id=own.id, contract_id=contract.id))
    db.commit()
    ids = dict(world["ids"], company=world["b"].id, asset_id=own.id, tag=own.asset_tag,
               record_id=own.id, person_id=person.id, user_id=person.id,
               request_id=request.id, req_id=request.id,
               contract_id=world["own_contract"].id, app_id=world["own_app"].id)
    expected = {
        "/assets": own.name, f"/assets/{own.id}": own.name, "/export/assets.csv": own.name,
        "/api/v1/assets": own.name, "/contracts": world["own_contract"].name,
        f"/contracts/{ids['contract_id']}": world["own_contract"].name,
        "/export/contracts.csv": world["own_contract"].name, "/people": person.email,
        f"/people/{person.id}": person.email, "/business-apps": world["own_app"].name,
        f"/business-apps/{ids['app_id']}": world["own_app"].name,
        "/requests": request.application_name, f"/requests/{request.id}": request.application_name,
    }
    for path in dict.fromkeys(_get_paths(app, ids)):
        response = reader.get(path)
        body = _clean(reader, response)
        if path in expected:
            assert response.status_code == 200 and expected.pop(path) in body, path
    assert not expected
    _shows(reader, f"/assets/{own.id}?tab=contracts", world["own_contract"].name)
    for tab in ("relationships", "history", "discovery", "checkout"):
        _shows(reader, f"/assets/{own.id}?tab={tab}", own.name)
    _shows(reader, f"/records/asset/{own.id}/mentions?q=editor", person.email)
    assert reader.get(f"/records/asset/{world['asset'].id}/mentions?q=editor").status_code == 404


@pytest.mark.parametrize("path", ["/search", "/search/all", "/search/assets"])
def test_search(reader, world, path):
    _shows(reader, path, world["own"].name, params={"q": "Alpha"})
    result = reader.get(path, params={"q": "zzb"})
    assert result.status_code == 200
    _clean(reader, result)


@pytest.mark.parametrize("all_matching", [False, True])
def test_bulk_actions(reader, world, db, all_matching):
    own, hidden = world["own"], world["asset"]
    own.lifecycle_stage = "in_use"
    tag = Tag(name="Scope", name_key="scope")
    batch = DisposalBatch(company_id=world["a"].id, reference="Scope")
    db.add_all([tag, batch])
    db.commit()
    before = _state(db, world)
    data = {"csrf_token": reader.csrf_token, "kind": "asset", "ids": [str(own.id), str(hidden.id)]}
    if all_matching:
        data["all_matching"] = "1"
    for kind, first, second, label in (
        ("asset", own, hidden, own.name),
        ("contract", world["own_contract"], world["contract"], world["own_contract"].name),
        ("person", world["people"]["editor"], world["theirs"], world["people"]["editor"].email),
    ):
        response = reader.post("/bulk/export", data={**data, "kind": kind, "ids": [str(first.id), str(second.id)]})
        assert "text/csv" in response.headers["content-type"]
        assert label in _clean(reader, response)
    for op in ("add", "remove"):
        path = f"/bulk/tags?op={op}"
        response = reader.post(path, data={**data, "tag": tag.id})
        _clean(reader, response)
        preview = response.text
        form, = [f for f in document_fromstring(preview).forms if "/bulk/tags" in f.action]
        fields = {}
        for key, value in form.form_values():
            fields.setdefault(key, []).append(value)
        assert reader.post(form.action, data=fields).status_code == 303
        assert {r.asset_id for r in db.query(AssetTag).filter_by(tag_id=tag.id)} == ({own.id} if op == "add" else set())
    assert reader.post("/bulk/stage", data={**data, "bulk_stage": "in_stock"}).status_code == 303
    db.expire_all()
    assert own.lifecycle_stage == "in_stock"
    for target in (world["batch"], batch):
        assert reader.post("/bulk/disposal-batch", data={**data, "batch_id": target.id}).status_code == 303
        db.expire_all()
        assert own.disposal_batch_id == (batch.id if target == batch else None)
    assert _state(db, world) == before


@pytest.mark.parametrize("op", ["accept", "retire"])
def test_triage(reader, world, db, make_asset, op):
    own, hidden = [make_asset(company_id=world[key].id, discovered=True) for key in ("a", "b")]
    response = reader.post("/discovered/bulk", data={"csrf_token": reader.csrf_token, "op": op,
                                                     "ids": [str(own.id), str(hidden.id)]})
    assert response.status_code == 303
    db.expire_all()
    assert hidden.discovered and hidden.lifecycle_stage != "retired"
    assert own.lifecycle_stage == "retired" if op == "retire" else not own.discovered


def test_token_api(client, db, world):
    own, hidden = world["own"], world["asset"]
    scopes = ("read", "assets:create", "assets:update", "assets:retire", "requests:create")
    _, raw = issue_token(db, "Scoped", world["people"]["editor"], scopes)
    db.commit()
    headers = {"Authorization": f"Bearer {raw}"}
    before = _state(db, world)
    for path, record in (("assets", own), ("contracts", world["own_contract"])):
        result = client.get("/api/v1/" + path, headers=headers)
        assert [r["id"] for r in result.json()["items"]] == [record.id]
        assert not MARKER.search(result.text)
    summary = client.get("/api/v1/summary", headers=headers).json()
    assert sum(row[-1] for row in summary["by_category"]) == 1
    for record, status in ((hidden, 404), (own, 200)):
        path = f"/api/v1/assets/{record.id}"
        detail = client.get(path, headers=headers)
        assert detail.status_code == status
        assert not MARKER.search(detail.text)
        update = client.patch(path, headers={**headers, "If-Match": detail.headers.get("etag", "*")},
                              json={"name": "Updated"})
        assert update.status_code == status
        assert client.post(path + "/retire", headers=headers).status_code == status
    made = client.post("/api/v1/assets", headers=headers, json={"name": "New", "category": "hardware"})
    assert made.status_code == 201 and db.get(Asset, made.json()["id"]).company_id == world["a"].id
    body = {"application_name": "New", "decision": "denied", "decision_date": "2026-12-01"}
    for person, status in ((world["theirs"], 400), (world["people"]["editor"], 201)):
        response = client.post("/api/v1/requests", headers=headers, json={**body, "owner_id": person.id})
        assert response.status_code == status and not MARKER.search(response.text)
    assert _state(db, world) == before


def test_software(reader, db, world):
    keys = []
    for side, title in (("a", "AlphaSuite"), ("b", "Zzbsuite")):
        connection = _connection(db, "defender", company=world[side])
        feed(db, connection, titles(title))
        db.commit()
        item, = software_query.products(db, grant(connection))
        keys.append(item.key)
    for path in ("/software", "/software.csv", "/software/reports/usage.csv", "/api/v1/software"):
        _shows(reader, path, "AlphaSuite")
    _shows(reader, f"/software/{keys[0]}", "AlphaSuite")
    response = _shows(reader, f"/api/v1/software/{keys[0]}/devices", "asset_id")
    rows = response.json()["items"]
    assert rows and all(db.get(Asset, r["asset_id"]).company_id == world["a"].id for r in rows)
    assert reader.get(f"/api/v1/software/{keys[1]}/devices").status_code == 404


def _queue(db, run_jobs, kind, **payload):
    job = Job(kind=kind, payload=payload)
    db.add(job)
    db.commit()
    assert run_jobs() >= 1
    db.expire_all()
    assert job.state == "succeeded", job.message
    return job


@pytest.mark.parametrize("kind", ["notifications.emails", "whats_new.emails"])
def test_deferred_mail_rechecks_access(app, db, world, reader, run_jobs, monkeypatch, kind):
    person = world["people"]["admin"]
    db.add(NotificationPreference(user_id=person.id, kind="mention", channel="both"))
    notices = [Notification(user_id=person.id, kind="mention", event="mentioned", asset_id=world[key].id)
               for key in ("own", "asset")]
    db.add_all(notices)
    db.commit()
    _shows(reader, "/notifications", world["own"].name)
    assert reader.get("/notifications/count").json() == {"unread": 1}
    sent = []
    monkeypatch.setattr(notification_mail, "mailer", lambda *args: lambda user, row: sent.append(row.asset_id))
    _queue(db, run_jobs, kind, ids=[row.id for row in notices])
    assert sent == [world["own"].id]


@pytest.fixture
def messages(monkeypatch):
    sent = []

    def capture(db, encryption_key, key, message, actor, config=None):
        sent.append(message)
        return mail.SendResult(True, None, None)

    monkeypatch.setattr(mail, "send_message", capture)
    return sent


def test_queued_desk_mail(db, world, run_jobs, messages):
    sender = world["people"]["editor"]
    desk = service_desk.add_address(db, "desk@example.test", "Desk", sender.email)
    selection = service_desk.reload(db, sender, "asset", [world["own"].id, world["asset"].id])
    service_desk.send(db, sender, selection, [desk.id], "Review", "Check", "", False, nonce=uuid4().hex)
    db.commit()
    assert run_jobs() >= 1
    message, = messages
    for body in (message.text, message.html):
        assert world["own"].name in body and not MARKER.search(body)


@pytest.mark.parametrize("kind", ["import.entra", "import.licences", "people-import", "licence-import"])
def test_import_only_matches_people_in_the_directory_company(app, db, settings, run_jobs, kind):
    from app.models import LicenceHolder, PersonDirectoryLink, TeamMember
    from app.platform.services import companies
    from tests import paid_rows
    from tests.test_company_sweep import _person
    from tests.test_confirmation_foundation import Graph, OID, TENANT, _configure, _person as account
    from tests.test_licences_import import standard_graph

    _configure(db, settings)
    a = companies.first_company(db)
    b = paid_rows.create_company(db, "Second", "tests")
    own = _person(db, "linked@example.test", "viewer", a, "Account A")
    own.entra_tenant_id, own.entra_object_id = TENANT, OID[0]
    hidden = _person(db, "byemail@example.test", "viewer", b, "Account B")
    # A reassigned tenant may still have sign-in and manual links to the old company.
    moved = _person(db, "moved@example.test", "viewer", b, "Moved")
    moved.entra_tenant_id, moved.entra_object_id = TENANT, OID[2]
    missing = _person(db, "missing@example.test", "viewer", b, "Missing")
    for oid in (OID[3], OID[9]):
        db.add(PersonDirectoryLink(person_id=missing.id, tenant_id=TENANT, entra_object_id=oid))
    graph = Graph([[account(OID[0], own.email), account(OID[1], hidden.email), account(OID[2], moved.email)]])
    people = kind in {"import.entra", "people-import"}
    app.state.entra_client_factory = (graph if people else standard_graph()).client
    if kind.startswith("import."):
        _queue(db, run_jobs, kind)
    else:
        _queue(db, run_jobs, "cli", argv=[kind])
    if people:
        assert own.department and own.entra_account_state
        for person in (hidden, moved, missing):
            assert not person.department and not person.entra_account_state
            assert not db.query(TeamMember).filter_by(user_id=person.id).count()
        assert moved.display_name == "Moved"
    else:
        assert db.query(LicenceHolder).filter_by(user_id=own.id).count()
        assert not db.query(LicenceHolder).filter(LicenceHolder.user_id.in_([hidden.id, moved.id, missing.id])).count()


@pytest.mark.parametrize("scheduled", [False, True])
def test_warranty_job(app, db, world, run_jobs, reader, settings, scheduled):
    from app.register.services import warranty
    from tests.test_warranty_foundation import KEY, Lenovo, _found

    assert not warranty.save_settings(db, settings.encryption_key, {"lenovo_enabled": "1", "lenovo_key": KEY}, "test")
    own = world["own"]
    own.manufacturer, own.serial_number = "LENOVO", "PF0AAAA1"
    fake = Lenovo(known={own.serial_number: _found()})
    app.state.warranty_client_factory = fake.client
    if scheduled:
        _queue(db, run_jobs, "cli", argv=["warranty-lookup"])
    else:
        _queue(db, run_jobs, "lookup.warranty")
    assert fake.sent() == [[own.serial_number]]
    assert own.warranty_end.isoformat() == "2027-02-28"
    _shows(reader, f"/assets/{own.id}", own.serial_number)


@pytest.mark.parametrize("scheduled", [False, True])
def test_sync_job(db, world, run_jobs, monkeypatch, scheduled):
    from app.connectors import registry
    from tests.helpers_collector_foundation import _device
    from tests.replay import PushConnector

    # The scheduled job runs every enabled connection of this kind.
    world["connection"].enabled = False
    connection = _connection(db, "intune", company=world["a"])
    hidden = world["asset"]
    device = _device(1, source=connection.kind, serial_number=hidden.serial_number, hostname="own-device")
    monkeypatch.setattr(registry, "build_connector", lambda *args, **kwargs: PushConnector("intune", [device], [], False))
    if scheduled:
        _queue(db, run_jobs, "cli", argv=["sync", "all"])
    else:
        _queue(db, run_jobs, "sync.connection", integration_id=connection.id)
    own = db.query(Asset).filter_by(company_id=world["a"].id, serial_number=hidden.serial_number).one()
    assert own.id != hidden.id and hidden.hostname == "zzbhost"


def test_scheduled_cleanup(db, world, run_jobs):
    own = Notification(user_id=world["people"]["viewer"].id, kind="mention", event="mentioned",
                       asset_id=world["own"].id, created_at=utcnow() - timedelta(days=500))
    hidden = Notification(user_id=world["theirs"].id, kind="mention", event="mentioned", asset_id=world["asset"].id)
    db.add_all([own, hidden])
    db.flush()
    expired_id = own.id
    _queue(db, run_jobs, "cli", argv=["notifications-housekeeping"])
    assert db.get(Notification, expired_id) is None
    assert db.get(Notification, hidden.id).asset_id == world["asset"].id


def test_every_core_job_has_a_scenario():
    assert job_runs.JOBS == {
        "sync", "owner-confirmations", "people-import", "licence-import", "warranty-lookup", "problem-reports-send",
        "backup-check", "telemetry-housekeeping", "telemetry-warnings", "notifications-housekeeping",
        "notifications-digest", "suggestions-weekly", "audit-seal", "loan-reminders",
    }
    assert set(job_handlers.HANDLERS) == {
        "cli", "import.entra", "import.licences", "lookup.warranty", "sync.connection",
        "whats_new.emails", "notifications.emails", "service_desk.send",
    }


def test_report_exports(reader, db, world):
    own = world["own"]
    editor = world["people"]["editor"]
    own.owner_id = editor.id
    db.add(AssetCheckout(asset_id=own.id, user_id=editor.id, recipient_email=editor.email,
                         recipient_name=editor.display_name, checked_out_at=datetime(2026, 12, 1),
                         checked_out_by=editor.email))
    db.commit()
    for path in ("/reports/checkouts.csv", "/reports/confirmations.csv"):
        _shows(reader, path, own.asset_tag)
    _shows(reader, "/suppliers.csv", "Shared supplier")
    take = stocktake.start(db, editor, world["location"].id)
    db.commit()
    path = f"/stock-takes/{take.id}"
    for action, data in (("seen", {"code": own.asset_tag}), ("finish", {"confirm": "1"})):
        response = reader.post(f"{path}/{action}", data={**data, "csrf_token": reader.csrf_token})
        assert response.status_code == 303
    csv = _shows(reader, path + "/results.csv", own.asset_tag)
    assert world["asset"].asset_tag not in csv.text


def test_core_api_and_bulk_inventory(app):
    routes = {(method, route.path) for route in _routes(app.routes)
              if route.endpoint.__module__.startswith("app.") and
              (route.path.startswith(("/api/", "/bulk/")) or route.path.endswith("/bulk"))
              for method in route.methods}
    assert routes == {
        ("GET", "/api/v1/assets"), ("GET", "/api/v1/assets/{asset_id}"), ("GET", "/api/v1/contracts"),
        ("GET", "/api/v1/summary"), ("GET", "/api/v1/software"), ("GET", "/api/v1/software/{product}/devices"),
        ("POST", "/api/v1/assets"), ("PATCH", "/api/v1/assets/{asset_id}"),
        ("POST", "/api/v1/assets/{asset_id}/retire"), ("POST", "/api/v1/requests"),
        ("POST", "/bulk/tags"), ("POST", "/bulk/stage"), ("POST", "/bulk/export"),
        ("POST", "/bulk/disposal-batch"), ("POST", "/discovered/bulk"),
    }


def test_daily_digest(db, world, run_jobs, messages):
    for key in ("own", "asset"):
        db.add(Notification(user_id=world["people"]["admin"].id, kind="mention", event="mentioned",
                            asset_id=world[key].id, digest=True))
    _queue(db, run_jobs, "cli", argv=["notifications-digest"])
    message, = messages
    assert message.to == world["people"]["admin"].email
    assert world["own"].name in message.text and not MARKER.search(message.text + message.html)


def test_loan_reminders(db, world, run_jobs):
    editor = world["people"]["editor"]
    today = utcnow().date()
    db.add(AssetCheckout(asset_id=world["own"].id, user_id=editor.id, recipient_email=editor.email,
                         recipient_name=editor.display_name, checked_out_at=utcnow(),
                         checked_out_by=editor.email, expected_return_date=today))
    # A stale sender on the other company's checkout must not get its reminder.
    other = db.query(AssetCheckout).filter_by(asset_id=world["asset"].id).one()
    other.checked_out_by, other.expected_return_date = editor.email, today
    _queue(db, run_jobs, "cli", argv=["loan-reminders"])
    rows = db.query(Notification).filter_by(kind="checkout").all()
    assert {(r.user_id, r.asset_id) for r in rows} == {
        (editor.id, world["own"].id), (world["theirs"].id, world["asset"].id),
    }


def test_owner_confirmations(db, world, run_jobs, make_asset):
    own = world["own"]
    own.owner_id = world["people"]["editor"].id
    misplaced = make_asset(company_id=own.company_id, owner_id=own.owner_id)
    local = _connection(db, "intune", company=world["a"])
    for asset, source in ((own, local), (misplaced, world["connection"])):
        db.add(SourceRecord(asset_id=asset.id, source="intune", integration_id=source.id,
                            external_id=str(asset.id), synced_at=utcnow(), last_seen=utcnow()))
    assert not confirmations.save(db, {"default_months": "12", "sightings_count": "on"}, "test")
    _queue(db, run_jobs, "cli", argv=["owner-confirmations"])
    confirmed = {r.asset_id for r in db.query(AssetConfirmation)}
    assert own.id in confirmed and misplaced.id not in confirmed


def test_weekly_suggestions(db, world, run_jobs, reader):
    for key in ("own", "asset"):
        world[key].warranty_end = utcnow().date() + timedelta(days=5)
    _queue(db, run_jobs, "cli", argv=["suggestions-weekly"])
    assert db.query(Notification).filter_by(kind="suggestions", user_id=world["people"]["admin"].id).count()
    _shows(reader, "/suggestions", world["own"].name)


@pytest.mark.parametrize("command", ["backup-check", "telemetry-housekeeping", "telemetry-warnings",
                                     "problem-reports-send", "audit-seal"])
def test_register_maintenance(db, world, run_jobs, messages, command):
    # Register-wide maintenance has no reader. It must not alter company records or publish their contents.
    for kind in backups.CHECKED:
        backups.record(db, kind, True)
    db.commit()
    before = _state(db, world)
    job = _queue(db, run_jobs, "cli", argv=[command])
    assert not MARKER.search(job.message)
    assert not messages
    assert _state(db, world) == before
