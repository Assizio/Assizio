"""Lifecycle checks (3.13.0, #218): the Tier 1 rules in app/collaboration/services/lifecycle_checks.py. Each fires on its
condition, goes away by itself when the condition clears, stays silent while its module is off, reads a fixed number of
statements per company and writes nothing but suggestions. Also the thresholds page and the inbox's service desk send."""
from __future__ import annotations

from datetime import timedelta

import pytest
from lxml.html import document_fromstring
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from tests.html_query import one, text
from app.collaboration.services import lifecycle_checks, suggestion_rules
from app.collaboration.services.suggestion_inbox import evaluate
from app.models import (
    AppSetting,
    Asset,
    AssetCheckout,
    AssetMove,
    AssetRepair,
    AuditEvent,
    Company,
    DisposalBatch,
    DisposalEvidence,
    Location,
    StockLevel,
    Suggestion,
    User,
    today_utc,
    utcnow,
)
from app.platform.services import modules

KEYS = [rule.key for rule in lifecycle_checks.RULES]


def _modules(db, **on):
    chosen = {key: False for key in modules.MODULES}
    chosen.update(on)
    modules.save(db, chosen, "tests")
    db.commit()


def _company(db) -> int:
    return db.query(Company.id).order_by(Company.id).first()[0]


def _run(db) -> None:
    evaluate(db, _company(db), rule_keys=KEYS)
    db.commit()


def _open(db, rule: str) -> list[Suggestion]:
    db.expire_all()
    return db.query(Suggestion).filter(Suggestion.rule_key == rule, Suggestion.status == "pending").all()


def _stage(db, asset: Asset, stage: str, days: int) -> Asset:
    asset.lifecycle_stage = stage
    db.commit()
    asset.stage_changed_at = utcnow() - timedelta(days=days)
    db.commit()
    return asset


def _repair(db, asset, sent_days_ago: int | None = 30, **kw) -> AssetRepair:
    row = AssetRepair(asset_id=asset.id, opened_by="tests",
                      sent_on=today_utc() - timedelta(days=sent_days_ago) if sent_days_ago is not None else None, **kw)
    db.add(row)
    db.commit()
    return row


def _move(db, asset, days: int = 20, status: str = "in_transit", **kw) -> AssetMove:
    row = AssetMove(asset_id=asset.id, moved_on=today_utc() - timedelta(days=days), status=status,
                    to_location_name="Leeds", moved_by="tests", **kw)
    db.add(row)
    db.commit()
    return row


def _loan(db, asset, due_in: int | None, returned: bool = False) -> AssetCheckout:
    row = AssetCheckout(asset_id=asset.id, recipient_email="b@example.test", recipient_name="Bea Borrower",
                        checked_out_at=utcnow() - timedelta(days=40), checked_out_by="tests",
                        expected_return_date=today_utc() + timedelta(days=due_in) if due_in is not None else None,
                        returned_at=utcnow() if returned else None)
    db.add(row)
    db.commit()
    return row


def test_the_rules_are_registered_after_the_older_ones():
    keys = list(suggestion_rules.rules())
    assert all(k in keys for k in KEYS)
    assert KEYS == ["repair_overdue", "transit_overdue", "disposal_without_evidence", "loan_overdue", "loan_due",
                    "stock_below_minimum"]
    assert "leaver_assets_not_returned" not in keys  # the legacy leaver check already covers open check-outs


# ------------------------------------------------------------------ repair_overdue
def test_an_open_repair_out_too_long_is_raised_and_clears_when_it_closes(db, make_asset):
    _modules(db, repairs=True)
    late = make_asset(name="Late laptop")
    fresh = make_asset(name="Fresh laptop")
    repair = _repair(db, late, 30, repaired_by="Dell")
    _repair(db, fresh, 3)
    _run(db)
    (found,) = _open(db, "repair_overdue")
    assert found.entity_type == "asset" and found.entity_id == late.id
    assert found.severity == "high" and "Dell" in found.rationale and "30 days" in found.rationale
    assert found.evidence_json["repair_id"] == repair.id and found.evidence_json["internal_url"] == f"/assets/{late.id}"
    _run(db)  # idempotent
    assert db.query(Suggestion).filter_by(rule_key="repair_overdue").count() == 1

    repair.closed_at, repair.outcome, repair.returned_on = utcnow(), "repaired", today_utc()
    db.commit()
    _run(db)
    assert _open(db, "repair_overdue") == []
    assert db.query(Suggestion).filter_by(rule_key="repair_overdue").one().status == "auto_resolved"


def test_an_open_repair_counts_from_when_it_was_opened_when_it_was_never_sent(db, make_asset):
    _modules(db, repairs=True)
    asset = make_asset()
    row = _repair(db, asset, None)
    row.opened_at = utcnow() - timedelta(days=20)
    db.commit()
    _run(db)
    assert len(_open(db, "repair_overdue")) == 1


def test_an_asset_in_repair_with_no_record_is_raised_and_the_threshold_is_a_setting(db, make_asset):
    _modules(db, repairs=True)
    asset = _stage(db, make_asset(), "in_repair", 10)
    _run(db)
    assert _open(db, "repair_overdue") == []  # 10 days is within the 14
    row = db.get(AppSetting, lifecycle_checks.SETTINGS_KEY) or AppSetting(key=lifecycle_checks.SETTINGS_KEY)
    row.value = {"repair_days": 7, "transit_days": 7, "disposal_days": 30, "loan_due_days": 7}
    db.add(row)
    db.commit()
    _run(db)
    (found,) = _open(db, "repair_overdue")
    assert found.entity_id == asset.id and "no repair record" in found.rationale
    _stage(db, asset, "in_stock", 0)
    _run(db)
    assert _open(db, "repair_overdue") == []


def test_repair_records_are_ignored_while_the_repairs_module_is_off(db, make_asset):
    _modules(db, repairs=False)
    late = make_asset()
    _repair(db, late, 60)
    _run(db)
    assert _open(db, "repair_overdue") == []
    stuck = _stage(db, make_asset(name="Stuck"), "in_repair", 40)
    _run(db)
    assert [s.entity_id for s in _open(db, "repair_overdue")] == [stuck.id]  # the stage part still works


def test_an_asset_with_an_open_repair_is_not_also_raised_for_its_stage(db, make_asset):
    _modules(db, repairs=True)
    asset = _stage(db, make_asset(), "in_repair", 20)
    _repair(db, asset, 20)
    _run(db)
    assert db.query(Suggestion).filter_by(rule_key="repair_overdue").count() == 1


# ------------------------------------------------------------------ transit_overdue
def test_a_move_in_transit_too_long_is_raised_and_clears_on_receipt(db, make_asset):
    late, fresh = make_asset(name="Late"), make_asset(name="Fresh")
    move = _move(db, late, 20, from_location_name="Head office")
    _move(db, fresh, 2)
    _run(db)
    (found,) = _open(db, "transit_overdue")
    assert found.entity_id == late.id and "Leeds" in found.rationale and found.severity == "high"
    move.status, move.received_at = "received", utcnow()
    db.commit()
    _run(db)
    assert _open(db, "transit_overdue") == []


def test_an_asset_in_transit_with_no_move_is_raised(db, make_asset):
    asset = _stage(db, make_asset(), "in_transit", 9)
    _run(db)
    (found,) = _open(db, "transit_overdue")
    assert found.entity_id == asset.id and found.severity == "medium" and "no move" in found.rationale
    _move(db, asset, 9)  # now a move explains it, and it is not yet over twice the limit
    _run(db)
    (again,) = _open(db, "transit_overdue")
    assert again.id == found.id and "no move" not in again.rationale


# ------------------------------------------------------------------ disposal_without_evidence
def test_a_disposed_asset_without_evidence_is_raised_until_evidence_is_added(db, make_asset):
    bare, own, batched = make_asset(name="Bare"), make_asset(name="Own"), make_asset(name="Batched")
    batch = DisposalBatch(reference="BATCH-1")
    db.add(batch)
    db.commit()
    for asset in (bare, own, batched):
        _stage(db, asset, "disposed", 1)
    batched.disposal_batch_id = batch.id
    db.add(DisposalEvidence(asset_id=own.id, kind="certificate", reference="CERT-1"))
    db.commit()
    _run(db)
    assert sorted(s.entity_id for s in _open(db, "disposal_without_evidence")) == sorted([bare.id, batched.id])
    db.add(DisposalEvidence(asset_id=bare.id, kind="other", reference="Email from the recycler"))
    db.commit()
    _run(db)
    assert [s.entity_id for s in _open(db, "disposal_without_evidence")] == [batched.id]
    db.add(DisposalEvidence(batch_id=batch.id, kind="certificate", reference="CERT-2"))  # the batch's counts for each
    db.commit()
    _run(db)
    assert _open(db, "disposal_without_evidence") == []
    assert {s.status for s in db.query(Suggestion).filter_by(rule_key="disposal_without_evidence")} == {"auto_resolved"}


def test_pending_disposal_for_too_long_is_raised(db, make_asset):
    old = _stage(db, make_asset(name="Old"), "pending_disposal", 45)
    _stage(db, make_asset(name="Recent"), "pending_disposal", 5)
    _run(db)
    (found,) = _open(db, "disposal_without_evidence")
    assert found.entity_id == old.id and found.evidence_json["stage"] == "pending_disposal"
    _stage(db, old, "disposed", 0)
    db.add(DisposalEvidence(asset_id=old.id, kind="certificate", reference="C"))
    db.commit()
    _run(db)
    assert _open(db, "disposal_without_evidence") == []


# ------------------------------------------------------------------ loans
def test_loans_due_and_overdue_need_the_checkouts_module_and_clear_on_return(db, make_asset):
    _modules(db, checkouts=False)
    a, b, c, d, e = (make_asset(name=n) for n in "abcde")
    overdue = _loan(db, a, -3)
    _loan(db, b, 4)
    _loan(db, c, 40)  # beyond the window
    _loan(db, d, None)  # no expected date
    _loan(db, e, -9, returned=True)
    _run(db)
    assert _open(db, "loan_overdue") == [] and _open(db, "loan_due") == []

    _modules(db, checkouts=True)
    _run(db)
    (late,) = _open(db, "loan_overdue")
    (soon,) = _open(db, "loan_due")
    assert (late.entity_id, late.severity) == (a.id, "medium") and "3 days overdue" in late.rationale
    assert (soon.entity_id, soon.severity) == (b.id, "low") and "Bea Borrower" in soon.rationale
    overdue.expected_return_date = today_utc() - timedelta(days=20)
    db.commit()
    _run(db)
    assert _open(db, "loan_overdue")[0].severity == "high"
    overdue.returned_at = utcnow()
    db.commit()
    _run(db)
    assert _open(db, "loan_overdue") == []


# ------------------------------------------------------------------ stock_below_minimum
def test_a_stockroom_below_its_minimum_is_raised_on_the_location_and_clears_when_restocked(db, make_asset):
    _modules(db, stockrooms=True)
    room = Location(name="Comms store", is_stockroom=True)
    full = Location(name="Full store", is_stockroom=True)
    db.add_all([room, full])
    db.commit()
    db.add_all([StockLevel(location_id=room.id, category="hardware", model="", minimum=3),
                StockLevel(location_id=full.id, category="hardware", model="", minimum=1)])
    make_asset(location_id=room.id, lifecycle_stage="in_stock")
    make_asset(location_id=full.id, lifecycle_stage="in_stock")
    db.commit()
    _run(db)
    (found,) = _open(db, "stock_below_minimum")
    assert (found.entity_type, found.entity_id, found.severity) == ("location", room.id, "medium")
    assert "1 in stock, minimum 3" in found.rationale
    for _ in range(2):
        make_asset(location_id=room.id, lifecycle_stage="in_stock")
    _run(db)
    assert _open(db, "stock_below_minimum") == []
    for asset in db.query(Asset).filter_by(location_id=room.id):
        asset.lifecycle_stage = "in_use"
    db.commit()
    _run(db)
    assert _open(db, "stock_below_minimum")[0].severity == "high"  # none left


def test_stock_is_silent_while_the_stockrooms_module_is_off(db, make_asset):
    room = Location(name="Comms store", is_stockroom=True)
    db.add(room)
    db.commit()
    db.add(StockLevel(location_id=room.id, category="hardware", model="", minimum=3))
    db.commit()
    _modules(db, stockrooms=False)
    _run(db)
    assert _open(db, "stock_below_minimum") == []


# ------------------------------------------------------------------ statements and writes
def _every_condition(db, make_asset, tag: str, n: int) -> None:
    for i in range(n):
        _repair(db, make_asset(name=f"{tag} repair {i}"), 30)
        _move(db, make_asset(name=f"{tag} move {i}"), 30)
        _stage(db, make_asset(name=f"{tag} gone {i}"), "disposed", 1)
        _loan(db, make_asset(name=f"{tag} loan a {i}"), -5)
        _loan(db, make_asset(name=f"{tag} loan b {i}"), 2)
        _stage(db, make_asset(name=f"{tag} stuck {i}"), "in_repair", 40)
        room = Location(name=f"{tag} room {i}", is_stockroom=True)
        db.add(room)
        db.commit()
        db.add(StockLevel(location_id=room.id, category="hardware", model="", minimum=2))
        db.commit()


def test_each_rule_reads_a_fixed_number_of_statements_however_many_records_it_finds(app, db, make_asset):
    _modules(db, repairs=True, checkouts=True, stockrooms=True)
    from app.collaboration.services.suggestion_rules import Run

    def statements(rule) -> int:
        seen: list[str] = []
        listener = lambda *a: seen.append(a[2])  # noqa: E731
        run = Run(db, today_utc(), utcnow())
        modules.forget(db)
        event.listen(app.state.engine, "before_cursor_execute", listener)
        try:
            rule.evaluate(run, _company(db))
        finally:
            event.remove(app.state.engine, "before_cursor_execute", listener)
        return len(seen)

    _every_condition(db, make_asset, "few", 1)
    few = {rule.key: statements(rule) for rule in lifecycle_checks.RULES}
    _every_condition(db, make_asset, "many", 6)
    many = {rule.key: statements(rule) for rule in lifecycle_checks.RULES}
    assert many == few, (few, many)
    for rule in lifecycle_checks.RULES:
        assert len(rule.evaluate(Run(db, today_utc(), utcnow()), _company(db))) >= 6, rule.key


def test_evaluating_the_rules_writes_nothing_but_suggestions(db, make_asset):
    _modules(db, repairs=True, checkouts=True, stockrooms=True)
    _every_condition(db, make_asset, "x", 2)

    def snapshot():
        db.expire_all()
        cols = {Asset: (Asset.id, Asset.lifecycle_stage, Asset.stage_changed_at, Asset.location_id, Asset.updated_at),
                AssetRepair: (AssetRepair.id, AssetRepair.closed_at, AssetRepair.outcome),
                AssetMove: (AssetMove.id, AssetMove.status, AssetMove.received_at),
                AssetCheckout: (AssetCheckout.id, AssetCheckout.returned_at, AssetCheckout.reminder_sent_at,
                                AssetCheckout.overdue_notified_at),
                Location: (Location.id, Location.is_stockroom), StockLevel: (StockLevel.id, StockLevel.minimum),
                DisposalEvidence: (DisposalEvidence.id,)}
        out = {m.__tablename__: sorted(db.execute(select(*c)).all(), key=repr) for m, c in cols.items()}
        out["audit"] = db.scalar(select(func.count(AuditEvent.id)))
        out["users"] = db.scalar(select(func.count(User.id)))
        return out

    before = snapshot()
    _run(db)
    _run(db)
    assert snapshot() == before
    assert {s.rule_key for s in db.query(Suggestion).filter(Suggestion.rule_key.in_(KEYS))} == set(KEYS)


# ------------------------------------------------------------------ the thresholds page and the send
def _admin_client(app, db) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    r = c.post(f"/test/sign-in/{admin.id}")
    c.csrf_token = r.json()["csrf"]
    return c


def test_the_thresholds_are_saved_checked_and_audited(app, db):
    c = _admin_client(app, db)
    summary = c.get("/admin/suggestions").text
    assert "Repair out for more than" in summary and "14 days" in summary and "Change lifecycle checks" in summary
    assert not document_fromstring(summary).xpath("//form[@action='/admin/suggestions/lifecycle']")
    page = c.get("/admin/suggestions/lifecycle").text
    doc = document_fromstring(page)
    assert "Save changes" in page and doc.xpath("//a[@href='/admin/suggestions' and normalize-space()='Cancel']")
    assert len(doc.xpath("//main//form[@method='post']")) == 1
    form = one(doc.xpath("//form[@method='post' and @action='/admin/suggestions/lifecycle']"), "lifecycle thresholds")
    for name, days in (("repair_days", "14"), ("disposal_days", "30")):
        field = one(form.xpath(".//input[@type='number' and @name=$name]", name=name), name)
        assert field.get("value") == days and field.get("id") == name
        assert text(one(form.xpath(".//label[@for=$name]", name=name), f"{name} label"))
    ok = {"csrf_token": c.csrf_token, "repair_days": "10", "transit_days": "5", "disposal_days": "20",
          "loan_due_days": "3"}
    assert c.post("/admin/suggestions/lifecycle", data=ok).status_code == 303
    assert lifecycle_checks.thresholds(db) == {"repair_days": 10, "transit_days": 5, "disposal_days": 20,
                                               "loan_due_days": 3}
    bad = c.post("/admin/suggestions/lifecycle", data={**ok, "repair_days": "0"})
    assert bad.status_code == 200 and "Repair out for more than" in bad.text
    assert "Save changes" in bad.text and 'href="/admin/suggestions"' in bad.text
    db.expire_all()
    assert lifecycle_checks.thresholds(db)["repair_days"] == 10  # nothing saved when one is refused
    viewer = User(email="v@example.test", display_name="V", role="viewer", is_active=True)
    db.add(viewer)
    db.commit()
    v = TestClient(app, follow_redirects=False)
    token = v.post(f"/test/sign-in/{viewer.id}").json()["csrf"]
    assert v.post("/admin/suggestions/lifecycle", data={**ok, "csrf_token": token}).status_code == 403


def test_the_inbox_offers_the_service_desk_send_for_an_asset_check_and_the_record_link(app, db, make_asset):
    _modules(db, repairs=True)
    late = make_asset(name="Late laptop")
    _repair(db, late, 30)
    _run(db)
    c = _admin_client(app, db)
    page = c.get("/suggestions/inbox").text
    assert "Repair overdue: " in page and "Late laptop" in page
    suggestion, = _open(db, "repair_overdue")
    case = one(document_fromstring(page).xpath("//*[@id=$key]", key=f"inbox-{suggestion.id}"), "late repair")
    assert "Repair overdue: " in text(case) and "Late laptop" in text(case)
    form = one(case.xpath(".//form[@method='post' and @action='/send']"), "send repair")
    assert form.xpath(".//input[@type='hidden' and @name='kind' and @value='asset']")
    assert one(form.xpath(".//input[@name='ids']"), "asset ID").get("value") == str(late.id)
    button = one(form.xpath(".//button[@type='submit']"), "service desk button")
    assert text(button).startswith("Send to the service desk")
    assert case.xpath(".//a[@href=$url]", url=f"/assets/{late.id}")
    # the location suggestion has no asset to send: only the link to the record
    _modules(db, stockrooms=True, repairs=True)
    room = Location(name="Comms store", is_stockroom=True)
    db.add(room)
    db.commit()
    db.add(StockLevel(location_id=room.id, category="hardware", model="", minimum=2))
    db.commit()
    _run(db)
    assert "Stock below minimum: Comms store" in c.get("/suggestions/inbox").text


@pytest.mark.parametrize("path", ["/stock", "/admin/suggestions"])
def test_pages_ask_for_sign_in(app, path):
    assert TestClient(app, follow_redirects=False).get(path).status_code in (302, 303, 401)
