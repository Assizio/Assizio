"""Merging a duplicate asset into the one that stays, and "Matched on" (3.13.0, #537; docs/ASSET-MERGE-SPEC.md).

Pins every rule of app/register/services/asset_merge.py (company, permission, tag limit, self, already merged, open
check-outs), that each kind of child is moved, the unique-key dedupe, blank-fill without overwriting, the audit on both
records, the redirects of the asset page and /a/<tag>, the API field, the page, the foreign key coverage and the
``matched_on`` value reconcile writes for each key.

Core's tests. Those that need ee/ are in ee/tests/test_asset_merge.py.
"""

from __future__ import annotations

import re
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import text

from app.connectors import reconcile
from app.connectors.base import Connector, DiscoveredDevice
from app.db import Base
from app.models import (
    Asset, AssetCheckout, AssetConfirmation, AssetLink, AssetTag, AuditEvent, BusinessApplication,
    BusinessApplicationAsset, Comment, Company, ContractAsset, DeviceSecurity, DeviceSecurityHistory,
    DeviceSoftwarePosture, DeviceSoftwarePostureHistory, EntityLink, Integration, RecordFollow, SourceRecord,
    StockTake, StockTakeItem, Suggestion, SuggestionDismissal, Tag, User,
)
from app.register.services import asset_merge, tags
from tests import paid_rows
from tests.html_query import one, text as node_text  # noqa: F401


NOW = datetime(2026, 12, 1, 9, 0)


def _user(db, role="editor", email=None):
    user = User(email=email or f"{role}.{db.query(User).count()}@example.test", display_name=role.title(), role=role,
                is_active=True)
    db.add(user)
    db.commit()
    return user


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _counts(db, table: str, column: str, asset_id: int) -> int:
    return db.execute(text(f"SELECT count(*) FROM {table} WHERE {column} = :i"), {"i": asset_id}).scalar_one()


@pytest.fixture()
def pair(db, make_asset):
    """The duplicate (source) and the survivor (target)."""
    return make_asset(name="Dup laptop", serial_number="SN-1"), make_asset(name="Keeper laptop")


@pytest.fixture()
def editor(db):
    return _user(db, "editor")


# ------------------------------------------------------------------ the rules

def test_merge_retires_the_source_and_points_it_at_the_survivor(db, pair, editor):
    source, target = pair
    moved = asset_merge.merge(db, source, target, editor)
    db.expire_all()
    assert moved == {}
    assert source.lifecycle_stage == "retired" and source.merged_into_asset_id == target.id
    assert target.merged_into_asset_id is None
    assert db.get(Asset, source.id) is not None  # kept, not deleted


def test_two_assets_of_different_companies_are_refused(db, pair, editor):
    source, target = pair
    other = Company(name="Other", name_key="other")
    db.add(other)
    db.commit()
    target.company_id = other.id
    db.commit()
    with pytest.raises(asset_merge.MergeError, match="same company"):
        asset_merge.merge(db, source, target, editor)
    db.expire_all()
    assert source.merged_into_asset_id is None


def test_a_viewer_and_staff_cannot_merge(db, pair):
    source, target = pair
    for role in ("viewer", "staff"):
        with pytest.raises(asset_merge.MergeError, match="edit both"):
            asset_merge.merge(db, source, target, _user(db, role))
    db.expire_all()
    assert source.merged_into_asset_id is None


def _custom(db, areas, email):
    from app.models import CustomRole
    from app.platform.services import permissions

    grants = permissions.to_json(permissions.clean({"areas": areas, "actions": []}))
    role = CustomRole(name=f"Role {email}", name_key=f"role {email}", permissions=grants)
    db.add(role)
    db.commit()
    user = User(email=email, display_name="Custom", role="custom", custom_role_id=role.id, is_active=True)
    db.add(user)
    db.commit()
    return user


def test_a_custom_role_needs_edit_on_assets(db, pair):
    source, target = pair
    with pytest.raises(asset_merge.MergeError, match="edit both"):
        asset_merge.merge(db, source, target, _custom(db, {"assets": "view"}, "looker@example.test"))
    asset_merge.merge(db, source, target, _custom(db, {"assets": "edit"}, "maker@example.test"))
    db.expire_all()
    assert source.merged_into_asset_id == target.id


def test_a_person_limited_by_tag_must_see_both_assets(db, pair, editor):
    source, target = pair
    tag = tags.create_tag(db, "Ring fenced", "test")
    db.commit()
    db.add(AssetTag(asset_id=source.id, tag_id=tag.id))
    db.commit()
    paid_rows.set_limits(db, [tag.id], "test", user=editor)
    db.commit()
    with pytest.raises(asset_merge.MergeError, match="see both"):  # the survivor carries none of their tags
        asset_merge.merge(db, source, target, editor)
    db.expire_all()
    assert source.merged_into_asset_id is None
    db.add(AssetTag(asset_id=target.id, tag_id=tag.id))
    db.commit()
    asset_merge.merge(db, source, target, editor)  # both visible now
    db.expire_all()
    assert source.merged_into_asset_id == target.id


def test_an_asset_cannot_be_merged_into_itself(db, pair, editor):
    source, _ = pair
    with pytest.raises(asset_merge.MergeError, match="itself"):
        asset_merge.merge(db, source, source, editor)


def test_a_merged_asset_cannot_be_merged_again_or_stay(db, make_asset, pair, editor):
    source, target = pair
    third = make_asset(name="Third")
    asset_merge.merge(db, source, target, editor)
    with pytest.raises(asset_merge.MergeError, match="already been merged"):
        asset_merge.merge(db, source, third, editor)
    with pytest.raises(asset_merge.MergeError, match="cannot be the one that stays"):
        asset_merge.merge(db, third, source, editor)
    db.expire_all()
    assert third.merged_into_asset_id is None


def test_two_open_checkouts_are_refused_but_one_moves(db, pair, editor):
    source, target = pair
    for asset in (source, target):
        db.add(AssetCheckout(asset_id=asset.id, recipient_email="a@example.test", recipient_name="A",
                             checked_out_at=NOW, checked_out_by="x"))
    db.commit()
    with pytest.raises(asset_merge.MergeError, match="checked out"):
        asset_merge.merge(db, source, target, editor)
    db.query(AssetCheckout).filter(AssetCheckout.asset_id == target.id).update({"returned_at": NOW})
    db.commit()
    asset_merge.merge(db, source, target, editor)
    assert _counts(db, "asset_checkouts", "asset_id", target.id) == 2
    assert _counts(db, "asset_checkouts", "asset_id", source.id) == 0


# ------------------------------------------------------------------ what moves

def _populate(db, asset, other_user, key="a"):
    """One row of every kind that points at ``asset``."""
    contract_company = db.query(Company).order_by(Company.id).first().id
    db.add_all([
        SourceRecord(source="intune", external_id=f"ext-{key}", asset_id=asset.id),
        DeviceSecurity(asset_id=asset.id, source="tenable", synced_at=NOW, critical=1),
        DeviceSecurityHistory(asset_id=asset.id, source="tenable", synced_at=NOW),
        DeviceSoftwarePosture(company_id=contract_company, asset_id=asset.id, source_system="intune",
                              last_synced_at=NOW),
        DeviceSoftwarePostureHistory(company_id=contract_company, asset_id=asset.id, source_system="intune",
                                     last_synced_at=NOW),
        Comment(asset_id=asset.id, body=f"note {key}"),
        RecordFollow(user_id=other_user.id, asset_id=asset.id),
        Suggestion(company_id=contract_company, rule_key="no_owner", fingerprint=f"no_owner:asset:{asset.id}",
                   entity_type="asset", entity_id=asset.id, status="pending", title="t"),
        SuggestionDismissal(check_key="no_owner", asset_id=asset.id),
        AssetCheckout(asset_id=asset.id, recipient_email="a@example.test", recipient_name="A", checked_out_at=NOW,
                      checked_out_by="x", returned_at=NOW),
        AssetConfirmation(asset_id=asset.id, kind="editor", actor="x"),
    ])
    take = StockTake(status="open")
    db.add(take)
    db.flush()
    db.add(StockTakeItem(stock_take_id=take.id, asset_id=asset.id, asset_tag=asset.asset_tag))
    db.commit()


def test_every_kind_of_child_moves_to_the_survivor(db, pair, editor, make_contract):
    source, target = pair
    contract = make_contract()
    app_row = BusinessApplication(name="CRM", name_key="crm")
    db.add(app_row)
    tag = Tag(name="Blue", name_key="blue")
    db.add(tag)
    db.commit()
    db.add_all([ContractAsset(contract_id=contract.id, asset_id=source.id),
                BusinessApplicationAsset(application_id=app_row.id, asset_id=source.id),
                AssetTag(asset_id=source.id, tag_id=tag.id)])
    _populate(db, source, editor)
    moved = asset_merge.merge(db, source, target, editor)
    for table, column in (("source_records", "asset_id"), ("device_security", "asset_id"),
                          ("device_security_history", "asset_id"), ("device_software_posture", "asset_id"),
                          ("device_software_posture_history", "asset_id"), ("contract_assets", "asset_id"),
                          ("business_application_assets", "asset_id"), ("suggestion_dismissals", "asset_id"),
                          ("comments", "asset_id"), ("asset_checkouts", "asset_id"),
                          ("asset_confirmations", "asset_id"), ("stock_take_items", "asset_id"),
                          ("asset_tags", "asset_id"), ("record_follows", "asset_id")):
        assert _counts(db, table, column, source.id) == 0, table
        assert _counts(db, table, column, target.id) == 1, table
    suggestion = db.query(Suggestion).one()
    assert (suggestion.entity_id, suggestion.fingerprint) == (target.id, f"no_owner:asset:{target.id}")
    assert moved["Connector records"] == 1 and moved["Comments"] == 1 and moved["Suggestions"] == 1


def test_asset_links_move_and_never_join_the_survivor_to_itself(db, make_asset, pair, editor):
    source, target = pair
    other, third = make_asset(name="Other"), make_asset(name="Third")
    db.add_all([AssetLink(from_asset_id=source.id, to_asset_id=other.id, relation="depends_on"),
                AssetLink(from_asset_id=target.id, to_asset_id=other.id, relation="depends_on"),  # the same link
                AssetLink(from_asset_id=third.id, to_asset_id=source.id, relation="depends_on"),
                AssetLink(from_asset_id=source.id, to_asset_id=target.id, relation="depends_on")])  # would be a self link
    db.commit()
    asset_merge.merge(db, source, target, editor)
    rows = {(r.from_asset_id, r.to_asset_id) for r in db.query(AssetLink)}
    assert rows == {(target.id, other.id), (third.id, target.id)}


def test_graph_links_move_at_both_ends_without_a_duplicate_or_a_self_link(db, make_asset, pair, editor):
    source, target = pair
    other = make_asset(name="Other")

    def edge(src, dst, rel="hosted_on", origin="manual"):
        return EntityLink(source_type="asset", source_id=src, target_type="asset", target_id=dst,
                          relationship_type=rel, origin=origin)

    db.add_all([edge(source.id, other.id), edge(target.id, other.id),  # the survivor has the same edge
                edge(other.id, source.id, "depends_on"), edge(source.id, target.id), edge(target.id, source.id),
                edge(source.id, other.id, "hosted_on", "connector:azure")])
    db.commit()
    asset_merge.merge(db, source, target, editor)
    rows = {(e.source_id, e.target_id, e.relationship_type, e.origin) for e in db.query(EntityLink)}
    assert rows == {(target.id, other.id, "hosted_on", "manual"), (other.id, target.id, "depends_on", "manual"),
                    (target.id, other.id, "hosted_on", "connector:azure")}
    assert not any(e.source_id == source.id or e.target_id == source.id for e in db.query(EntityLink))


def test_a_row_the_survivor_already_has_wins_under_a_unique_key(db, pair, editor, make_contract):
    source, target = pair
    contract = make_contract()
    tag = Tag(name="Blue", name_key="blue")
    db.add(tag)
    db.commit()
    db.add_all([ContractAsset(contract_id=contract.id, asset_id=source.id),
                ContractAsset(contract_id=contract.id, asset_id=target.id),
                AssetTag(asset_id=source.id, tag_id=tag.id), AssetTag(asset_id=target.id, tag_id=tag.id),
                DeviceSecurity(asset_id=source.id, source="tenable", synced_at=NOW, critical=9),
                DeviceSecurity(asset_id=target.id, source="tenable", synced_at=NOW, critical=2)])
    db.commit()
    asset_merge.merge(db, source, target, editor)
    assert _counts(db, "contract_assets", "contract_id", contract.id) == 1
    assert _counts(db, "asset_tags", "asset_id", target.id) == 1
    assert target.tags == [tag.name] and not source.tags
    assert db.query(DeviceSecurity).one().critical == 2


def test_an_open_suggestion_the_survivor_has_is_auto_resolved_not_duplicated(db, pair, editor):
    source, target = pair
    company = source.company_id
    for asset in (source, target):
        db.add(Suggestion(company_id=company, rule_key="no_owner", fingerprint=f"no_owner:asset:{asset.id}",
                          entity_type="asset", entity_id=asset.id, status="pending", title="t"))
    db.commit()
    asset_merge.merge(db, source, target, editor)
    rows = db.query(Suggestion).order_by(Suggestion.id).all()
    assert [r.status for r in rows] == ["auto_resolved", "pending"]
    assert {r.entity_id for r in rows} == {target.id}


def test_blank_fields_are_filled_and_set_fields_are_never_overwritten(db, make_asset, editor):
    source = make_asset(name="Dup", serial_number="SN-9", manufacturer="Dell", model="Latitude", department="Sales",
                        notes="from dup", os_name="Windows 11", attributes={"custom": {"colour": "red", "size": "L"}})
    target = make_asset(name="Keeper", manufacturer="Lenovo", model="  ", department="", os_name=None,
                        attributes={"custom": {"colour": "blue"}})
    plan = asset_merge.preview(db, source, target, editor)
    assert {name for name, _l, _v in plan.fills} >= {"serial_number", "model", "department", "notes", "os_name"}
    assert "manufacturer" not in {name for name, _l, _v in plan.fills}
    assert plan.custom_fills == ["size"]
    asset_merge.merge(db, source, target, editor)
    db.expire_all()
    assert (target.manufacturer, target.name) == ("Lenovo", "Keeper")  # set values stay
    assert (target.serial_number, target.model, target.department, target.os_name, target.notes) == (
        "SN-9", "Latitude", "Sales", "Windows 11", "from dup")
    assert target.attributes["custom"] == {"colour": "blue", "size": "L"}
    assert source.manufacturer == "Dell"  # the duplicate keeps its own values


def test_audit_events_are_written_on_both_records(db, pair, editor):
    source, target = pair
    asset_merge.merge(db, source, target, editor)
    events = db.query(AuditEvent).filter(AuditEvent.action == "merge").all()
    by_id = {e.entity_id: e for e in events}
    assert set(by_id) == {source.id, target.id}
    assert source.asset_tag in by_id[target.id].summary and target.asset_tag in by_id[source.id].summary
    assert by_id[source.id].changes["merged_into"] == [None, target.asset_tag]
    assert by_id[source.id].entity_type == by_id[target.id].entity_type == "asset"
    assert by_id[source.id].actor == editor.email


def test_earlier_merges_into_the_source_are_pointed_at_the_survivor(db, make_asset, pair, editor):
    source, target = pair
    earlier = make_asset(name="Earlier")
    asset_merge.merge(db, earlier, source, editor)
    asset_merge.merge(db, source, target, editor)
    db.expire_all()
    assert earlier.merged_into_asset_id == target.id


def test_a_failure_part_way_changes_nothing(db, pair, editor, monkeypatch):
    source, target = pair
    db.add(Comment(asset_id=source.id, body="x"))
    db.commit()

    def boom(*args, **kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr(asset_merge, "_move_suggestions", boom)  # after the tables were moved
    with pytest.raises(RuntimeError):
        asset_merge.merge(db, source, target, editor)
    db.expire_all()
    assert _counts(db, "comments", "asset_id", source.id) == 1 and _counts(db, "comments", "asset_id", target.id) == 0
    assert source.merged_into_asset_id is None and source.lifecycle_stage == "in_use"
    assert db.query(AuditEvent).filter(AuditEvent.action == "merge").count() == 0


# ------------------------------------------------------------------ coverage of the foreign keys

def _assets_foreign_keys() -> set[tuple[str, str]]:
    found = set()
    for table in Base.metadata.tables.values():
        for column in table.columns:
            for fk in column.foreign_keys:
                if fk.column.table.name == "assets" and fk.column.name == "id":
                    found.add((table.name, column.name))
    return found


def test_every_foreign_key_to_assets_is_handled_by_the_merge():
    handled = {(rule.table, rule.column) for rule in asset_merge.all_rules()} | set(asset_merge.SPECIAL)
    missing = _assets_foreign_keys() - handled
    assert not missing, f"asset_merge does not handle these foreign keys to assets.id: {sorted(missing)}"
    assert handled - _assets_foreign_keys() == set(), "a rule names a column that is not a foreign key to assets.id"


def test_after_a_merge_no_row_of_any_table_still_points_at_the_source(db, pair, editor, make_contract):
    source, target = pair
    _populate(db, source, editor)
    asset_merge.merge(db, source, target, editor)
    for table, column in sorted(_assets_foreign_keys()):
        if (table, column) == ("assets", "merged_into_asset_id") or (table, column) in asset_merge.KEPT:
            continue
        assert _counts(db, table, column, source.id) == 0, (table, column)


# ------------------------------------------------------------------ redirects, the page, the API

def test_the_asset_page_and_short_link_of_a_merged_asset_open_the_survivor(app, db, pair, editor):
    source, target = pair
    asset_merge.merge(db, source, target, editor)
    client = _client(app, editor)
    page = client.get(f"/assets/{source.id}")
    assert page.status_code == 303 and page.headers["location"] == f"/assets/{target.id}"
    label = client.get(f"/a/{source.asset_tag}")
    assert label.status_code == 303 and label.headers["location"] == f"/assets/{target.id}"
    assert client.get(f"/a/{source.asset_tag.lower()}").headers["location"] == f"/assets/{target.id}"
    shown = client.get(f"/assets/{target.id}")
    assert shown.status_code == 200 and f"{source.asset_tag} was merged into {target.asset_tag}" in shown.text


def test_a_chain_of_merges_is_followed_a_few_hops_and_a_loop_stops(db, make_asset):
    chain = [make_asset(name=f"A{i}") for i in range(4)]
    for first, second in zip(chain, chain[1:]):
        first.merged_into_asset_id = second.id
    db.commit()
    assert asset_merge.survivor(db, chain[0]).id == chain[3].id
    chain[3].merged_into_asset_id = chain[0].id  # a loop that should never exist
    db.commit()
    assert asset_merge.survivor(db, chain[0]).id in {a.id for a in chain}  # ends, whatever it lands on
    long = [make_asset(name=f"L{i}") for i in range(asset_merge.MAX_HOPS + 3)]
    for first, second in zip(long, long[1:]):
        first.merged_into_asset_id = second.id
    db.commit()
    assert asset_merge.survivor(db, long[0]).id == long[asset_merge.MAX_HOPS].id


def test_a_reader_who_cannot_see_the_survivor_does_not_get_redirected_to_it(app, db, pair, editor):
    source, target = pair
    asset_merge.merge(db, source, target, _user(db, "admin", "boss@example.test"))
    tag = tags.create_tag(db, "Only source", "test")
    db.commit()
    db.add(AssetTag(asset_id=source.id, tag_id=tag.id))
    db.commit()
    paid_rows.set_limits(db, [tag.id], "test", user=editor)
    db.commit()
    client = _client(app, editor)
    response = client.get(f"/assets/{source.id}")
    assert response.status_code == 200 and "merged into another asset" in response.text


def test_the_api_returns_the_merged_record_with_its_merged_into(app, db, pair, editor, admin_client):
    source, target = pair
    asset_merge.merge(db, source, target, editor)
    from app.platform.routes import api

    assert api.asset_json(db.get(Asset, source.id), db)["merged_into"] == target.id
    assert api.asset_json(db.get(Asset, target.id), db)["merged_into"] is None


def test_the_record_page_offers_the_merge_to_editors_only(app, db, pair, editor):
    source, _ = pair
    assert f"/assets/{source.id}/merge" in _client(app, editor).get(f"/assets/{source.id}").text
    assert f"/assets/{source.id}/merge" not in _client(app, _user(db, "viewer")).get(f"/assets/{source.id}").text


def _merge_revision(page, source, target):
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@method='post' and @action=$path]", path=f"/assets/{source.id}/merge"), "merge form")
    into = one(form.xpath(".//input[@name='into_id' and @type='hidden']"), "merge target")
    assert into.get("value") == str(target.id)
    revision = one(form.xpath(".//input[@name='revision' and @type='hidden']"), "merge revision")
    assert re.fullmatch(r"[a-f0-9]+", revision.get("value", ""))
    return revision.get("value")


def _assert_candidates(page, source, target):
    body = one(document_fromstring(page).xpath("//table/tbody"), "candidate assets")
    assert target.asset_tag in [node_text(cell) for cell in body.xpath("./tr/td[1]")]
    assert not any(node_text(cell).endswith(source.asset_tag) for cell in body.iter("td"))


def _assert_comparison(page, source, target):
    doc = document_fromstring(page)
    heading = one([h for h in doc.iter("h2") if node_text(h) == "Compare values"], "comparison heading")
    table = one(heading.xpath("following-sibling::*[1]//table"), "comparison table")
    assert list(map(node_text, table.xpath("./thead/tr/th[@scope='col']"))) == [
        "Field", source.asset_tag, target.asset_tag, "Retained value", "Reason"]
    expected = {
        "Owner": ["Morgan Green", "Sam White", "Sam White", "Conflict. Keep existing"],
        "Serial number": ["SN-1", "Empty", "SN-1", "Fill blank"],
        "Manufacturer": ["Example Works"] * 3 + ["Same value"],
    }
    for label, values in expected.items():
        header = one([h for h in table.xpath("./tbody/tr/th[@scope='row']") if node_text(h) == label], label)
        row = header.getparent()
        assert [cell.tag for cell in row] == ["th", "td", "td", "td", "td"]
        assert list(map(node_text, row.findall("td"))) == values, label
    assert any(node_text(a) == "Cancel" for a in doc.xpath("//a[@href=$url]", url=f"/assets/{source.id}"))


def test_the_merge_page_previews_then_posts_and_a_viewer_is_refused(app, db, pair, editor):
    source, target = pair
    db.add(Comment(asset_id=source.id, body="hello"))
    target.model = None
    source.model = "Latitude"
    first, second = _user(db, "viewer"), _user(db, "viewer")
    first.display_name, second.display_name = "Morgan Green", "Sam White"
    source.owner_id, target.owner_id = first.id, second.id
    source.manufacturer = target.manufacturer = "Example Works"
    target.serial_number = None
    db.commit()
    client = _client(app, editor)
    picked = client.get(f"/assets/{source.id}/merge", params={"into": target.asset_tag})
    assert picked.status_code == 200
    assert "Comments" in picked.text and "Model" in picked.text
    revision = _merge_revision(picked.text, source, target)
    searched = client.get(f"/assets/{source.id}/merge", params={"q": "keeper"})
    _assert_candidates(searched.text, source, target)
    bad = client.get(f"/assets/{source.id}/merge", params={"into": "NOPE-1"})
    assert "No asset with the tag" in bad.text
    refused = _client(app, _user(db, "viewer")).post(f"/assets/{source.id}/merge", data={"into_id": str(target.id)})
    assert refused.status_code in (400, 403)
    no_csrf = client.post(f"/assets/{source.id}/merge", data={"into_id": str(target.id)})
    assert no_csrf.status_code == 403
    _assert_comparison(picked.text, source, target)
    assert client.get(f"/assets/{source.id}").status_code == 200
    db.expire_all()
    assert source.merged_into_asset_id is None and target.serial_number is None
    payload = {"csrf_token": client.csrf_token, "into_id": str(target.id), "revision": revision,
               "reason": "Verified physical label"}
    target.hostname = "newer"
    db.commit()
    stale = client.post(f"/assets/{source.id}/merge", data=payload)
    assert stale.status_code == 409 and "newer" in stale.text
    db.expire_all()
    assert not source.merged_into_asset_id and target.model is None
    payload["revision"] = _merge_revision(stale.text, source, target)
    done = client.post(f"/assets/{source.id}/merge", data=payload)
    assert done.status_code == 303 and done.headers["location"] == f"/assets/{target.id}"
    db.expire_all()
    assert source.merged_into_asset_id == target.id and target.model == "Latitude"
    assert target.owner_id == second.id and target.serial_number == "SN-1" and target.manufacturer == "Example Works"


def test_the_merge_page_refuses_a_survivor_from_another_company(app, db, pair, editor):
    source, target = pair
    other = Company(name="Other", name_key="other")
    db.add(other)
    db.commit()
    target.company_id = other.id
    db.commit()
    client = _client(app, editor)
    page = client.get(f"/assets/{source.id}/merge", params={"into": target.asset_tag})
    assert "same company" in page.text and "name=\"into_id\"" not in page.text
    assert not document_fromstring(page.text).xpath("//*[@name='into_id']")
    posted = client.post(f"/assets/{source.id}/merge", data={"csrf_token": client.csrf_token, "into_id": str(target.id)})
    assert posted.status_code == 400
    db.expire_all()
    assert source.merged_into_asset_id is None


# ------------------------------------------------------------------ "Matched on"

class _Fake(Connector):
    kind = "intune"
    provides_software = False

    def __init__(self, devices):
        super().__init__({}, {"client_secret": "x"}, client=object())
        self.devices = list(devices)

    def test(self) -> str:
        return "ok"

    def fetch_devices(self):
        yield from self.devices


def _sync(db, integration, *devices):
    reconcile.run_sync(db, integration, _Fake(devices), f"connector:{integration.kind}")
    db.commit()


@pytest.fixture()
def integration(db):
    row = Integration(kind="intune", enabled=True, settings={})
    db.add(row)
    db.commit()
    return row


def _matched(db, external_id):
    return db.query(SourceRecord).filter(SourceRecord.external_id == external_id).one().matched_on


def test_a_new_asset_is_linked_by_the_devices_own_id(db, integration):
    _sync(db, integration, DiscoveredDevice(source="intune", external_id="new-1", hostname="lt-new"))
    assert _matched(db, "new-1") == "external_id"


@pytest.mark.parametrize("key,asset_fields,device", [
    ("entra_id", {"entra_device_id": "11111111-aaaa"}, {"entra_device_id": "11111111-AAAA"}),
    ("serial", {"serial_number": "SER-12345"}, {"serial_number": "ser-12345"}),
    ("mac", {"mac_addresses": ["aa:bb:cc:dd:ee:01"]}, {"mac_addresses": ["aa:bb:cc:dd:ee:01"]}),
    ("hostname", {"hostname": "lt-match"}, {"hostname": "lt-match.corp.local"}),
])
def test_a_matched_record_says_which_key_linked_it(db, integration, make_asset, key, asset_fields, device):
    existing = make_asset(name="Existing", **asset_fields)
    _sync(db, integration, DiscoveredDevice(source="intune", external_id=f"dev-{key}", **device))
    record = db.query(SourceRecord).filter(SourceRecord.external_id == f"dev-{key}").one()
    assert record.asset_id == existing.id and record.matched_on == key


def test_a_record_found_by_its_own_id_keeps_what_linked_it_first(db, integration, make_asset):
    make_asset(name="Existing", serial_number="SER-777")
    device = DiscoveredDevice(source="intune", external_id="dev-keep", serial_number="SER-777")
    _sync(db, integration, device)
    assert _matched(db, "dev-keep") == "serial"
    _sync(db, integration, device)  # the second run finds its own record
    assert _matched(db, "dev-keep") == "serial"


def test_an_older_record_has_no_matched_on_and_the_discovery_tab_shows_nothing(app, db, make_asset, editor):
    asset = make_asset(name="Old")
    db.add(SourceRecord(source="intune", external_id="old-1", asset_id=asset.id))
    db.commit()
    client = _client(app, editor)
    assert "Matched on" not in client.get(f"/assets/{asset.id}?tab=discovery").text


def test_the_discovery_tab_shows_a_plain_label_for_each_key(app, db, make_asset, editor):
    from app import constants

    asset = make_asset(name="New")
    for key in constants.MATCHED_ON_LABELS:
        db.add(SourceRecord(source="intune", external_id=f"rec-{key}", asset_id=asset.id, matched_on=key))
    db.commit()
    page = _client(app, editor).get(f"/assets/{asset.id}?tab=discovery").text
    labels = [node_text(one(term.xpath("following-sibling::*[1][self::dd]"), "matching key"))
              for term in document_fromstring(page).iter("dt") if node_text(term) == "Matched on"]
    for label in ("External ID", "Entra ID", "Serial number", "MAC address", "Host name"):
        assert label in labels


def test_a_merged_away_asset_is_never_matched_again(db, integration, make_asset, editor):
    source = make_asset(name="Dup", serial_number="SER-GONE")
    target = make_asset(name="Keeper", serial_number="SER-KEPT")  # so the duplicate's serial is not copied across
    asset_merge.merge(db, source, target, editor)
    _sync(db, integration, DiscoveredDevice(source="intune", external_id="dev-after", serial_number="SER-GONE"))
    record = db.query(SourceRecord).filter(SourceRecord.external_id == "dev-after").one()
    assert record.asset_id not in (source.id, None)


# ------------------------------------------------------------------ after 3.19.1: loans and disposal batches
def _loan(db, asset, holder, admin):
    from app.collaboration.services import checkouts

    checkouts.check_out(db, asset, holder, admin, {})
    db.commit()


def _people(db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    holder, other = _user(db, "viewer"), _user(db, "viewer")
    holder.company_id = other.company_id = admin.company_id
    db.commit()
    return admin, holder, other


@pytest.mark.parametrize("stage", ["retired", "disposed", "lost_stolen"])
def test_a_merge_cannot_move_a_loan_onto_an_inactive_survivor(db, make_asset, stage):
    admin, holder, _other = _people(db)
    dup, keep = make_asset(name="Dup"), make_asset(name="Keeper", lifecycle_stage=stage)
    _loan(db, dup, holder, admin)
    with pytest.raises(asset_merge.MergeError, match="Record the return first"):
        asset_merge.merge(db, dup, keep, admin)
    db.rollback()
    assert dup.merged_into_asset_id is None and keep.assigned_user_id is None


def test_a_merge_cannot_move_a_loan_onto_a_survivor_assigned_to_someone_else(db, make_asset):
    admin, holder, other = _people(db)
    dup, keep = make_asset(name="Dup"), make_asset(name="Keeper", assigned_user_id=other.id)
    _loan(db, dup, holder, admin)
    with pytest.raises(asset_merge.MergeError, match="assigned to someone else"):
        asset_merge.merge(db, dup, keep, admin)
    db.rollback()
    keep.assigned_user_id = holder.id  # the same person: the loan may move
    db.commit()
    asset_merge.merge(db, dup, keep, admin)
    assert db.query(AssetCheckout).filter_by(asset_id=keep.id, returned_at=None).count() == 1


def test_a_merge_takes_the_duplicate_out_of_its_batch_and_not_the_survivor(db, make_asset):
    from app.register.services import disposal

    admin, _holder, _other = _people(db)
    batch = disposal.create_batch(db, "x", "B-merge", company_id=admin.company_id)
    dup, keep, going = make_asset(name="Dup"), make_asset(name="Keeper"), make_asset(name="Going")
    disposal.add_assets(db, "x", batch, [dup, going])
    db.commit()
    asset_merge.merge(db, dup, keep, admin)
    db.refresh(dup)
    db.refresh(keep)
    assert (dup.lifecycle_stage, dup.disposal_batch_id) == ("retired", None)
    assert (keep.lifecycle_stage, keep.disposal_batch_id) == ("in_use", None)
