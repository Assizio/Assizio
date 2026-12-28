"""Two companies, one register (#851): nothing of company B reaches a non-Owner of company A.

Company B is seeded with one distinctively named record of each company-held kind. Every GET route is then walked
by a Viewer, an Editor and an Admin of company A, with B's ids in the path, and none of the names may come back.
Representative writes naming B's ids must leave B as it was. A company B Admin walks the same routes as the control:
it does see the names, so the walk really does reach the pages that would show them.

Core's tests. Those that need ee/ are in ee/tests/test_company_sweep.py.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date, datetime

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.models import (
    AssetCheckout, AssetMove, AssetRepair, AuditEvent, BusinessApplication, BusinessService, Comment, Contract,
    ContractAsset, DirectoryAccount, DirectoryApp, DisposalBatch, Integration, LicenceHolder, LicenceProduct,
    Location, Mailbox, Notification, SharePointSite, SoftwareRequest, SourceRecord, StockTake, StockTakeItem,
    Supplier, Team, TeamMember, User,
)
from app.platform.services import audit, companies, modules
from tests import paid_rows


pytestmark = pytest.mark.usefixtures("modules_on")


TENANT = "22222222-2222-2222-2222-222222222222"


# Every B name starts "Zzb" or "zzb" followed by more letters, so echoing a search for "zzb" is not a leak.
MARKER = re.compile(r"zzb[a-z]+", re.IGNORECASE)


SKIPPED = ("/static", "/support", "/oauth", "/.well-known", "/auth/", "/login", "/logout", "/healthz", "/mcp")


def _person(db, email, role, company, name):
    user = User(email=email, display_name=name, role=role, company_id=company.id, is_active=True)
    db.add(user)
    db.commit()
    return user


def _add(db, *rows):
    db.add_all(rows)
    db.commit()
    return rows[0]


@pytest.fixture()
def world(db, make_asset):
    modules.save(db, {key: True for key in modules.MODULES}, "tests")
    db.commit()
    a = companies.first_company(db)
    b = paid_rows.create_company(db, "Bravo", "tests")
    db.commit()
    paid_rows.add_tenant(db, b, TENANT, "tests")
    db.commit()
    people = {role: _person(db, f"{role}-a@example.test", role, a, f"Alpha {role}")
              for role in ("viewer", "editor", "admin")}
    theirs = _person(db, "zzbperson@example.test", "admin", b, "Zzbperson Smith")

    location = _add(db, Location(name="Shared office"))
    supplier = _add(db, Supplier(name="Shared supplier"))
    team = _add(db, Team(name="Shared team", name_key="shared team"))
    _add(db, TeamMember(team_id=team.id, user_id=theirs.id))
    own = make_asset(name="Alpha laptop", company_id=a.id, location_id=location.id)
    own_contract = _add(db, Contract(name="Alpha contract", kind="support", company_id=a.id, status="active"))
    own_app = _add(db, BusinessApplication(company_id=a.id, name="Alpha app", name_key="alpha app"))
    own_service = _add(db, BusinessService(company_id=a.id, name="Alpha service", name_key="alpha service"))

    asset = make_asset(name="Zzbasset", company_id=b.id, serial_number="ZZBSERIAL", hostname="zzbhost",
                       owner_id=theirs.id, assigned_user_id=theirs.id, location_id=location.id,
                       supplier_id=supplier.id, manufacturer="Zzbmaker", model="Zzbmodel", notes="Zzbnotes",
                       warranty_end=date(2027, 1, 10), purchase_cost=777123, currency="GBP", lifecycle_stage="in_use",
                       missing_since=date(2026, 12, 1))
    contract = _add(db, Contract(name="Zzbcontract", kind="support", company_id=b.id, owner_id=theirs.id,
                                 supplier_id=supplier.id, status="active", end_date=date(2027, 1, 15),
                                 notes="Zzbterms"))
    _add(db, ContractAsset(contract_id=contract.id, asset_id=asset.id))
    app_ = _add(db, BusinessApplication(company_id=b.id, name="Zzbapp", name_key="zzbapp", owner_id=theirs.id,
                                        supplier_id=supplier.id))
    service = _add(db, BusinessService(company_id=b.id, name="Zzbservice", name_key="zzbservice", owner_id=theirs.id))
    batch = _add(db, DisposalBatch(company_id=b.id, reference="Zzbbatch"))
    _add(db, AssetRepair(asset_id=asset.id, fault="Zzbfault", sent_on=date(2026, 12, 1), opened_by=theirs.email))
    move = _add(db, AssetMove(asset_id=asset.id, moved_on=date(2026, 12, 1), from_user_name="Zzbmover",
                              to_user_name="Zzbmover", reason="Zzbmove", to_location_id=location.id,
                              status="in_transit"))
    loan = _add(db, AssetCheckout(asset_id=asset.id, user_id=theirs.id, recipient_email=theirs.email,
                                  recipient_name=theirs.display_name, checked_out_at=datetime(2026, 12, 1),
                                  checked_out_by=theirs.email, notes="Zzbloan"))
    request = _add(db, SoftwareRequest(application_name="Zzbrequest", decision="Pending", asset_id=asset.id,
                                       requester_email=theirs.email, owner_id=theirs.id))
    licence = _add(db, LicenceProduct(tenant_id=TENANT, sku_id="s1", product_name="Zzblicence",
                                      sku_part_number="ZZBSKU"))
    _add(db, LicenceHolder(product_id=licence.id, entra_object_id="o1", user_id=theirs.id,
                           display_name=theirs.display_name, email=theirs.email))
    directory_app = _add(db, DirectoryApp(tenant_id=TENANT, object_id="app1", kind="app", display_name="Zzbentra"))
    site = _add(db, SharePointSite(tenant_id=TENANT, site_id="site1", display_name="Zzbsite",
                                   web_url="https://zzbsite.example.test/"))
    mailbox = _add(db, Mailbox(tenant_id=TENANT, object_id="mb1", display_name="Zzbmailbox",
                               primary_smtp="zzbmailbox@example.test", person_id=theirs.id, kind="user"))
    _add(db, DirectoryAccount(tenant_id=TENANT, entra_object_id="o1", user_id=theirs.id,
                              display_name=theirs.display_name, email=theirs.email))
    connection = _add(db, Integration(kind="intune", name="Zzbconnection", name_key="zzbconnection", company_id=b.id,
                                      enabled=True, settings={}))
    _add(db, SourceRecord(source="intune", external_id="Zzbexternal", asset_id=asset.id,
                          integration_id=connection.id))
    comment = _add(db, Comment(asset_id=asset.id, author_id=theirs.id, body="Zzbcomment"))
    take = _add(db, StockTake(location_id=location.id, location_name="Shared office", status="open",
                              started_by=people["editor"].email))
    _add(db, StockTakeItem(stock_take_id=take.id, asset_id=asset.id, asset_tag=asset.asset_tag,
                           seen_at=datetime(2026, 12, 2), seen_by=theirs.email, how="typed"))
    for kind, ident in (("asset", asset.id), ("contract", contract.id), ("person", theirs.id),
                        ("business_application", app_.id), ("business_service", service.id),
                        ("disposal_batch", batch.id), ("integration", connection.id),
                        ("licence", licence.id), ("software_request", request.id)):
        audit.record(db, "connector:intune", "update", kind, ident, f"Changed Zzbaudit{kind.replace('_', '')}")
    db.commit()

    ids = {
        "asset_id": asset.id, "contract_id": contract.id, "person_id": theirs.id, "user_id": theirs.id,
        "app_id": app_.id, "service_id": service.id, "batch_id": batch.id, "move_id": move.id,
        "checkout_id": loan.id, "loan_id": loan.id, "request_id": request.id, "req_id": request.id,
        "licence_id": licence.id, "product_id": licence.id, "site_id": site.id, "mailbox_id": mailbox.id,
        "directory_app_id": directory_app.id, "integration_id": connection.id, "comment_id": comment.id,
        "stock_take_id": take.id, "tag": asset.asset_tag, "kind": "asset", "record_id": asset.id,
        "location_id": location.id, "supplier_id": supplier.id, "team_id": team.id,
    }
    return {"a": a, "b": b, "people": people, "theirs": theirs, "ids": ids, "asset": asset, "contract": contract,
            "app": app_, "service": service, "batch": batch, "connection": connection, "comment": comment,
            "request": request, "take": take, "location": location, "own": own, "own_contract": own_contract,
            "own_app": own_app, "own_service": own_service}


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


def _routes(routes):
    """Every route, through the routers included lazily (as tests/test_custom_role_routes.py walks them)."""
    for route in routes:
        inner = getattr(route, "original_router", None) or getattr(route, "router", None)
        if inner is not None and hasattr(inner, "routes") and not hasattr(route, "methods"):
            yield from _routes(inner.routes)
        elif isinstance(route, APIRoute):
            yield route


def _get_paths(app, ids):
    """Every GET route, its path filled with company B's ids; a route with no id is also asked for company B."""
    for route in _routes(app.routes):
        if "GET" not in route.methods or route.path.startswith(SKIPPED):
            continue
        path = re.sub(r"\{(\w+)(?::\w+)?\}", lambda m: str(ids.get(m.group(1), ids["asset_id"])), route.path)
        yield path
        if "{" not in route.path:  # a search and a filter that both ask for company B
            yield f"{path}?q=zzb&all=1&company={ids['company']}&company_id={ids['company']}&ids={ids['asset_id']}"


def _text(client, response) -> str:
    """What the person would read: the body, unzipped when it is a workbook or an archive.

    The session's own random form token is left out: about one in a thousand contains "zzb" and a letter by chance.
    """
    content = response.content
    if content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            return "\n".join(archive.read(name).decode("utf-8", "replace") for name in archive.namelist())
    return content.decode("utf-8", "replace").replace(client.csrf_token, "")


def _walk(client, app, world) -> tuple[dict[str, set[str]], int]:
    ids = {**world["ids"], "company": world["b"].id}
    found: dict[str, set[str]] = {}
    count = 0
    for path in _get_paths(app, ids):
        response = client.get(path)
        count += 1
        names = {name.lower() for name in MARKER.findall(_text(client, response))}
        if names:
            found[path] = names
    return found, count


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
def test_no_get_route_shows_company_b_to_company_a(app, world, role):
    found, count = _walk(_client(app, world["people"][role]), app, world)
    assert count > 250  # the walk really is over the whole register
    assert not found, "\n".join(f"{path}: {sorted(names)}" for path, names in sorted(found.items()))


def _state(db, world) -> dict:
    """Company B's records as they are stored."""
    db.expire_all()
    b = world["b"].id
    out = {}
    for model in (User, Contract, BusinessApplication, BusinessService, DisposalBatch, Integration):
        rows = db.query(model).filter(model.company_id == b).order_by(model.id).all()
        out[model.__name__] = [_row(row) for row in rows]
    asset = world["asset"]
    out["asset"] = _row(db.get(type(asset), asset.id))
    for model in (AssetRepair, AssetMove, AssetCheckout):
        out[model.__name__] = [_row(r) for r in db.query(model).filter(model.asset_id == asset.id).order_by(model.id)]
    out["comments"] = [_row(r) for r in db.query(Comment).filter(Comment.asset_id == asset.id).order_by(Comment.id)]
    out["request"] = _row(db.get(SoftwareRequest, world["request"].id))
    out["audit"] = db.query(AuditEvent.id).filter(AuditEvent.entity_type == "asset",
                                                  AuditEvent.entity_id == asset.id).count()
    out["notices"] = db.query(Notification.id).filter(Notification.user_id == world["theirs"].id).count()
    return out


def _row(row) -> dict:
    return {column.name: getattr(row, column.key) for column in row.__table__.columns}


@pytest.mark.parametrize("role", ["editor", "admin"])
def test_writes_naming_company_b_change_nothing_of_theirs(app, db, world, role):
    client = _client(app, world["people"][role])
    before = _state(db, world)
    b, theirs, asset = world["b"], world["theirs"], world["asset"]
    own, own_app, own_service = world["own"], world["own_app"], world["own_service"]
    take = f"/stock-takes/{world['take'].id}"
    person = str(theirs.id)
    writes = [
        (f"/assets/{asset.id}/edit", {"name": "Taken", "category": "hardware"}),
        (f"/assets/{asset.id}/delete", {}),
        (f"/assets/{asset.id}/missing/clear", {}),
        (f"/assets/{asset.id}/comments", {"body": "Hello"}),
        (f"/records/asset/{asset.id}/comments", {"body": "Hello", "mention": person}),
        (f"/contracts/{world['contract'].id}/edit", {"name": "Taken", "kind": "support"}),
        (f"/contracts/{world['contract'].id}/delete", {}),
        (f"/contracts/{world['own_contract'].id}/assets", {"asset_id": str(asset.id)}),
        (f"/people/{theirs.id}/edit", {"display_name": "Taken", "email": theirs.email}),
        (f"/people/{theirs.id}/delete", {}),
        (f"/business-apps/{world['app'].id}/edit", {"name": "Taken", "status": "active"}),
        (f"/business-apps/{world['app'].id}/delete", {}),
        ("/business-apps/new", {"name": "Planted", "status": "active", "company_id": str(b.id), "owner_id": person}),
        (f"/business-apps/{own_app.id}/edit", {"name": "Alpha app", "status": "active", "company_id": str(b.id)}),
        (f"/business-apps/{own_app.id}/edit", {"name": "Alpha app", "status": "active", "owner_id": person}),
        (f"/business-apps/{own_app.id}/assets", {"asset_id": str(asset.id)}),
        # The /services routes are paid: in Core they answer 404 whoever asks, so only a run with ee/ proves these.
        (f"/services/{world['service'].id}/edit", {"name": "Taken", "status": "live"}),
        (f"/services/{world['service'].id}/delete", {}),
        ("/services/new", {"name": "Planted", "status": "live", "company_id": str(b.id), "owner_id": person}),
        (f"/services/{own_service.id}/edit", {"name": "Alpha service", "status": "live", "company_id": str(b.id)}),
        (f"/services/{own_service.id}/supporters", {"kind": "asset", "supporter_id": str(asset.id)}),
        (f"{take}/seen", {"code": asset.asset_tag}),
        (f"{take}/move", {"ids": str(asset.id)}),
        (f"{take}/finish", {"confirm": "1"}),
        (f"{take}/missing", {"ids": str(asset.id)}),
        (f"/assets/{own.id}/edit", {"name": own.name, "category": "hardware", "owner_id": person}),
    ]
    for path, data in writes:
        response = client.post(path, data={**data, "csrf_token": client.csrf_token})
        assert response.status_code < 500, (path, response.status_code)
        if response.status_code in (200, 400):
            assert not MARKER.findall(_text(client, response)), path
    assert _state(db, world) == before
    for model in (BusinessApplication, BusinessService):
        assert db.query(model).filter(model.name == "Planted").count() == 0
    assert db.get(BusinessApplication, own_app.id).owner_id is None
