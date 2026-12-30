"""Foundation of suggestions, QR labels and stock-takes (docs/RECS-LABELS-SPEC.md): the checks, dismissals and who
sees what; the short link, presets and the PDF; the stock-take lifecycle, what is seen and the three lists."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.models import (AuditEvent, CustomRole, Location, Notification, StockTakeItem, SuggestionDismissal, User,
                        utcnow)
from app.register.services import labels, stocktake, tags
from app.platform.services import permissions
from app.collaboration.services import suggestions
from tests.test_confirmation_foundation import ACTOR, _user
from tests.test_licences_pages import _connect, _holder, _product
from tests import paid_rows

TODAY = date(2026, 12, 5)
NOW = datetime(2026, 12, 5, 12, 0)
BASE = "https://assets.example.org"


def _custom(db, name, grants):
    role = CustomRole(name=name, name_key=name.lower(), permissions=permissions.to_json(permissions.clean(grants)))
    db.add(role)
    db.commit()
    user = User(email=f"{name.lower().replace(' ', '.')}@example.test", display_name=name, role="custom",
                custom_role_id=role.id, is_active=True)
    db.add(user)
    db.commit()
    return user


@pytest.fixture()
def people(db):
    return {"admin": _user(db, "boss@example.test", "admin"), "editor": _user(db, "ed@example.test", "editor"),
            "viewer": _user(db, "vi@example.test", "viewer"), "staff": _user(db, "st@example.test", "staff")}


def _checks(found):
    return {(s.check, s.record_id) for s in found}


# --------------------------------------------------------------------------- the checks (call 1)

def test_each_asset_check_finds_what_it_should_and_nothing_else(db, make_asset, people):
    soon = make_asset(name="Warranty soon", warranty_end=TODAY + timedelta(days=30))
    late = make_asset(name="Warranty far", warranty_end=TODAY + timedelta(days=200))
    ended = make_asset(name="Warranty ended", warranty_end=TODAY - timedelta(days=10))
    long_gone = make_asset(name="Warranty long gone", warranty_end=TODAY - timedelta(days=90))
    soft = make_asset(name="Software", category="software", warranty_end=TODAY + timedelta(days=5))
    retired = make_asset(name="Retired", warranty_end=TODAY + timedelta(days=5), lifecycle_stage="retired")
    unseen = make_asset(name="Unseen", last_seen=NOW - timedelta(days=45))
    seen = make_asset(name="Seen", last_seen=NOW - timedelta(days=3))
    never = make_asset(name="Never listed")
    eos = make_asset(name="Support ending", category="software", support_end=TODAY + timedelta(days=100))
    eol = make_asset(name="End of life", end_of_life=TODAY - timedelta(days=1))
    found = _checks(suggestions.compute(db, people["admin"], TODAY, NOW))
    assert ("warranty", soon.id) in found and ("warranty", ended.id) in found
    assert not {("warranty", late.id), ("warranty", long_gone.id), ("warranty", soft.id),
                ("warranty", retired.id)} & found
    assert ("unseen", unseen.id) in found and ("unseen", seen.id) not in found and ("unseen", never.id) not in found
    assert ("end_of_support", eos.id) in found and ("end_of_support", eol.id) in found


def test_a_leaver_still_holding_an_asset_is_suggested_once_with_who_and_why(db, make_asset, people):
    gone = _user(db, "gone@example.test", "viewer")
    gone.is_active = False
    db.commit()
    asset = make_asset(name="Leaver laptop", owner_id=gone.id, assigned_user_id=gone.id)
    found = [s for s in suggestions.compute(db, people["admin"], TODAY, NOW) if s.check == "leaver"]
    assert [s.record_id for s in found] == [asset.id]
    assert "Gone has left" in found[0].why and "owner" in found[0].why.lower()
    assert found[0].step == "Recover the device." and found[0].template == "leaver"


def test_licences_are_no_longer_suggested_even_with_counts_and_renewals_left_from_before_3_6_0(db, people):
    """#418: the "Unused licences before renewal" check went with the counts and renewal dates it read."""
    _connect(db)
    product = _product(db, "sku-1", "SPE_E3", "Microsoft 365 E3")
    _holder(db, product, "oid-1", "Off", "off@example.test", account_enabled=False)
    assert "licence" not in suggestions.CHECKS
    assert [s for s in suggestions.compute(db, people["admin"], TODAY, NOW) if s.kind != "asset"] == []
    assert "licence_unused" not in suggestions.thresholds(db) and "licence" not in suggestions.thresholds(db)


def test_the_most_urgent_come_first(db, make_asset, people):
    later = make_asset(name="Later", warranty_end=TODAY + timedelta(days=60))
    past = make_asset(name="Past", end_of_life=TODAY - timedelta(days=5))
    sooner = make_asset(name="Sooner", warranty_end=TODAY + timedelta(days=10))
    order = [s.record_id for s in suggestions.compute(db, people["admin"], TODAY, NOW)]
    assert order.index(past.id) < order.index(sooner.id) < order.index(later.id)


def test_thresholds_change_what_shows_and_are_checked(db, make_asset, people):
    asset = make_asset(name="Ninety five days", warranty_end=TODAY + timedelta(days=95))
    assert ("warranty", asset.id) not in _checks(suggestions.compute(db, people["admin"], TODAY, NOW))
    form = {k: str(v) for k, v in suggestions.thresholds(db).items()} | {"warranty": "120"}
    assert suggestions.save_thresholds(db, form, ACTOR) == {}
    db.commit()
    assert ("warranty", asset.id) in _checks(suggestions.compute(db, people["admin"], TODAY, NOW))
    bad = suggestions.save_thresholds(db, form | {"warranty": "2", "unseen": "x"}, ACTOR)
    assert set(bad) == {"warranty", "unseen"}
    assert suggestions.thresholds(db)["warranty"] == 120


# --------------------------------------------------------------------------- access (call 5)

def test_staff_see_none_viewers_see_assets_and_tag_limits_apply(db, make_asset, people):
    _connect(db)
    _product(db, "sku-1", "SPE_E3", "E3")
    inside = make_asset(name="Inside", warranty_end=TODAY + timedelta(days=5))
    outside = make_asset(name="Outside", warranty_end=TODAY + timedelta(days=5))
    assert suggestions.compute(db, people["staff"], TODAY, NOW) == []
    viewer = {s.kind for s in suggestions.compute(db, people["viewer"], TODAY, NOW)}
    assert viewer == {"asset"}
    # 3.6.0 (#418): no check makes a licence suggestion any more, but the rule stays for the kind until its
    # column goes: licences are for Editors and up.
    assert suggestions.can_view(db, people["viewer"], "asset")
    assert not suggestions.can_view(db, people["viewer"], "licence_product")
    assert suggestions.can_view(db, people["editor"], "licence_product")
    tag = tags.create_tag(db, "North", ACTOR)
    db.commit()
    tags.apply_form_tags(db, inside, "North")
    db.commit()
    limited = _user(db, "lim@example.test", "editor")
    paid_rows.set_limits(db, [tag.id], ACTOR, user=limited)
    db.commit()
    seen = {s.record_id for s in suggestions.compute(db, limited, TODAY, NOW) if s.kind == "asset"}
    assert inside.id in seen and outside.id not in seen
    # Nor does a tag limit let them bring back the dismissal of an asset they cannot see —
    # and with access.install(db, limited) active, restoring a visible asset's dismissal must not crash on detached row.
    from app.platform.services import access

    rows = {a.id: suggestions.dismiss(db, people["editor"], "warranty", "asset", a.id, "Ordered", "change", TODAY).id
            for a in (inside, outside)}
    db.commit()
    limited_id = limited.id
    db.expunge_all()
    limited = db.get(User, limited_id)
    access.install(db, limited)
    with pytest.raises(suggestions.SuggestionError, match="does not exist"):
        suggestions.restore(db, limited, rows[outside.id])
    suggestions.restore(db, limited, rows[inside.id])
    db.commit()
    assert db.get(SuggestionDismissal, rows[inside.id]) is None


def test_the_page_and_the_weekly_digest_keep_to_the_readers_company(db, make_asset, people):
    from app.platform.services import companies

    other = paid_rows.create_company(db, "Northwind Ltd", "test")
    db.commit()
    due = {"warranty_end": TODAY + timedelta(days=5)}
    ours, theirs = make_asset(name="Ours", **due), make_asset(name="Theirs", company_id=other.id, **due)
    # The digest works out every company's list once and narrows it for each person.
    everyones = suggestions._all(db, TODAY, NOW, suggestions.thresholds(db), None)
    assert {ours.id, theirs.id} <= {s.record_id for s in everyones}
    for base in (None, everyones):
        assert {s.record_id for s in suggestions.compute(db, people["editor"], TODAY, NOW, _base=base)} == {ours.id}


# --------------------------------------------------------------------------- dismissing (call 3)

def test_a_long_list_finds_the_same_dismissals(db, make_asset, people, monkeypatch):
    rows = [make_asset(name=f"Many {n}", warranty_end=TODAY + timedelta(days=20)) for n in range(3)]
    suggestions.dismiss(db, people["editor"], "warranty", "asset", rows[1].id, "Ordered", "change", TODAY)
    db.commit()

    def split():
        return [_checks(suggestions.compute(db, people["admin"], TODAY, NOW, dismissed=d)) for d in (False, True)]

    short = split()
    monkeypatch.setattr(suggestions, "MANY_ASSETS", 1)
    assert split() == short and short[1] == {("warranty", rows[1].id)}


def test_dismiss_until_something_changes_comes_back_when_the_facts_change(db, make_asset, people):
    asset = make_asset(name="Dismiss me", warranty_end=TODAY + timedelta(days=20))
    suggestions.dismiss(db, people["editor"], "warranty", "asset", asset.id, "Replacement ordered", "change", TODAY)
    db.commit()
    assert ("warranty", asset.id) not in _checks(suggestions.compute(db, people["admin"], TODAY, NOW))
    assert ("warranty", asset.id) in _checks(suggestions.compute(db, people["admin"], TODAY, NOW, dismissed=True))
    assert db.query(AuditEvent).filter(AuditEvent.entity_type == "asset", AuditEvent.entity_id == asset.id,
                                       AuditEvent.summary.like("Dismissed the suggestion%")).count() == 1
    asset.warranty_end = TODAY + timedelta(days=25)
    db.commit()
    assert ("warranty", asset.id) in _checks(suggestions.compute(db, people["admin"], TODAY, NOW))


def test_a_snooze_ends_on_its_date_and_restore_brings_it_back(db, make_asset, people):
    asset = make_asset(name="Snooze me", last_seen=NOW - timedelta(days=60))
    row = suggestions.dismiss(db, people["editor"], "unseen", "asset", asset.id, "Away for repair", "30", TODAY)
    db.commit()
    assert row.until == TODAY + timedelta(days=30)
    assert ("unseen", asset.id) not in _checks(suggestions.compute(db, people["admin"], TODAY + timedelta(days=29), NOW))
    assert ("unseen", asset.id) in _checks(suggestions.compute(db, people["admin"], TODAY + timedelta(days=30), NOW))
    suggestions.restore(db, people["editor"], row.id)
    db.commit()
    assert db.query(SuggestionDismissal).count() == 0


@pytest.mark.parametrize("reason,mode,words", [("", "change", "Say why"), ("x" * 301, "change", "at most"),
                                               ("Line\nbreak", "change", "one line"), ("Fine", "7", "Choose")])
def test_a_dismissal_needs_a_one_line_reason_and_a_known_mode(db, make_asset, people, reason, mode, words):
    asset = make_asset(name="Refuse me", warranty_end=TODAY + timedelta(days=20))
    with pytest.raises(suggestions.SuggestionError, match=words):
        suggestions.dismiss(db, people["editor"], "warranty", "asset", asset.id, reason, mode, TODAY)


def test_viewers_cannot_dismiss_and_nobody_dismisses_what_they_cannot_see(db, make_asset, people):
    asset = make_asset(name="Not yours", warranty_end=TODAY + timedelta(days=20))
    with pytest.raises(suggestions.SuggestionError, match="cannot dismiss"):
        suggestions.dismiss(db, people["viewer"], "warranty", "asset", asset.id, "No", "change", TODAY)
    with pytest.raises(suggestions.SuggestionError, match="no longer current"):
        suggestions.dismiss(db, people["editor"], "unseen", "asset", asset.id, "No", "change", TODAY)
    tag = tags.create_tag(db, "Elsewhere", ACTOR)
    db.commit()
    limited = _user(db, "lim2@example.test", "editor")
    paid_rows.set_limits(db, [tag.id], ACTOR, user=limited)
    db.commit()
    with pytest.raises(suggestions.SuggestionError, match="no longer current"):
        suggestions.dismiss(db, limited, "warranty", "asset", asset.id, "No", "change", TODAY)


def test_the_weekly_digest_tells_only_people_with_suggestions(db, make_asset, people):
    make_asset(name="Weekly", warranty_end=TODAY + timedelta(days=20))
    tag = tags.create_tag(db, "Nothing here", ACTOR)
    db.commit()
    limited = _user(db, "nothing@example.test", "editor")  # limited to a tag no asset carries: nothing to see
    paid_rows.set_limits(db, [tag.id], ACTOR, user=limited)
    db.commit()
    made = suggestions.weekly(db, TODAY, NOW)
    db.commit()
    told = {n.user_id for n in db.query(Notification).filter_by(kind="suggestions")}
    assert made == len(told) and people["staff"].id not in told and limited.id not in told
    assert {people["admin"].id, people["editor"].id, people["viewer"].id} <= told


def test_narrow_gives_what_compute_gives_with_the_same_filters(db, make_asset, people):
    make_asset(name="Narrow one", warranty_end=TODAY + timedelta(days=20))
    make_asset(name="Narrow two", warranty_end=TODAY + timedelta(days=25))
    admin = people["admin"]
    everything = suggestions.compute(db, admin, TODAY, NOW)
    assert everything
    for check in ("warranty", "leaver", None):
        assert suggestions.narrow(everything, check) == suggestions.compute(db, admin, TODAY, NOW, check=check)
    owner = next((s.owner_id for s in everything if s.owner_id), None)
    assert suggestions.narrow(everything, None, owner) == suggestions.compute(db, admin, TODAY, NOW, owner_id=owner)


def test_the_weekly_digest_works_the_estate_wide_checks_out_once(db, make_asset, people, monkeypatch):
    make_asset(name="Weekly once", warranty_end=TODAY + timedelta(days=20))
    calls = []
    real = suggestions._all
    monkeypatch.setattr(suggestions, "_all", lambda *a, **k: calls.append(1) or real(*a, **k))
    suggestions.weekly(db, TODAY, NOW)
    assert len(calls) == 1


# --------------------------------------------------------------------------- labels (calls 8 to 12)

def test_the_short_link_and_the_presets_fit_their_sheets():
    assert labels.short_url(BASE + "/", "HW-000123") == BASE + "/a/HW-000123"
    assert labels.short_url(BASE, "A B/1") == BASE + "/a/A%20B%2F1"
    l7160 = labels.PRESETS["avery_l7160"]
    assert (l7160.left, l7160.top, l7160.per_page) == (7.21, 15.15, 21)  # the published template measurements
    for preset in labels.PRESETS.values():
        width = preset.left * 2 + preset.cols * preset.label_w + (preset.cols - 1) * preset.gap_x
        assert abs(width - preset.page_w) < 0.05 and preset.top >= 0


def test_the_sheet_escapes_text_starts_where_asked_and_makes_a_pdf(db, make_asset):
    a = make_asset(name="<script>x</script>", serial_number="SN&1")
    found = labels.labels_for([a], labels.PRESETS["avery_l7160"], ["name", "serial", "organisation"], BASE, "Org")
    html = labels.sheet_html(found, labels.PRESETS["avery_l7160"], start=5)
    assert "<script>x" not in html and "&lt;script&gt;x&lt;/script&gt;" in html and "SN&amp;1" in html
    assert 'style="left:73.25mm;top:53.25mm"' in html  # position 5: second row, second column
    assert html.count('class="label"') == 1 and "<svg" in html
    assert labels.pdf(found, labels.PRESETS["avery_l7160"], 1)[:5] == b"%PDF-"
    small = labels.labels_for([a], labels.PRESETS["avery_l7651"], ["name"], BASE, "Org")
    assert small[0].lines == []  # only the QR code and the tag fit


def test_the_label_preference_is_remembered_and_cleaned(db, people):
    assert labels.preference(db, people["viewer"]) == (labels.DEFAULT_PRESET, labels.DEFAULT_FIELDS)
    labels.save_preference(db, people["viewer"], "dymo_99012", ["serial", "nonsense", "name"])
    db.commit()
    assert labels.preference(db, people["viewer"]) == ("dymo_99012", ["name", "serial"])
    labels.save_preference(db, people["viewer"], "unknown", ["name"])
    assert labels.preference(db, people["viewer"])[0] == "dymo_99012"


# --------------------------------------------------------------------------- stock-takes (calls 13 to 19)

@pytest.fixture()
def site(db, make_asset):
    here = Location(name="Head office")
    there = Location(name="Warehouse")
    db.add_all([here, there])
    db.commit()
    assets = {"a": make_asset(name="Here A", location_id=here.id), "b": make_asset(name="Here B", location_id=here.id),
              "c": make_asset(name="There C", location_id=there.id),
              "gone": make_asset(name="Retired here", location_id=here.id, lifecycle_stage="retired")}
    return here, there, assets


def test_who_may_run_read_and_act(db, people):
    runner = _custom(db, "Counter", {"areas": {"assets": "view"}, "actions": ["run_stock_takes"]})
    reader = _custom(db, "Looker", {"areas": {"assets": "view"}})
    assert stocktake.can_run(db, people["editor"]) and not stocktake.can_run(db, people["viewer"])
    assert stocktake.can_run(db, runner) and not stocktake.can_run(db, reader)
    assert not stocktake.can_act(db, runner) and stocktake.can_act(db, people["editor"])
    assert stocktake.can_read(db, people["viewer"]) and not stocktake.can_read(db, people["staff"])
    with pytest.raises(stocktake.StockTakeError):
        stocktake.start(db, people["viewer"], None)


def test_scans_count_only_this_registers_links_and_typed_tags_work(db, site, people):
    here, _there, assets = site
    st = stocktake.start(db, people["editor"], here.id)
    a, new = stocktake.record_seen(db, people["editor"], st, labels.short_url(BASE, assets["a"].asset_tag), BASE)
    assert a.id == assets["a"].id and new
    assert stocktake.record_seen(db, people["editor"], st, assets["a"].asset_tag.lower(), BASE) == (a, False)
    for raw in ("https://evil.example/a/" + assets["b"].asset_tag, BASE + "/assets/1", "javascript:alert(1)"):
        with pytest.raises(stocktake.StockTakeError):
            stocktake.record_seen(db, people["editor"], st, raw, BASE)
    with pytest.raises(stocktake.StockTakeError, match="No asset"):
        stocktake.record_seen(db, people["editor"], st, "HW-999999", BASE)
    items = db.query(StockTakeItem).filter_by(stock_take_id=st.id).all()
    assert [(i.asset_tag, i.how) for i in items] == [(assets["a"].asset_tag, "scan")]


def test_pause_finish_and_the_three_lists(db, site, people):
    here, _there, assets = site
    st = stocktake.start(db, people["editor"], here.id)
    stocktake.record_seen(db, people["editor"], st, assets["a"].asset_tag, BASE)
    stocktake.record_seen(db, people["editor"], st, assets["c"].asset_tag, BASE)
    stocktake.pause(db, people["editor"], st)
    with pytest.raises(stocktake.StockTakeError, match="Resume"):
        stocktake.record_seen(db, people["editor"], st, assets["b"].asset_tag, BASE)
    stocktake.resume(db, people["editor"], st)
    res = stocktake.results(db, st)
    assert [x.id for x in res.found] == [assets["a"].id] and [x.id for x in res.wrong_place] == [assets["c"].id]
    assert [x.id for x in res.missing] == [assets["b"].id]  # the retired one is not expected
    with pytest.raises(stocktake.StockTakeError, match="Finish"):
        stocktake.mark_missing(db, people["editor"], st, [assets["b"].id])
    stocktake.finish(db, people["editor"], st)
    db.commit()
    history = db.query(AuditEvent).filter(AuditEvent.entity_type == "asset", AuditEvent.entity_id == assets["a"].id,
                                          AuditEvent.summary.like("Seen in stock-take%")).count()
    assert history == 1
    assert stocktake.mark_missing(db, people["editor"], st, [assets["b"].id, assets["a"].id]) == 1
    assert stocktake.move_here(db, people["editor"], st, [assets["c"].id, assets["b"].id]) == 1
    db.commit()
    assert assets["b"].missing_since is not None and assets["b"].missing_stock_take_id == st.id
    assert assets["c"].location_id == here.id
    with pytest.raises(stocktake.StockTakeError, match="finished"):
        stocktake.record_seen(db, people["editor"], st, assets["b"].asset_tag, BASE)


def test_being_seen_in_a_later_stock_take_clears_the_missing_mark(db, site, people):
    here, _there, assets = site
    first = stocktake.start(db, people["editor"], here.id)
    stocktake.finish(db, people["editor"], first)
    stocktake.mark_missing(db, people["editor"], first, [assets["a"].id])
    second = stocktake.start(db, people["editor"], None)
    stocktake.record_seen(db, people["editor"], second, assets["a"].asset_tag, BASE)
    assert stocktake.results(db, second).found[0].id == assets["a"].id  # anywhere: everything seen is found
    stocktake.finish(db, people["editor"], second)
    db.commit()
    assert assets["a"].missing_since is None


def test_a_limited_runner_cannot_record_an_asset_outside_their_tags(app, db, site, people):
    from app.platform.services import access

    here, _there, assets = site
    tag = tags.create_tag(db, "Only", ACTOR)
    db.commit()
    limited = _user(db, "lim3@example.test", "editor")
    paid_rows.set_limits(db, [tag.id], ACTOR, user=limited)
    db.commit()
    st = stocktake.start(db, limited, here.id)
    access.install(db, limited)
    try:
        with pytest.raises(stocktake.StockTakeError, match="No asset"):
            stocktake.record_seen(db, limited, st, assets["a"].asset_tag, BASE)
    finally:
        access.install(db, None)


def test_the_csv_has_the_three_lists(db, site, people):
    here, _there, assets = site
    st = stocktake.start(db, people["editor"], here.id)
    stocktake.record_seen(db, people["editor"], st, assets["c"].asset_tag, BASE)
    rows = stocktake.csv_rows(st, stocktake.results(db, st))
    assert rows[0][0] == "Result" and {r[0] for r in rows[1:]} == {"Wrong place", "Missing"}
    assert utcnow()  # the module clock is importable for the pages


def test_held_by_leavers_skips_checkout_whose_asset_is_filtered_out(db, make_asset):
    """#1063 / F005: WorkFilter hiding Asset on AssetCheckout yields row.asset=None and must not crash."""
    from sqlalchemy.orm import joinedload
    from starlette.datastructures import QueryParams

    from app.collaboration.services.work_filters import WorkFilter
    from app.models import AssetCheckout
    from app.register.services import entra_states

    leaver = _user(db, "gone@example.test", "staff")
    leaver.is_active = False
    viewer = _user(db, "viewer-wf@example.test", "editor")
    hidden_asset = make_asset(name="Hidden Laptop")
    db.add(AssetCheckout(asset_id=hidden_asset.id, user_id=leaver.id, recipient_email=leaver.email,
                         recipient_name=leaver.display_name, checked_out_at=NOW, checked_out_by=ACTOR))
    db.commit()
    leaver_id = leaver.id
    wf = WorkFilter(db, viewer, QueryParams({"q": "zzz-no-match"}), "home")
    db.expunge_all()
    with wf.install(db, viewer):
        rows = (db.query(AssetCheckout).options(joinedload(AssetCheckout.asset))
                .filter(AssetCheckout.user_id == leaver_id).all())
        assert len(rows) == 1 and rows[0].asset is None
        assert entra_states.held_by_leavers(db) == []
