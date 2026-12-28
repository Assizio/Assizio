"""Company scope on direct record actions (3.19.1, #851; docs/TENANTS-ROLES-SPEC.md call 6).

Two synthetic companies. People of the first try each route that names one record by its id on a record of the second:
the answer is the 404 of a record that does not exist, and nothing stored changes. The same request on their own
company's record is allowed, so a route that refused everyone would fail too.

Core's tests. Those that need ee/ are in ee/tests/test_company_direct_access.py.
"""

from __future__ import annotations

import io
import json
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import select

from app.collaboration.services import records
from app.db import Base
from app.models import (
    AccessLimit, ApiToken, Asset, AssetCheckout, AuditEvent, BusinessApplication, CustomField, DisposalBatch,
    Location, ServiceAccount, SoftwareRequest, StockTake, StockTakeItem, StockTakeResult, Supplier, Tag, User,
    issue_token, utcnow,
)
from app.platform.services import audit, companies
from app.register.services import asset_merge, custom_fields, register_conflicts, stocktake, teams
from tests import paid_rows


pytestmark = pytest.mark.usefixtures("modules_on")


# Rows a refused request may still write: the page view itself, never a record.
ALLOWED = {"api_tokens", "telemetry_events"}


def _user(db, name, company, role="viewer", **kw):
    user = User(email=f"{name}@direct.test", display_name=name.title(), role=role, is_active=True,
                company_id=company.id, **kw)
    db.add(user)
    db.commit()
    return user


def _client(app, user):
    client = TestClient(app, follow_redirects=False)
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


def _post(client, path, **data):
    return client.post(path, data={"csrf_token": client.csrf_token, **data})


def _stored(db):
    """Every row of every table, to prove that a refused request changed nothing."""
    db.expire_all()
    return {table.name: sorted(json.dumps([str(v) for v in row]) for row in db.execute(select(table)).all())
            for table in Base.metadata.sorted_tables if table.name not in ALLOWED}


@pytest.fixture
def world(app, db, make_asset):
    first = companies.first_company(db)
    second = paid_rows.create_company(db, "Northwind Ltd", "test")
    db.commit()
    owner = db.query(User).filter_by(email="admin@example.test").one()
    assert owner.is_owner and owner.company_id == first.id
    people = {side: SimpleNamespace(
        editor=_user(db, f"editor-{side}", company, "editor"), admin=_user(db, f"admin-{side}", company, "admin"),
        person=_user(db, f"person-{side}", company)) for side, company in (("ours", first), ("theirs", second))}
    assets = {side: make_asset(name=f"Laptop {side}", company_id=company.id)
              for side, company in (("ours", first), ("theirs", second))}
    found = {side: make_asset(name=f"Found {side}", company_id=company.id, discovered=True, source="intune")
             for side, company in (("ours", first), ("theirs", second))}
    requests = {}
    for side in assets:
        requests[side] = SoftwareRequest(application_name=f"App {side}", decision="approved", asset_id=assets[side].id)
        db.add(requests[side])
    unlinked = SoftwareRequest(application_name="Shared app", decision="approved")
    db.add(unlinked)
    db.commit()
    return SimpleNamespace(first=first, second=second, owner=owner, people=people, assets=assets, found=found,
                           requests=requests, unlinked=unlinked,
                           clients={"owner": _client(app, owner), "admin": _client(app, people["ours"].admin),
                                    "editor": _client(app, people["ours"].editor)})


# ------------------------------------------------------------------ assets: the own company only, for an Owner too
ASSET_POSTS = {
    "edit": ("/assets/{id}/edit", {"name": "Changed", "category": "hardware"}),
    "checkout": ("/assets/{id}/checkout", {"user_id": "{person}"}),
    "return": ("/assets/{id}/return", {}),
    "expected return": ("/assets/{id}/checkout/expected-return", {"expected_return_on": "2030-01-01"}),
    "disposal evidence": ("/assets/{id}/disposal-evidence", {"kind": "certificate", "reference": "C-1"}),
    "evidence removed": ("/assets/{id}/disposal-evidence/1/remove", {}),
    "disposal batch": ("/assets/{id}/disposal-batch", {"batch_id": "1"}),
    "receive": ("/assets/{id}/receive", {}),
    "missing mark": ("/assets/{id}/missing/clear", {}),
}


@pytest.mark.parametrize("who", ["owner", "editor"])
@pytest.mark.parametrize("case", ASSET_POSTS)
def test_an_asset_of_another_company_is_not_found_and_unchanged(db, world, who, case):
    path, data = ASSET_POSTS[case]
    data = {key: value.format(person=world.people["ours"].person.id) for key, value in data.items()}
    client, before = world.clients[who], _stored(db)
    refused = _post(client, path.format(id=world.assets["theirs"].id), **data)
    assert refused.status_code == 404 and "Laptop theirs" not in refused.text
    assert _stored(db) == before
    assert _post(client, path.format(id=world.assets["ours"].id), **data).status_code != 404


@pytest.mark.parametrize("who", ["owner", "editor"])
def test_an_open_loan_of_another_company_cannot_be_returned_or_moved(db, world, who):
    theirs = world.people["theirs"].person
    db.add(AssetCheckout(asset_id=world.assets["theirs"].id, user_id=theirs.id, recipient_email=theirs.email,
                         recipient_name=theirs.display_name, checked_out_at=utcnow(), checked_out_by="x"))
    db.commit()
    before = _stored(db)
    for path in ("return", "checkout/expected-return"):
        assert _post(world.clients[who], f"/assets/{world.assets['theirs'].id}/{path}").status_code == 404
    assert _stored(db) == before


@pytest.mark.parametrize("who", ["owner", "editor"])
@pytest.mark.parametrize("action", ["accept", "retire"])
def test_a_discovered_asset_of_another_company_is_not_found(db, world, who, action):
    before = _stored(db)
    assert _post(world.clients[who], f"/discovered/{world.found['theirs'].id}/{action}").status_code == 404
    assert _stored(db) == before
    assert _post(world.clients[who], f"/discovered/{world.found['ours'].id}/{action}").status_code == 303
    db.expire_all()
    assert db.get(Asset, world.found["ours"].id).discovered is False


def test_a_discovered_asset_outside_a_tag_limit_is_not_found(app, db, world):
    tag = Tag(name="Field", name_key="field")
    db.add(tag)
    db.flush()
    db.add(AccessLimit(tag_id=tag.id, user_id=world.people["ours"].editor.id))
    db.commit()
    client = _client(app, world.people["ours"].editor)
    assert _post(client, f"/discovered/{world.found['ours'].id}/accept").status_code == 404


@pytest.mark.parametrize("op", ["single", "bulk"])
def test_triage_takes_an_owner_only_from_the_same_company(db, world, op):
    asset, client = world.found["ours"], world.clients["editor"]

    def accept(person):
        if op == "single":
            return _post(client, f"/discovered/{asset.id}/accept", owner_id=str(person.id))
        return _post(client, "/discovered/bulk", op="accept", row=str(asset.id), owner_id=str(person.id))

    accept(world.people["theirs"].person)
    db.expire_all()
    assert db.get(Asset, asset.id).discovered is True and db.get(Asset, asset.id).owner_id is None
    accept(world.people["ours"].person)
    db.expire_all()
    assert db.get(Asset, asset.id).owner_id == world.people["ours"].person.id


def test_the_shared_lock_never_returns_another_companys_asset(db, world):
    from fastapi import HTTPException

    assert register_conflicts.lock_asset(db, world.assets["ours"].id, world.first.id).id == world.assets["ours"].id
    for company in (world.first.id, None):
        with pytest.raises(HTTPException) as refused:
            register_conflicts.lock_asset(db, world.assets["theirs"].id, company)
        assert refused.value.status_code == 404


PERSON_POSTS = {
    "edit": ("editor", "/people/{id}/edit", {"display_name": "Changed"}),
    "link": ("admin", "/people/{id}/directory/link", {"account": "t|o"}),
    "unlink": ("admin", "/people/{id}/directory/1/unlink", {}),
    "delete": ("admin", "/people/{id}/delete", {}),
    "erase": ("admin", "/people/{id}/erase", {"confirm_name": "Person-Theirs"}),
    "export": ("admin", "/people/{id}/export", {}),
    "account": ("admin", "/admin/users/{id}/edit", {"display_name": "Changed", "role": "admin", "is_active": "on"}),
    "entra": ("admin", "/admin/users/{id}/entra/unlink", {}),
    "password": ("admin", "/admin/users/{id}/password", {}),
    "unlock": ("admin", "/admin/users/{id}/unlock", {}),
    "deactivate": ("admin", "/admin/users/{id}/deactivate", {}),
    "invite": ("admin", "/admin/users/{id}/invite", {}),
    "authenticator": ("admin", "/admin/users/{id}/mfa/remove", {}),
    "limits": ("admin", "/admin/users/{id}/limits", {}),
    "owner": ("admin", "/admin/users/{id}/owner", {"owner": "1"}),
}


@pytest.mark.parametrize("case", PERSON_POSTS)
def test_a_person_of_another_company_cannot_be_changed(db, world, case):
    who, path, data = PERSON_POSTS[case]
    before = _stored(db)
    assert _post(world.clients[who], path.format(id=world.people["theirs"].person.id), **data).status_code == 404
    assert _stored(db) == before


def test_an_owner_still_administers_the_people_of_every_company(db, world):
    theirs = world.people["theirs"].person
    assert _post(world.clients["owner"], f"/admin/users/{theirs.id}/deactivate").status_code in (200, 303)
    db.expire_all()
    assert db.get(User, theirs.id).is_active is False


def test_an_inactive_or_demoted_owner_does_not_reach_other_companies(world):
    assert companies.may_switch(world.owner)
    world.owner.is_active = False
    assert not companies.may_switch(world.owner)
    for who in (world.people["ours"].admin, world.people["ours"].editor):
        assert not companies.may_switch(who)


# ------------------------------------------------------------------ software requests follow their asset's company
@pytest.mark.parametrize("who", ["owner", "editor"])
def test_a_request_follows_the_company_of_its_asset(db, world, who):
    client, theirs, before = world.clients[who], world.requests["theirs"].id, _stored(db)
    for path in (f"/requests/{theirs}", f"/requests/{theirs}/edit"):
        assert client.get(path).status_code == 404
    for path in ("edit", "create-asset"):
        assert _post(client, f"/requests/{theirs}/{path}", application_name="Changed").status_code == 404
    if who == "owner":
        assert _post(client, f"/requests/{theirs}/delete").status_code == 404
    assert _stored(db) == before
    for open_id in (world.requests["ours"].id, world.unlinked.id):
        assert client.get(f"/requests/{open_id}").status_code == 200


def test_an_asset_made_from_a_request_joins_the_editors_company(app, db, world):
    client = _client(app, world.people["theirs"].editor)
    assert _post(client, f"/requests/{world.unlinked.id}/create-asset").status_code == 303
    db.expire_all()
    asset = db.get(Asset, db.get(SoftwareRequest, world.unlinked.id).asset_id)
    assert asset.company_id == world.second.id
    assert world.clients["editor"].get(f"/requests/{world.unlinked.id}").status_code == 404


def test_a_request_owned_in_another_company_makes_no_asset(db, world):
    world.unlinked.owner_id = world.people["theirs"].person.id
    db.commit()
    assets = db.query(Asset).count()
    assert _post(world.clients["editor"], f"/requests/{world.unlinked.id}/create-asset").status_code == 303
    db.expire_all()
    assert db.query(Asset).count() == assets and db.get(SoftwareRequest, world.unlinked.id).asset_id is None


def test_a_request_takes_a_new_owner_only_from_the_editors_company(db, world):
    form = {"application_name": "Tool", "decision": "denied", "decision_date": "2026-12-01", "currency": "GBP"}
    client, theirs, ours = world.clients["editor"], world.people["theirs"].person, world.people["ours"].person
    page = client.get("/requests/new").text
    offered = document_fromstring(page).xpath("//select[@name='owner_id']/option/@value")
    assert str(ours.id) in offered and str(theirs.id) not in offered
    refused = _post(client, "/requests/new", **form, owner_id=str(theirs.id))
    unknown = _post(client, "/requests/new", **form, owner_id="99999999")
    for answer in (refused, unknown):  # the same words, so the form does not say who exists
        assert "Owner must be an existing owner, or blank." in answer.text
    assert theirs.display_name not in refused.text
    assert _post(client, "/requests/new", **form, owner_id=str(ours.id)).status_code == 303
    # Someone stored earlier stays shown, and the request saves unchanged.
    world.unlinked.owner_id = theirs.id
    db.commit()
    kept = document_fromstring(client.get(f"/requests/{world.unlinked.id}/edit").text)
    assert kept.xpath("//select[@name='owner_id']/option[@selected]/@value") == [str(theirs.id)]
    assert _post(client, f"/requests/{world.unlinked.id}/edit", **form, owner_id=str(theirs.id)).status_code == 303


# ------------------------------------------------------------------ new records and the asset form
def _asset_form(**fields):
    return {"name": "New laptop", "category": "hardware", "lifecycle_stage": "in_use", "classification": "Internal",
            "currency": "GBP", **fields}


def test_new_records_join_the_company_of_the_person_adding_them(app, db, world):
    client = _client(app, world.people["theirs"].admin)
    page = document_fromstring(client.get("/assets/new").text)
    assert page.xpath("//select[@name='company_id']/option/@value") == [str(world.second.id)]
    assert _post(client, "/assets/new", **_asset_form()).status_code == 303
    assert _post(client, "/disposals/new", reference="B-1").status_code == 303
    batch = db.query(DisposalBatch).one()
    assert batch.company_id == world.second.id and client.get(f"/disposals/{batch.id}").status_code == 200
    offered = "//select[@name='batch_id']/option[@value=$id]"
    assert document_fromstring(client.get("/assets").text).xpath(offered, id=str(batch.id))
    assert not document_fromstring(world.clients["owner"].get("/assets").text).xpath(offered, id=str(batch.id))
    _post(client, "/people/new", email="made@direct.test", display_name="Made")
    _post(client, "/quick/people", email="quick@direct.test", display_name="Quick")
    _post(client, "/admin/users/new", email="account@direct.test", display_name="Account", role="viewer",
          password="a long enough passphrase", confirm_password="a long enough passphrase")
    assert not teams.import_csv(db, b"email,display_name\ncsv@direct.test,Csv\n", "x",
                                actor_user=world.people["theirs"].admin).errors
    db.commit()
    assert db.query(Asset).filter_by(name="New laptop").one().company_id == world.second.id
    made = {u.email.split("@")[0]: u.company_id for u in db.query(User).filter(User.email.in_(
        [f"{n}@direct.test" for n in ("made", "quick", "account", "csv")]))}
    assert made == dict.fromkeys(("made", "quick", "account", "csv"), world.second.id)


def test_only_an_owner_chooses_another_company_for_an_asset(db, world):
    from tests.asset_edit import edit_asset

    asset, editor, owner = world.assets["ours"], world.clients["editor"], world.clients["owner"]
    path, form = f"/assets/{asset.id}/edit", _asset_form(company_id=str(world.second.id))
    for response in (_post(editor, "/assets/new", **form),
                     edit_asset(editor, path, data={"csrf_token": editor.csrf_token, **form})):
        assert response.status_code == 200 and "Only an Owner can choose another company." in response.text
    db.expire_all()
    assert db.get(Asset, asset.id).company_id == world.first.id and db.query(Asset).filter_by(name="New laptop").count() == 0
    assert document_fromstring(editor.get(path).text).xpath("//select[@name='company_id']/option/@value") == [
        str(world.first.id)]
    assert edit_asset(owner, path, data={"csrf_token": owner.csrf_token, **form}).status_code == 303
    db.expire_all()
    assert db.get(Asset, asset.id).company_id == world.second.id
    assert owner.get(f"/assets/{asset.id}").status_code == 404  # moved away, so no longer theirs to open


def test_the_asset_form_offers_people_of_the_own_company_and_keeps_the_stored_one(db, world):
    asset, theirs, ours = world.assets["ours"], world.people["theirs"].person, world.people["ours"].person

    def offered(who, path):
        return document_fromstring(world.clients[who].get(path).text).xpath("//select[@name='owner_id']/option/@value")

    for path in ("/assets/new", f"/assets/{asset.id}/edit"):
        assert str(ours.id) in offered("editor", path) and str(theirs.id) not in offered("editor", path)
        assert str(theirs.id) in offered("owner", path)  # an Owner may move the asset to that company
    asset.owner_id = theirs.id
    db.commit()
    assert str(theirs.id) in offered("editor", f"/assets/{asset.id}/edit")


def test_a_posted_person_id_never_shows_someone_of_another_company(db, world):
    db.add(CustomField(key="approver", label="Approver", type="person", rank=1, is_active=True))
    db.commit()
    key = custom_fields.active_fields(db)[0].form_key
    theirs = world.people["theirs"].person
    page = _post(world.clients["editor"], "/assets/new", **_asset_form(name="", **{key: str(theirs.id)}))
    assert page.status_code == 200 and theirs.display_name not in page.text and theirs.email not in page.text


# ------------------------------------------------------------------ the CSV import
def test_a_custom_person_field_takes_only_the_companys_own_people(client, db, world):
    from tests.asset_edit import edit_asset

    db.add(CustomField(key="approver", label="Approver", type="person", rank=1, is_active=True))
    db.commit()
    key = custom_fields.active_fields(db)[0].form_key
    asset, ours, theirs = world.assets["ours"], world.people["ours"].person, world.people["theirs"].person
    editor, owner, path = world.clients["editor"], world.clients["owner"], f"/assets/{world.assets['ours'].id}/edit"
    refused = "must belong to the selected company."

    def save(who, **fields):
        return edit_asset(who, path, data={"csrf_token": who.csrf_token, **_asset_form(**fields)})

    def stored():
        db.expire_all()
        return custom_fields.values_of(db.get(Asset, asset.id)).get("approver")

    for response in (save(editor, **{key: str(theirs.id)}), save(owner, **{key: str(theirs.id)}),
                     _post(editor, "/assets/new", **_asset_form(**{key: str(theirs.id)}))):
        assert response.status_code == 200 and refused in response.text
    headers = _bearer(db, world, ALL)
    headers["If-Match"] = client.get(f"/api/v1/assets/{asset.id}", headers=headers).headers["ETag"]
    for call, url in ((client.patch, f"/api/v1/assets/{asset.id}"), (client.post, "/api/v1/assets")):
        made = call(url, headers=headers, json={"name": "New laptop", "category": "hardware", key: str(theirs.id)})
        assert made.status_code == 400 and refused in made.text
    assert stored() is None and db.query(Asset).filter_by(name="New laptop").count() == 0
    assert save(editor, **{key: str(ours.id)}).status_code == 303 and stored() == ours.id
    # Someone stored before the rule stays while the field is left alone.
    row = db.get(Asset, asset.id)
    row.attributes = {**(row.attributes or {}), "custom": {"approver": theirs.id}}
    db.commit()
    assert save(editor, name="Renamed", **{key: str(theirs.id)}).status_code == 303 and stored() == theirs.id
    # An Owner moving the asset names someone of the company it goes to.
    row = db.get(Asset, asset.id)
    row.attributes = {**row.attributes, "custom": {}}
    db.commit()
    moved = {"company_id": str(world.second.id)}
    assert refused in save(owner, **moved, **{key: str(ours.id)}).text
    assert save(owner, **moved, **{key: str(theirs.id)}).status_code == 303 and stored() == theirs.id


def _import(client, text):
    page = client.post("/import/assets", data={"csrf_token": client.csrf_token},
                       files={"file": ("assets.csv", io.BytesIO(text.encode()), "text/csv")})
    token = document_fromstring(page.text).xpath("//input[@name='token']/@value")
    return page.text, token[0] if token else None


def test_the_import_keeps_to_the_importers_company(app, db, world):
    theirs, editor = world.assets["theirs"], world.clients["editor"]
    for client in (editor, world.clients["owner"]):
        page, token = _import(client, f"asset_tag,name,category\n{theirs.asset_tag},Taken,hardware\n")
        assert token is None and "Unknown asset tag" in page
    page, token = _import(editor, f"asset_tag,name,category,company\n,Moved,hardware,{world.second.name}\n")
    assert token is None and "Only an Owner can choose another company." in page
    page, token = _import(editor, "asset_tag,name,category,owner_email\n,Owned,hardware,person-theirs@direct.test\n")
    assert token is None and "is not a known user." in page
    client = _client(app, world.people["theirs"].editor)
    _page, token = _import(client, "asset_tag,name,category\n,Imported,hardware\n")
    _post(client, "/import/assets", token=token, confirm="1")
    assert db.query(Asset).filter_by(name="Imported").one().company_id == world.second.id


# ------------------------------------------------------------------ the API
def _bearer(db, world, scopes, user=None, account=None):
    _row, token = issue_token(db, "t", user or world.owner, scopes, service_account=account)
    db.commit()
    return {"Authorization": f"Bearer {token}"}


ALL = ("read", "assets:create", "assets:update", "assets:retire", "requests:create")


def test_a_token_reads_and_changes_only_its_owners_company(client, db, world):
    headers, before = _bearer(db, world, ALL), _stored(db)
    theirs = f"/api/v1/assets/{world.assets['theirs'].id}"
    assert client.get(theirs, headers=headers).status_code == 404
    assert client.patch(theirs, headers=headers, json={"name": "Changed"}).status_code == 404
    assert client.post(f"{theirs}/retire", headers=headers).status_code == 404
    assert _stored(db) == before
    ours = f"/api/v1/assets/{world.assets['ours'].id}"
    etag = client.get(ours, headers=headers).headers["ETag"]
    assert client.patch(ours, headers={**headers, "If-Match": etag}, json={"name": "Changed"}).status_code == 200
    assert client.post(f"{ours}/retire", headers=headers).status_code == 200


def test_an_asset_made_through_the_api_joins_the_tokens_company(client, db, world):
    headers = _bearer(db, world, ALL, world.people["theirs"].editor)
    made = client.post("/api/v1/assets", headers=headers, json={"name": "Api", "category": "hardware"})
    assert made.status_code == 201
    assert db.get(Asset, made.json()["id"]).company_id == world.second.id


def test_a_request_made_through_the_api_takes_an_owner_from_the_tokens_company(client, db, world):
    headers = _bearer(db, world, ALL, world.people["ours"].editor)
    body = {"application_name": "Api tool", "decision": "denied", "decision_date": "2026-12-01"}
    refused = client.post("/api/v1/requests", headers=headers,
                          json={**body, "owner_id": world.people["theirs"].person.id})
    assert refused.status_code == 400 and "Owner must be an existing owner" in refused.text
    assert client.post("/api/v1/requests", headers=headers,
                       json={**body, "owner_id": world.people["ours"].person.id}).status_code == 201


def test_a_service_account_with_no_company_reaches_nothing_directly_once_there_are_two(client, db, world):
    account = ServiceAccount(name="feed", role="editor", company_id=None, created_by=world.owner.id)
    db.add(account)
    db.flush()
    headers = _bearer(db, world, ALL, account=account)
    for side in ("ours", "theirs"):
        assert client.get(f"/api/v1/assets/{world.assets[side].id}", headers=headers).status_code == 404
    count = db.query(Asset).count()
    made = client.post("/api/v1/assets", headers=headers, json={"name": "Api", "category": "hardware"})
    assert made.status_code == 403 and "An Owner must allocate it first" in made.text
    assert db.query(Asset).count() == count
    account.company_id = world.second.id
    db.commit()
    assert client.get(f"/api/v1/assets/{world.assets['theirs'].id}", headers=headers).status_code == 200


def test_a_service_account_with_no_company_reads_no_asset_even_while_there_is_one(client, db, make_asset):
    """#1008: a scope with no company matches nothing, so an Owner must allocate the account before it can read."""
    owner = db.query(User).filter_by(email="admin@example.test").one()
    account = ServiceAccount(name="feed", role="editor", company_id=None, created_by=owner.id)
    db.add(account)
    db.flush()
    _row, token = issue_token(db, "t", owner, ALL, service_account=account)
    asset = make_asset(name="Only")
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get(f"/api/v1/assets/{asset.id}", headers=headers).status_code == 404
    account.company_id = asset.company_id
    db.commit()
    assert client.get(f"/api/v1/assets/{asset.id}", headers=headers).status_code == 200
    assert client.post("/api/v1/assets", headers=headers,
                       json={"name": "Api", "category": "hardware"}).status_code == 201
    assert db.query(ApiToken).count() == 1


def test_notes_and_follows_keep_to_the_company_of_the_record(db, make_contract, world):
    editor, owner = world.people["ours"].editor, world.owner
    contracts = {side: make_contract(name=side, company_id=company.id)
                 for side, company in (("ours", world.first), ("theirs", world.second))}
    for kind, pair in (("asset", world.assets), ("contract", contracts)):
        for user in (editor, owner):
            assert records.can_see(db, user, kind, pair["ours"].id)
            assert not records.can_see(db, user, kind, pair["theirs"].id)
            assert not records.can_write(db, user, kind, pair["theirs"].id)
    theirs = world.people["theirs"].person
    assert not records.can_see(db, editor, "person", theirs.id) and records.can_see(db, owner, "person", theirs.id)
    seen = {p.id for p in records.visible_people(db, "asset", world.assets["theirs"].id, limit=50)}
    assert world.people["theirs"].editor.id in seen and editor.id not in seen


def test_a_custom_role_gives_no_access_to_another_company(app, db, world):
    role = paid_rows.save_role(db, "Desk", paid_rows.parse_role_form({"area_assets": "edit", "area_people": "edit"}), "x")
    db.commit()
    client = _client(app, _user(db, "desk", world.first, "custom", custom_role_id=role.id))
    assert client.get(f"/assets/{world.assets['theirs'].id}").status_code == 404
    assert client.get(f"/people/{world.people['theirs'].person.id}").status_code == 404
    assert client.get(f"/assets/{world.assets['ours'].id}").status_code == 200


def _record(db, model, name, company, **kw):
    record = model(company_id=company.id, name=name, name_key=name.lower(), **kw)
    db.add(record)
    db.commit()
    return record


# ------------------------------------------------------------------ stock-takes: the own company's assets only
def _take(db, user, location=None):
    st = stocktake.start(db, user, location.id if location else None)
    db.commit()
    return st


def _seen(db, st, asset, who="someone@direct.test"):
    db.add(StockTakeItem(stock_take_id=st.id, asset_id=asset.id, asset_tag=asset.asset_tag, seen_at=utcnow(),
                         seen_by=who, how="typed"))
    db.commit()


def test_a_stock_take_records_only_the_own_companys_assets(db, world):
    client = world.clients["editor"]
    theirs = world.assets["theirs"]
    st = _take(db, world.people["ours"].editor)
    refused = client.post(f"/stock-takes/{st.id}/seen", headers={"accept": "application/json"},
                          data={"code": theirs.asset_tag, "csrf_token": client.csrf_token})
    assert refused.status_code == 422
    assert refused.json()["message"] == f"No asset {theirs.asset_tag} that you can see."
    assert db.query(StockTakeItem).count() == 0


@pytest.mark.parametrize("who", ["owner", "editor"])
def test_finishing_never_changes_or_records_another_companys_asset(db, world, who):
    """A stock-take open from before could already hold another company's scans."""
    location = Location(name="Shared office")
    db.add(location)
    db.commit()
    ours, theirs = world.assets["ours"], world.assets["theirs"]
    left_out = world.found["theirs"]
    for asset in (ours, theirs, left_out):
        asset.location_id, asset.missing_since = location.id, utcnow().date()
    db.commit()
    st = _take(db, world.people["ours"].editor, location)
    _seen(db, st, ours)
    _seen(db, st, theirs)
    client = world.clients[who]
    page = client.get(f"/stock-takes/{st.id}").text
    assert ours.asset_tag in page and theirs.asset_tag not in page
    assert _post(client, f"/stock-takes/{st.id}/finish", confirm="1").status_code == 303
    db.expire_all()
    assert db.get(Asset, ours.id).missing_since is None
    assert db.get(Asset, theirs.id).missing_since is not None
    assert {r.asset_id for r in db.query(StockTakeResult)} == {ours.id}
    assert db.query(AuditEvent).filter(AuditEvent.entity_type == "asset", AuditEvent.entity_id == theirs.id).count() == 0
    results = client.get(f"/stock-takes/{st.id}/results").text
    assert theirs.asset_tag not in results and left_out.asset_tag not in results
    assert _post(client, f"/stock-takes/{st.id}/missing", ids=str(left_out.id)).status_code == 303
    db.expire_all()
    assert db.get(Asset, left_out.id).missing_stock_take_id is None


def test_an_old_finished_result_shows_and_acts_on_no_other_companys_line(db, world):
    location = Location(name="Store")
    db.add(location)
    db.commit()
    ours, theirs = world.assets["ours"], world.assets["theirs"]
    ours.location_id = theirs.location_id = location.id
    db.commit()
    st = _take(db, world.people["ours"].editor, location)
    st.status = "finished"
    stocktake.write_snapshot(db, st, utcnow())  # every company, as finishing wrote it before #851 was applied here
    db.commit()
    client = world.clients["editor"]
    text = client.get(f"/stock-takes/{st.id}/results.csv").text
    assert ours.asset_tag in text and theirs.asset_tag not in text
    for asset in (ours, theirs):
        assert _post(client, f"/stock-takes/{st.id}/missing", ids=str(asset.id)).status_code == 303
    db.expire_all()
    assert db.get(Asset, ours.id).missing_stock_take_id == st.id
    assert db.get(Asset, theirs.id).missing_stock_take_id is None


@pytest.mark.parametrize("action", ["seen", "pause", "finish"])
def test_a_stock_take_of_another_companys_assets_is_left_alone(app, db, world, action):
    theirs = world.people["theirs"].editor
    st = _take(db, theirs)
    assert _post(_client(app, theirs), f"/stock-takes/{st.id}/seen",
                 code=world.assets["theirs"].asset_tag).status_code == 303
    client = world.clients["editor"]
    assert _post(client, f"/stock-takes/{st.id}/{action}", confirm="1",
                 code=world.assets["ours"].asset_tag).status_code == 404
    db.expire_all()
    assert db.get(StockTake, st.id).status == "open"
    assert db.query(StockTakeItem).count() == 1
    assert client.get(f"/stock-takes/{st.id}").status_code == 404


def test_the_old_label_of_a_merged_asset_records_the_one_that_took_its_place(db, world, make_asset):
    location = Location(name="Store")
    db.add(location)
    db.commit()
    survivor = make_asset(name="Kept", company_id=world.first.id, location_id=location.id)
    old = make_asset(name="Duplicate", company_id=world.first.id, location_id=location.id)
    old_tag, editor = old.asset_tag, world.people["ours"].editor
    asset_merge.merge(db, old, survivor, editor)
    st = _take(db, editor, location)
    assert _post(world.clients["editor"], f"/stock-takes/{st.id}/seen", code=old_tag).status_code == 303
    assert [i.asset_id for i in db.query(StockTakeItem)] == [survivor.id]
    assert survivor not in stocktake.results(db, st, world.first.id).missing


# ------------------------------------------------------------------ the activity log
def _logged(db, kind, ident, word, action="update", changes=None):
    audit.record(db, "connector:intune", action, kind, ident, f"Event {word}", changes)
    db.commit()


def _log(client, **query):
    page = client.get("/audit", params=query)
    assert page.status_code == 200
    return set(re.findall(r"Event (\w+)", page.text))


@pytest.fixture
def logged(db, world):
    supplier = Supplier(name="Shared")
    db.add(supplier)
    db.commit()
    for side in ("ours", "theirs"):
        company = world.first if side == "ours" else world.second
        _logged(db, "asset", world.assets[side].id, f"asset{side}")
        _logged(db, "person", world.people[side].person.id, f"person{side}")
        _logged(db, "user", world.people[side].person.id, f"user{side}")
        record = _record(db, BusinessApplication, f"App {side}", company)
        _logged(db, "business_application", record.id, f"app{side}")
        _logged(db, "company", company.id, f"company{side}")
        _logged(db, "publisher_link", supplier.id, f"publisher{side}", changes={"company_id": [None, company.id]})
        audit.record(db, "a@direct.test", "export", "software", None, f"Event export{side} for company {company.id}")
        # A record since deleted: the deletion says whose it was.
        _logged(db, "asset", 900000 + company.id, f"gone{side}")
        _logged(db, "asset", 900000 + company.id, f"deleted{side}", "delete", {"company_id": [company.id, None]})
    _logged(db, "asset", 999999, "unknown")
    _logged(db, "supplier", supplier.id, "shared")
    _logged(db, "settings", None, "settings")
    return world


OURS = {f"{kind}ours" for kind in ("asset", "person", "user", "app", "company", "publisher", "export", "gone",
                                   "deleted")} | {"shared", "settings"}


@pytest.mark.parametrize("who", ["admin", "editor"])
def test_the_activity_log_keeps_to_the_readers_company(logged, who):
    client = logged.clients[who]
    assert _log(client) == OURS
    assert _log(client, q="Event") == OURS
    assert _log(client, entity_type="asset") == {"assetours", "goneours", "deletedours"}
    assert _log(client, q="theirs") == set()
    assert f"{len(OURS)} events" not in client.get("/audit?q=theirs").text


def test_an_owner_and_a_register_of_one_company_read_every_event(db, logged):
    assert {"assettheirs", "unknown", "companytheirs"} <= _log(logged.clients["owner"])
    assert _log(logged.clients["owner"]) >= OURS


def test_one_company_reads_every_event(app, db):
    _logged(db, "asset", 999999, "unknown")
    editor = _user(db, "only", companies.first_company(db), "editor")
    assert _log(_client(app, editor)) == {"unknown"}


@pytest.mark.parametrize("kind", ["asset", "contract"])
def test_a_deletion_says_which_company_the_record_was(db, world, make_contract, kind):
    record = world.assets["ours"] if kind == "asset" else make_contract(company_id=world.first.id)
    assert _post(world.clients["admin"], f"/{kind}s/{record.id}/delete", force="1").status_code == 303
    event = db.query(AuditEvent).filter_by(entity_type=kind, entity_id=record.id, action="delete").one()
    assert event.changes["company_id"] == [world.first.id, None]
