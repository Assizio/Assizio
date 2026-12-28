"""The governance inbox (3.12.0, issue #522 Phase 3, Slice 3B): the unified ``suggestions`` record, the eight legacy
checks and the five Tier 1 compound rules on it, the idempotent evaluator's lifecycle, tenant isolation and the
``list_suggestions`` read helper (app/collaboration/services/suggestion_inbox.py, suggestion_rules.py).

Core's tests. Those that need ee/ are in ee/tests/test_suggestion_inbox.py.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app.collaboration.services import suggestion_inbox, suggestion_rules, suggestions
from app.collaboration.services.suggestion_inbox import SuggestionQueryError, evaluate, list_suggestions
from app.models import (
    BusinessApplication, Company, DeviceSecurity, EntityLink, Suggestion, Supplier, User, today_utc, utcnow,
)


LEGACY_ASSET_CHECKS = ("leaver", "warranty", "unseen", "end_of_support")


def _admin(db) -> User:
    return db.query(User).filter_by(email="admin@example.test").one()


def _first_company(db) -> int:
    return db.query(Company.id).order_by(Company.id).first()[0]


def _open(db, rule_key: str, **kw) -> list[Suggestion]:
    return (db.query(Suggestion).filter(Suggestion.rule_key == rule_key, Suggestion.status.in_(("pending", "snoozed")))
            .filter_by(**kw).order_by(Suggestion.id).all())


def _leaver(db, email: str) -> User:
    user = User(email=email, display_name=email.split("@")[0].title(), role="viewer", is_active=False)
    db.add(user)
    db.commit()
    return user


def _edge(db, source, target, relationship: str, status: str = "active", company_id: int | None = None) -> EntityLink:
    kw = {"company_id": company_id} if company_id is not None else {}
    link = EntityLink(source_type=source[0], source_id=source[1], target_type=target[0], target_id=target[1],
                      relationship_type=relationship, status=status, **kw)
    db.add(link)
    db.commit()
    return link


def _app(db, name: str, **kw) -> BusinessApplication:
    row = BusinessApplication(name=name, name_key=name.lower(), **kw)
    db.add(row)
    db.commit()
    return row


def test_an_unknown_rule_is_refused(db):
    with pytest.raises(KeyError):
        evaluate(db, rule_keys=["nope"])


# ------------------------------------------------------------------ the eight legacy checks
@pytest.fixture()
def legacy_estate(db, make_asset):
    today, now = today_utc(), utcnow()
    gone = _leaver(db, "gone.inbox@example.test")
    return {
        "warranty": make_asset(name="Warranty laptop", warranty_end=today + timedelta(days=20)),
        "unseen": make_asset(name="Lost laptop", last_seen=now - timedelta(days=60)),
        "end_of_support": make_asset(name="Old server", support_end=today + timedelta(days=40)),
        "leaver": make_asset(name="Leaver laptop", assigned_user_id=gone.id),
        "calm": make_asset(name="Calm laptop", warranty_end=today + timedelta(days=700)),
    }


def test_the_four_asset_checks_are_filed_as_the_page_works_them_out(db, legacy_estate):
    live = {(s.check, s.record_id): s for s in suggestions.compute(db, _admin(db))}
    result = evaluate(db, rule_keys=LEGACY_ASSET_CHECKS)
    db.commit()
    for check in LEGACY_ASSET_CHECKS:
        asset = legacy_estate[check]
        rows = _open(db, check, entity_id=asset.id)
        assert len(rows) == 1, check
        row = rows[0]
        assert (row.tier, row.status, row.entity_type, row.confidence) == ("deterministic", "pending", "asset", 1.0)
        assert row.company_id == asset.company_id and row.fingerprint == f"{check}:asset:{asset.id}"
        assert row.title == suggestions.CHECKS[check].label
        assert row.evidence_json["facts"] == live[(check, asset.id)].fingerprint
        assert row.evidence_json["internal_url"] == f"/assets/{asset.id}"
        assert suggestions.CHECKS[check].step in row.rationale
    assert not db.query(Suggestion).filter_by(entity_id=legacy_estate["calm"].id).count()
    # every live asset suggestion is in the inbox, and nothing else
    filed = {(r.rule_key, r.entity_id) for r in db.query(Suggestion).all()}
    assert filed == {(c, rid) for (c, rid) in live if c in LEGACY_ASSET_CHECKS}
    assert result.created == len(filed)


def test_a_past_warranty_is_one_step_more_severe(db, make_asset):
    ended = make_asset(name="Ended warranty", warranty_end=today_utc() - timedelta(days=3))
    soon = make_asset(name="Soon warranty", warranty_end=today_utc() + timedelta(days=30))
    evaluate(db, rule_keys=["warranty"])
    assert _open(db, "warranty", entity_id=ended.id)[0].severity == "medium"
    assert _open(db, "warranty", entity_id=soon.id)[0].severity == "low"


# ------------------------------------------------------------------ compound_pii_risk
def test_compound_pii_risk_needs_personal_data_and_a_risk_signal(db, make_asset):
    risky = make_asset(name="Payroll db", contains_personal_data=True)
    clean = make_asset(name="HR share", contains_personal_data=True)
    no_pii = make_asset(name="Build agent")
    ended = make_asset(name="Old CRM box", contains_personal_data=True, support_end=today_utc() - timedelta(days=5))
    supplier = Supplier(name="Inbox PD Ltd", processes_personal_data=True, dpa_in_place=False)
    db.add(supplier)
    db.commit()
    app_ = _app(db, "Recruiting", processes_pii=True, supplier_id=supplier.id, data_classification="Confidential")
    db.add_all([DeviceSecurity(asset_id=risky.id, source="tenable", synced_at=utcnow(), critical=2, high=1),
                DeviceSecurity(asset_id=no_pii.id, source="tenable", synced_at=utcnow(), critical=9, high=0)])
    db.commit()
    evaluate(db, rule_keys=["compound_pii_risk"])
    db.commit()
    found = {(r.entity_type, r.entity_id): r for r in _open(db, "compound_pii_risk")}
    assert set(found) == {("asset", risky.id), ("asset", ended.id), ("business_app", app_.id)}
    vuln = found[("asset", risky.id)]
    assert vuln.severity == "critical" and vuln.evidence_json["signal_keys"] == ["critical_vulns"]
    assert {"label": "Open Tenable", "url": "https://cloud.tenable.com", "source": "tenable"} in \
        vuln.evidence_json["external_links"]
    assert found[("asset", ended.id)].evidence_json["signal_keys"] == ["eos_software"]
    assert found[("asset", ended.id)].severity == "high"
    assert found[("business_app", app_.id)].evidence_json["signal_keys"] == ["dpa_missing"]
    assert clean.id not in {i for _, i in found}


# ------------------------------------------------------------------ renewal_risk
def test_renewal_risk_joins_contract_graph_and_supplier(db, make_contract):
    today = today_utc()
    no_dpa = Supplier(name="Renewal PD Ltd", processes_personal_data=True, dpa_in_place=False)
    late = Supplier(name="Late Review Ltd", processes_personal_data=True, dpa_in_place=True,
                    next_review_date=today - timedelta(days=10))
    fine = Supplier(name="Fine Ltd", processes_personal_data=True, dpa_in_place=True,
                    next_review_date=today + timedelta(days=100))
    db.add_all([no_dpa, late, fine])
    db.commit()
    critical_app = _app(db, "Core banking", criticality=4)
    pii_app = _app(db, "Patient portal", processes_pii=True, supplier_id=late.id)
    minor_app = _app(db, "Canteen menu", criticality=1)

    def synced(name, days, supplier, **kw):
        return make_contract(name=name, end_date=today + timedelta(days=days), supplier_id=supplier.id,
                             source_system="freshservice", external_id=name, **kw)

    hot = synced("Banking platform", 20, no_dpa)
    via_app = synced("Portal hosting", 45, fine)
    minor = synced("Menu SaaS", 20, no_dpa)
    far = synced("Far renewal", 120, no_dpa)
    manual = make_contract(name="Hand written", end_date=today + timedelta(days=20), supplier_id=no_dpa.id)
    clean = synced("Clean renewal", 20, fine)
    for contract, app_ in ((hot, critical_app), (via_app, pii_app), (minor, minor_app), (far, critical_app),
                           (manual, critical_app), (clean, critical_app)):
        _edge(db, ("business_app", app_.id), ("contract", contract.id), "governed_by")
    evaluate(db, rule_keys=["renewal_risk"])
    db.commit()
    found = {r.entity_id: r for r in _open(db, "renewal_risk")}
    assert set(found) == {hot.id, via_app.id}
    assert found[hot.id].severity == "critical" and found[hot.id].evidence_json["signal_keys"] == ["dpa_missing"]
    assert found[hot.id].evidence_json["related"][0]["entity_id"] == critical_app.id
    assert "Core banking" in found[hot.id].rationale and "Renewal PD Ltd" in found[hot.id].rationale
    review = found[via_app.id]
    assert review.severity == "high" and review.evidence_json["signal_keys"] == ["supplier_review_overdue"]
    assert review.evidence_json["supplier_review_overdue"][0]["supplier_id"] == late.id
    assert "ISO27001:A.5.21" in review.evidence_json["supplier_review_overdue"][0]["framework_controls"]


# ------------------------------------------------------------------ critical_cert_expiry
def test_critical_cert_expiry_needs_a_secures_edge_to_a_critical_path(db, make_asset):
    today = today_utc()
    soon = make_asset(name="pay.example.test", category="certificate", end_of_life=today + timedelta(days=10))
    later = make_asset(name="far.example.test", category="certificate", end_of_life=today + timedelta(days=90))
    minor = make_asset(name="menu.example.test", category="certificate", end_of_life=today + timedelta(days=10))
    pii_server = make_asset(name="Patient web", contains_personal_data=True)
    plain = make_asset(name="Menu web", criticality=1)
    critical_app = _app(db, "Payments", criticality=4)
    _edge(db, ("certificate", soon.id), ("business_app", critical_app.id), "secures")
    _edge(db, ("certificate", soon.id), ("asset", pii_server.id), "secures")
    _edge(db, ("certificate", later.id), ("business_app", critical_app.id), "secures")
    _edge(db, ("certificate", minor.id), ("asset", plain.id), "secures")
    evaluate(db, rule_keys=["critical_cert_expiry"])
    db.commit()
    rows = _open(db, "critical_cert_expiry")
    assert [(r.entity_type, r.entity_id) for r in rows] == [("certificate", soon.id)]
    row = rows[0]
    assert row.severity == "critical" and row.evidence_json["days_to_expiry"] == 10
    assert {(r["entity_type"], r["entity_id"]) for r in row.evidence_json["related"]} == {
        ("business_app", critical_app.id), ("asset", pii_server.id)}
    assert row.evidence_json["internal_url"] == f"/assets/{soon.id}"


# ------------------------------------------------------------------ the lifecycle
@pytest.fixture()
def pii_vuln(db, make_asset):
    asset = make_asset(name="Lifecycle db", contains_personal_data=True)
    security = DeviceSecurity(asset_id=asset.id, source="tenable", synced_at=utcnow(), critical=1, high=0)
    db.add(security)
    db.commit()
    return asset, security


def test_a_rerun_refreshes_the_evidence_and_adds_no_row(db, pii_vuln):
    asset, security = pii_vuln
    first = evaluate(db, rule_keys=["compound_pii_risk"])
    db.commit()
    assert first.created == 1
    row_id = _open(db, "compound_pii_risk")[0].id
    security.critical = 4
    db.commit()
    again = evaluate(db, rule_keys=["compound_pii_risk"])
    db.commit()
    assert (again.created, again.updated) == (0, 1)
    rows = db.query(Suggestion).filter_by(rule_key="compound_pii_risk").all()
    assert [r.id for r in rows] == [row_id]
    assert rows[0].evidence_json["signals"][0]["metrics"]["critical_vuln_count"] == 4
    for _ in range(2):
        evaluate(db)
    db.commit()
    assert db.query(Suggestion).filter_by(rule_key="compound_pii_risk").count() == 1


def test_a_cleared_condition_auto_resolves_and_a_return_opens_a_new_row(db, pii_vuln):
    asset, security = pii_vuln
    evaluate(db, rule_keys=["compound_pii_risk"])
    db.commit()
    security.critical = 0
    db.commit()
    assert evaluate(db, rule_keys=["compound_pii_risk"]).auto_resolved == 1
    db.commit()
    row = db.query(Suggestion).filter_by(rule_key="compound_pii_risk").one()
    assert (row.status, row.resolved_by) == ("auto_resolved", suggestion_inbox.EVALUATOR)
    assert row.resolved_at is not None
    security.critical = 2
    db.commit()
    evaluate(db, rule_keys=["compound_pii_risk"])
    db.commit()
    assert [r.status for r in db.query(Suggestion).filter_by(rule_key="compound_pii_risk").order_by(Suggestion.id)] \
        == ["auto_resolved", "pending"]


def test_a_dismissal_holds_until_the_risk_worsens(db, pii_vuln, make_asset):
    asset, security = pii_vuln
    db.delete(security)
    asset.support_end = today_utc() - timedelta(days=1)  # eos_software only: high
    db.commit()
    evaluate(db, rule_keys=["compound_pii_risk"])
    row = _open(db, "compound_pii_risk")[0]
    assert row.severity == "high"
    row.status, row.dismiss_reason, row.resolved_by = "dismissed", "Accepted risk", "admin@example.test"
    db.commit()
    assert evaluate(db, rule_keys=["compound_pii_risk"]).suppressed == 1
    db.commit()
    assert db.query(Suggestion).filter_by(rule_key="compound_pii_risk").count() == 1
    db.add(DeviceSecurity(asset_id=asset.id, source="tenable", synced_at=utcnow(), critical=3, high=0))
    db.commit()
    assert evaluate(db, rule_keys=["compound_pii_risk"]).resurfaced == 1
    db.commit()
    reopened = _open(db, "compound_pii_risk")[0]
    assert reopened.id != row.id and reopened.severity == "critical"
    assert reopened.evidence_json["previous_suggestion_id"] == row.id
    assert reopened.evidence_json["reopened_because"] == "worse"
    assert db.get(Suggestion, row.id).status == "dismissed"


def test_a_dismissed_risk_that_cleared_and_returned_opens_again(db, pii_vuln):
    asset, security = pii_vuln
    evaluate(db, rule_keys=["compound_pii_risk"])
    row = _open(db, "compound_pii_risk")[0]
    row.status = "dismissed"
    security.critical = 0
    db.commit()
    evaluate(db, rule_keys=["compound_pii_risk"])
    db.commit()
    assert db.get(Suggestion, row.id).evidence_json["cleared_at"] == today_utc().isoformat()
    security.critical = 1
    db.commit()
    evaluate(db, rule_keys=["compound_pii_risk"])
    db.commit()
    assert _open(db, "compound_pii_risk")[0].evidence_json["reopened_because"] == "returned"


def test_a_snooze_holds_until_its_date_then_resurfaces(db, pii_vuln):
    today = today_utc()
    evaluate(db, rule_keys=["compound_pii_risk"], today=today)
    row = _open(db, "compound_pii_risk")[0]
    row.status, row.snoozed_until = "snoozed", today + timedelta(days=1)
    db.commit()
    assert evaluate(db, rule_keys=["compound_pii_risk"], today=today).suppressed == 1
    db.commit()
    assert db.get(Suggestion, row.id).status == "snoozed"
    assert list_suggestions(db, row.company_id, today=today)["total_count"] == 0
    # once the date has passed the read already counts it, and the next run re-opens it
    assert list_suggestions(db, row.company_id, today=today + timedelta(days=2))["total_count"] == 1
    assert evaluate(db, rule_keys=["compound_pii_risk"], today=today + timedelta(days=2)).resurfaced == 1
    db.commit()
    again = db.get(Suggestion, row.id)
    assert (again.status, again.snoozed_until) == ("pending", None)
    assert db.query(Suggestion).filter_by(rule_key="compound_pii_risk").count() == 1


def test_the_legacy_page_dismissals_are_mirrored(db, make_asset):
    admin = _admin(db)
    asset = make_asset(name="Mirrored warranty", warranty_end=today_utc() + timedelta(days=15))
    evaluate(db, rule_keys=["warranty"])
    db.commit()
    dismissal = suggestions.dismiss(db, admin, "warranty", "asset", asset.id, "Replacing it next month", "change")
    db.commit()
    evaluate(db, rule_keys=["warranty"])
    db.commit()
    row = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=asset.id).one()
    assert (row.status, row.dismiss_reason, row.resolved_by) == ("dismissed", "Replacing it next month",
                                                                 admin.email)
    assert row.evidence_json["legacy_dismissal_id"] == dismissal.id
    suggestions.restore(db, admin, dismissal.id)
    db.commit()
    evaluate(db, rule_keys=["warranty"])
    db.commit()
    rows = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=asset.id).order_by(Suggestion.id).all()
    assert [r.status for r in rows] == ["dismissed", "pending"]
    assert rows[1].evidence_json["reopened_because"] == "dismissal_lifted"
    suggestions.dismiss(db, admin, "warranty", "asset", asset.id, "Later", "30")
    db.commit()
    evaluate(db, rule_keys=["warranty"])
    db.commit()
    snoozed = _open(db, "warranty", entity_id=asset.id)[0]
    assert (snoozed.id, snoozed.status, snoozed.snoozed_until) == (rows[1].id, "snoozed",
                                                                    today_utc() + timedelta(days=30))


def test_ai_proposals_are_never_touched(db, pii_vuln):
    asset, _security = pii_vuln
    proposal = Suggestion(company_id=asset.company_id, tier="ai_enrichment", rule_key="ai_entity_enrichment",
                          fingerprint=f"ai_entity_enrichment:asset:{asset.id}", severity="info", entity_type="asset",
                          entity_id=asset.id, title="Set the owner team", rationale="Hostname prefix FIN-",
                          proposed_changes_json={"owner_team": "Finance"}, confidence=0.82)
    db.add(proposal)
    db.commit()
    evaluate(db)
    db.commit()
    db.refresh(proposal)
    assert (proposal.status, proposal.confidence, proposal.resolved_at) == ("pending", 0.82, None)


def test_the_database_keeps_one_open_row_per_fingerprint(db, pii_vuln):
    evaluate(db, rule_keys=["compound_pii_risk"])
    row = _open(db, "compound_pii_risk")[0]
    db.commit()
    db.add(Suggestion(company_id=row.company_id, rule_key=row.rule_key, fingerprint=row.fingerprint, title="x",
                      rationale="", entity_type="asset", entity_id=row.entity_id))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    for bad in ({"severity": "urgent"}, {"status": "open"}, {"tier": "magic"}, {"confidence": 1.5},
                {"entity_type": None, "entity_id": None}):
        fields = {"company_id": row.company_id, "rule_key": "x", "fingerprint": "x:asset:1", "title": "x",
                  "rationale": "", "entity_type": "asset", "entity_id": 1, "status": "dismissed", **bad}
        db.add(Suggestion(**fields))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()


# ------------------------------------------------------------------ tenants
@pytest.fixture()
def second_company(db) -> Company:
    other = Company(name="Inbox Second Ltd", name_key="inbox second ltd")
    db.add(other)
    db.commit()
    return other


def test_each_company_gets_only_its_own_suggestions(db, make_asset, second_company):
    first = _first_company(db)
    mine = make_asset(name="Mine", warranty_end=today_utc() + timedelta(days=10))
    theirs = make_asset(name="Theirs", warranty_end=today_utc() + timedelta(days=10), company_id=second_company.id)
    evaluate(db, rule_keys=["warranty"])
    db.commit()
    assert _open(db, "warranty", entity_id=mine.id)[0].company_id == first
    assert _open(db, "warranty", entity_id=theirs.id)[0].company_id == second_company.id
    listed = list_suggestions(db, first)
    assert {i["entity_id"] for i in listed["items"]} == {mine.id}
    assert all(i["company_id"] == first for i in listed["items"])
    both = list_suggestions(db, [first, second_company.id], rule_key="warranty")
    assert {i["entity_id"] for i in both["items"]} == {mine.id, theirs.id}
    # one company's run never resolves the other's rows
    theirs.warranty_end = today_utc() + timedelta(days=500)
    db.commit()
    evaluate(db, first, rule_keys=["warranty"])
    db.commit()
    assert _open(db, "warranty", entity_id=theirs.id)


def test_a_candidate_outside_the_company_is_never_written(db, make_asset, second_company):
    theirs = make_asset(name="Elsewhere", company_id=second_company.id)
    wrong = suggestion_rules.Candidate("coverage_drift", _first_company(db), "high", "x", "y", "asset", theirs.id)
    ok, skipped = suggestion_inbox._valid(db, _first_company(db), [wrong])
    assert (ok, skipped) == ([], 1)


# ------------------------------------------------------------------ list_suggestions
def test_list_suggestions_filters_orders_and_bounds(db, make_asset, pii_vuln):
    for i in range(4):
        make_asset(name=f"Bulk {i}", warranty_end=today_utc() + timedelta(days=10 + i))
    # the critical one is filed first, so only the severity order can put it at the top
    evaluate(db, rule_keys=["compound_pii_risk"], now=utcnow() - timedelta(minutes=5))
    evaluate(db, rule_keys=["warranty"])
    db.commit()
    company = _first_company(db)
    everything = list_suggestions(db, company)
    assert everything["total_count"] == 5 and not everything["truncated"]
    assert everything["items"][0]["severity"] == "critical"
    assert everything["items"][0]["rule_key"] == "compound_pii_risk"
    assert everything["items"][0]["rule_label"] == "Personal data at compound risk"
    page = list_suggestions(db, company, limit=2)
    assert (page["total_count"], len(page["items"]), page["truncated"]) == (5, 2, True)
    assert list_suggestions(db, company, severity="low", tier="deterministic")["total_count"] == 4
    assert list_suggestions(db, company, entity_type="person")["total_count"] == 0
    assert list_suggestions(db, company, status="dismissed")["total_count"] == 0
    assert list_suggestions(db, company, status=None)["total_count"] == 5
    item = everything["items"][0]
    for key in ("internal_url", "explorer_url", "external_links", "signal_keys", "evidence", "confidence",
                "rationale", "title", "entity_label"):
        assert key in item
    assert item["confidence"] == 1.0 and item["internal_url"].startswith("/assets/")


@pytest.mark.parametrize("kwargs", [
    {"status": "open"}, {"tier": "llm"}, {"severity": "urgent"}, {"entity_type": "widget"}, {"limit": 0},
    {"limit": 51}, {"limit": True}, {"offset": -1}, {"rule_key": ""},
])
def test_list_suggestions_refuses_bad_arguments(db, kwargs):
    with pytest.raises(SuggestionQueryError):
        list_suggestions(db, _first_company(db), **kwargs)


@pytest.mark.parametrize("company", [None, True, "1", [], ["x"]])
def test_list_suggestions_needs_a_tenant(db, company):
    with pytest.raises(SuggestionQueryError):
        list_suggestions(db, company)


def test_the_weekly_run_fills_the_inbox_and_the_checks_module_lists_it(db, make_asset):
    asset = make_asset(name="Weekly warranty", warranty_end=today_utc() + timedelta(days=12))
    suggestions.weekly(db)
    db.commit()
    assert _open(db, "warranty", entity_id=asset.id)
    listed = suggestions.list_suggestions(db, asset.company_id, rule_key="warranty")
    assert [i["entity_id"] for i in listed["items"]] == [asset.id]


def test_a_failing_rule_never_stops_the_weekly_digest(db, make_asset, monkeypatch):
    make_asset(name="Digest warranty", warranty_end=today_utc() + timedelta(days=12))

    def boom(*args, **kwargs):
        raise RuntimeError("rule failed")

    monkeypatch.setattr(suggestion_inbox, "evaluate", boom)
    assert suggestions.weekly(db) >= 0
    db.commit()
    assert db.query(Suggestion).count() == 0


def test_the_weekly_digest_still_works_the_checks_out_once(db, make_asset, monkeypatch):
    make_asset(name="Once warranty", warranty_end=today_utc() + timedelta(days=12))
    calls = []
    real = suggestions._all
    monkeypatch.setattr(suggestions, "_all", lambda *a, **k: calls.append(1) or real(*a, **k))
    suggestions.weekly(db)
    assert len(calls) == 1
    assert _open(db, "warranty")


# ------------------------------------------------------------------ person erasure (#498)
def test_erasure_scrubs_the_inbox(db, make_asset):
    from app.collaboration.services import person_data
    from app.platform.services.pseudonymise import ident_of, run_scrubs

    gone = User(email="erase.me@example.test", display_name="Erin Erasable", role="viewer", is_active=False)
    db.add(gone)
    db.commit()
    server = make_asset(name="Erasure server")
    resolved = Suggestion(company_id=_first_company(db), rule_key="warranty", fingerprint="warranty:asset:1",
                          entity_type="asset", entity_id=server.id, title="Warranty ending", rationale="",
                          status="dismissed", resolved_by="erase.me@example.test",
                          dismiss_reason="Asked erase.me@example.test")
    db.add(resolved)
    db.commit()
    kind = next(k for k in person_data.KINDS if k.key == "suggestions")
    ident = ident_of(db, gone)
    assert {r.id for r in db.query(Suggestion).filter(kind.where(ident))} == {resolved.id}
    run_scrubs(db, ident, (kind,))
    db.commit()
    db.expire_all()
    after = db.get(Suggestion, resolved.id)
    assert after.resolved_by == ident.token_email and "erase.me@example.test" not in after.dismiss_reason
