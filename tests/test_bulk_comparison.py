"""Bulk asset changes keep to the assets the list showed (3.19.1, #850; docs/FILTER-BUILDER-SPEC.md).

The estate is fixed at one comparison time with a seven-day Defender period. The clock then moves on, and each bulk
path must still work on the assets seen at that time, with that period, and not on today's answer."""
from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlencode

import pytest
from lxml.html import document_fromstring

from app.collaboration.services import selection, service_desk
from app.models import Asset, AssetTag, DisposalBatch, Integration, SourceRecord, Tag, User
from app.register.services import asset_filters, disposal
from app.reporting.services import coverage_dates
from tests import paid_rows

THEN = datetime(2026, 6, 14, 12, 0)
STAMP = "2026-06-14T12:00:00Z"
CLOCK = [("comparison_at", STAMP)]
SEEN, MISSING = [("seen_by", "defender")], [("not_seen_by", "defender")]


@pytest.fixture
def estate(db, make_asset):
    """Reported 6 days before the comparison (inside the period) and 8 days before it (outside)."""
    db.add(Integration(kind="defender", enabled=True, settings={"seen_within_days": "7"}))
    found = {}
    for name, days in (("inside", 6), ("outside", 8)):
        found[name] = make_asset(name=name)
        when = THEN - timedelta(days=days)
        db.add(SourceRecord(source="defender", external_id=name, asset_id=found[name].id, synced_at=when, last_seen=when))
    found["never"] = make_asset(name="never")
    db.add(Tag(name="Field", name_key="field"))
    db.commit()
    return found


@pytest.fixture
def admin(db):
    return db.query(User).filter_by(email="admin@example.test").one()


def _bulk_query(client, pairs):
    page = document_fromstring(client.get("/assets?" + urlencode(pairs)).text)
    values = set(page.xpath("//form[@id='bulk-form']//input[@name='query']/@value"))
    assert len(values) == 1, values
    return values.pop()


def _all(estate):
    return [str(asset.id) for asset in estate.values()]


def test_the_lists_bulk_bar_always_carries_the_time_it_was_measured_at(admin_client, estate):
    assert parse_qs(_bulk_query(admin_client, SEEN + CLOCK)) == {"seen_by": ["defender"], "comparison_at": [STAMP]}
    fresh = parse_qs(_bulk_query(admin_client, MISSING))["comparison_at"]  # a list opened with no time pins its own
    assert len(fresh) == 1 and coverage_dates.parse(fresh[0]) is not None
    assert "comparison_at" not in _bulk_query(admin_client, [("q", "side")])


@pytest.mark.parametrize("pairs, names", [(SEEN, {"inside"}), (MISSING, {"outside", "never"})])
def test_every_bulk_path_works_on_the_assets_the_list_showed(admin_client, db, estate, admin, pairs, names):
    page = admin_client.get("/assets?" + urlencode(pairs + CLOCK)).text
    assert {name for name in estate if f"Select {estate[name].asset_tag} {name}" in page} == names
    raw = _bulk_query(admin_client, pairs + CLOCK)
    wanted = {estate[name].id for name in names}
    assert set(selection.matching_ids(db, admin, "asset", raw)) == wanted
    assert {a.id for a in selection.selected_assets(db, admin, [], raw, True, lock=False)} == wanted
    # ticked: ids outside the list's matches are left out, even when they are posted
    assert {a.id for a in selection.selected_assets(db, admin, _all(estate), raw, False, lock=False)} == wanted
    kept = selection.still_matching(db, admin, service_desk.reload(db, admin, "asset", _all(estate)), raw)
    assert {a.id for a in kept.records} == wanted and kept.dropped == len(estate) - len(wanted)


@pytest.mark.parametrize("mode", ["ticked", "all"])
def test_a_stage_change_and_a_batch_touch_only_the_matches(admin_client, db, estate, admin, mode):
    raw = _bulk_query(admin_client, SEEN + CLOCK)
    chosen = {"all_matching": "1"} if mode == "all" else {"ids": _all(estate)}
    data = {"csrf_token": admin_client.csrf_token, "query": raw, **chosen}
    done = admin_client.post("/bulk/stage", data={**data, "bulk_stage": "in_stock"})
    assert done.status_code == 303 and STAMP.replace(":", "%3A") in done.headers["location"]
    message = admin_client.get(done.headers["location"]).text
    assert "Moved 1 asset to In stock." in message and ("2 unavailable and left out." in message) == (mode == "ticked")
    db.expire_all()
    assert {name: asset.lifecycle_stage for name, asset in estate.items()} == {
        "inside": "in_stock", "outside": "in_use", "never": "in_use"}
    batch = disposal.create_batch(db, admin.email, "B-1", admin.company_id)
    db.commit()
    assert admin_client.post("/bulk/disposal-batch", data={**data, "batch_id": str(batch.id)}).status_code == 303
    assert [a.name for a in db.query(Asset).filter(Asset.disposal_batch_id == batch.id)] == ["inside"]


@pytest.mark.parametrize("mode", ["ticked", "all"])
def test_a_tag_is_previewed_and_confirmed_on_the_matches_only(admin_client, db, estate, mode):
    raw = _bulk_query(admin_client, SEEN + CLOCK)
    chosen = {"all_matching": "1"} if mode == "all" else {"ids": _all(estate)}
    tag = db.query(Tag).one()
    page = admin_client.post("/bulk/tags?op=add", data={"csrf_token": admin_client.csrf_token, "kind": "asset",
                                                        "query": raw, "tag": str(tag.id), **chosen})
    assert page.status_code == 200
    form = [f for f in document_fromstring(page.text).forms if "/bulk/tags" in f.get("action", "")][0]
    assert dict(form.form_values())["query"] == raw  # the confirmation carries the same time
    fields: dict[str, list[str]] = {}
    for key, value in form.form_values():
        fields.setdefault(key, []).append(value)
    assert admin_client.post(form.get("action"), data=fields).status_code == 303
    assert [row.asset_id for row in db.query(AssetTag)] == [estate["inside"].id]


@pytest.mark.parametrize("clock", [[], [("comparison_at", "")], [("comparison_at", "yesterday")],
                                   [("comparison_at", "9999-01-01T00:00:00Z")], CLOCK * 2])
def test_a_tool_filter_with_no_usable_time_changes_nothing(admin_client, db, estate, admin, clock):
    raw = urlencode(SEEN + clock)
    for call in (lambda: selection.matching_ids(db, admin, "asset", raw),
                 lambda: selection.selected_assets(db, admin, _all(estate), raw, False, lock=False),
                 lambda: selection.still_matching(db, admin, service_desk.Selection("asset"), raw)):
        with pytest.raises(service_desk.SendError, match="Open the list again"):
            call()
    for extra in ({"all_matching": "1"}, {"ids": _all(estate)}):
        admin_client.post("/bulk/stage", data={"csrf_token": admin_client.csrf_token, "query": raw,
                                               "bulk_stage": "in_stock", **extra})
    db.expire_all()
    assert {asset.lifecycle_stage for asset in estate.values()} == {"in_use"}
    assert db.query(DisposalBatch).count() == 0


def test_a_filter_with_no_tool_needs_no_time(db, estate, admin):
    assert len(selection.matching_ids(db, admin, "asset", "")) == 3
    assert [a.name for a in selection.selected_assets(db, admin, _all(estate), "q=inside", False, lock=False)] == [
        "inside"]


def test_the_selection_uses_the_persons_own_company_settings(db, estate, admin):
    """Another company's longer period must not widen the match."""
    from app.platform.services import companies

    other = paid_rows.create_company(db, "Northwind Ltd", "test")
    db.add(Integration(kind="defender", enabled=True, name="Defender 2", name_key="defender 2", company_id=other.id,
                       settings={"seen_within_days": "30"}))
    db.commit()
    raw = urlencode(SEEN + CLOCK)
    assert selection.matching_ids(db, admin, "asset", raw) == [estate["inside"].id]
    flt = selection._asset_filter(db, admin, raw)
    assert (flt.tools.company_id, flt.tools.compared_at) == (admin.company_id, THEN)
    assert isinstance(flt, asset_filters.AssetFilter)
