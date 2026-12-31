"""Accept, Edit & Accept, dismiss and snooze (3.12.0, issue #522 Phase 3, Slice 3C):
app/collaboration/services/suggestion_actions.py.

Checked here: the governance fields change in one transaction with audit entries (source "ai_suggestion"), accepted
links persist as manual edges connectors never overwrite, read-only Thin Mirror and connector fields are refused with
SuggestionForbidden (403), a suggestion in another company is not found, and nothing changes when anything is
refused."""
from __future__ import annotations

import pytest

from app.collaboration.services import suggestion_actions, suggestions
from app.collaboration.services.suggestion_actions import (
    SuggestionActionError,
    SuggestionConflict,
    SuggestionForbidden,
    SuggestionNotFound,
    accept_suggestion,
    dismiss_suggestion,
    snooze_suggestion,
)
from app.register.services import tags
from app.models import (
    Asset,
    AuditEvent,
    BusinessApplication,
    BusinessApplicationAsset,
    Company,
    EntityLink,
    Suggestion,
    Team,
    User,
    today_utc,
)
from app.platform.services import entitlements
from tests import paid_rows


@pytest.fixture(autouse=True)
def _entitled_intelligence():
    state = entitlements.EntitlementState(
        edition="commercial",
        modules=frozenset({entitlements.INTELLIGENCE, entitlements.IDENTITY}),
    )
    with entitlements.bind(state):
        yield


def _admin(db) -> User:
    return db.query(User).filter_by(email="admin@example.test").one()


def _team(db, name="Finance") -> Team:
    team = Team(name=name, name_key=name.lower(), source="manual")
    db.add(team)
    db.commit()
    return team


def _proposal(db, entity_type, entity, changes, **kw) -> Suggestion:
    row = Suggestion(company_id=entity.company_id, tier="ai_enrichment", rule_key="ai_entity_enrichment",
                     fingerprint=f"ai_entity_enrichment:{entity_type}:{entity.id}", severity="info",
                     entity_type=entity_type, entity_id=entity.id, title="Proposed owner team",
                     rationale="Hostname prefix FIN-", proposed_changes_json=changes, confidence=0.8,
                     evidence_json={"field_confidence": {k: 0.8 for k in changes}}, **kw)
    db.add(row)
    db.commit()
    return row


def _second_company(db) -> Company:
    company = Company(name="Other Ltd", name_key="other ltd")
    db.add(company)
    db.commit()
    return company


# ------------------------------------------------------------------ accept
def test_accept_updates_governance_fields_with_audit(db, make_asset):
    finance = _team(db)
    asset = make_asset(name="FIN-1", classification=None, criticality=None)
    app = BusinessApplication(name="Ledger", name_key="ledger", company_id=asset.company_id)
    db.add(app)
    db.commit()
    row = _proposal(db, "asset", asset, {"owner_team": "finance", "criticality": 3,
                                         "data_classification": "Confidential", "processes_pii": True,
                                         "suggested_business_app_id": app.id})
    admin = _admin(db)
    accept_suggestion(db, row.id, admin)
    db.commit()
    db.expire_all()
    asset = db.get(Asset, asset.id)
    assert (asset.owner_group, asset.criticality, asset.classification, asset.contains_personal_data) == \
        (finance.name, 3, "Confidential", True)
    assert db.query(BusinessApplicationAsset).filter_by(asset_id=asset.id, application_id=app.id).count() == 1
    row = db.get(Suggestion, row.id)
    assert row.status == "accepted" and row.resolved_by == admin.email and row.resolved_at is not None
    update = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=asset.id, action="update").one()
    assert update.actor == admin.email and update.changes["source"] == [None, "ai_suggestion"]
    assert update.changes["criticality"] == [None, 3] and update.changes["business_application"] == [None, "Ledger"]
    accepted = db.query(AuditEvent).filter_by(entity_type="suggestion", entity_id=row.id, action="accept").one()
    assert accepted.changes["status"] == ["pending", "accepted"]


def test_edit_and_accept_applies_the_persons_values_and_skips_blanks(db, make_asset):
    _team(db, "Finance")
    ops = _team(db, "Operations")
    owner = User(email="owner@example.test", display_name="Owner", role="editor", is_active=True)
    db.add(owner)
    db.commit()
    app = BusinessApplication(name="Payroll", name_key="payroll")
    db.add(app)
    db.commit()
    row = _proposal(db, "business_app", app, {"owner_team": "Finance", "criticality": 4, "processes_pii": True})
    accept_suggestion(db, row.id, _admin(db), {"owner_team": "Operations", "criticality": "", "owner_id": owner.id,
                                               "processes_pii": False})
    db.commit()
    db.expire_all()
    app = db.get(BusinessApplication, app.id)
    assert (app.owner_team_id, app.criticality, app.owner_id, app.processes_pii) == (ops.id, None, owner.id, False)
    row = db.get(Suggestion, row.id)
    assert row.evidence_json["accepted"]["edited"] == ["owner_id", "owner_team", "processes_pii"]
    event = db.query(AuditEvent).filter_by(entity_type="business_application", entity_id=app.id).one()
    assert event.changes["owner_team_id"] == [None, ops.id] and event.changes["source"] == [None, "ai_suggestion"]


def test_accepted_links_persist_as_manual_edges(db, make_asset):
    asset = make_asset(name="SRV-1")
    db_server = make_asset(name="SRV-DB")
    row = _proposal(db, "asset", asset, {"suggested_links": [
        {"target_type": "asset", "target_id": db_server.id, "relationship_type": "depends_on", "confidence": 0.7},
        {"target_type": "asset", "target_id": db_server.id, "relationship_type": "hosted_on", "confidence": 0.4}]})
    accept_suggestion(db, row.id, _admin(db), {"suggested_links": [0]})
    db.commit()
    [edge] = db.query(EntityLink).filter_by(source_type="asset", source_id=asset.id).all()
    assert (edge.target_id, edge.relationship_type, edge.origin, edge.status) == \
        (db_server.id, "depends_on", "manual", "active")
    assert edge.metadata_json["source"] == "ai_suggestion" and edge.metadata_json["suggestion_id"] == row.id


@pytest.mark.parametrize("field", ["hostname", "os_name", "ip_addresses", "end_date", "name", "serial_number",
                                   "lifecycle_stage"])
def test_read_only_and_unlisted_fields_are_refused_with_403(db, make_asset, field):
    asset = make_asset(name="FIN-2", classification=None, os_name="Windows 11")
    row = _proposal(db, "asset", asset, {"criticality": 2})
    with pytest.raises(SuggestionForbidden) as caught:
        accept_suggestion(db, row.id, _admin(db), {field: "patched"})
    assert caught.value.status == 403
    if field in suggestion_actions.READ_ONLY_FIELDS:
        assert "read-only" in str(caught.value)
    db.rollback()
    db.expire_all()
    assert db.get(Asset, asset.id).criticality is None and db.get(Suggestion, row.id).status == "pending"


def test_a_proposal_carrying_a_read_only_field_is_refused(db, make_asset):
    asset = make_asset(name="FIN-3", os_name="Windows 11")
    row = _proposal(db, "asset", asset, {"criticality": 2, "os_name": "Linux"})
    with pytest.raises(SuggestionForbidden):
        accept_suggestion(db, row.id, _admin(db))
    db.rollback()
    assert db.get(Asset, asset.id).os_name == "Windows 11" and db.get(Asset, asset.id).criticality is None


def test_a_contract_target_is_read_only(db, make_contract):
    contract = make_contract()
    row = Suggestion(company_id=contract.company_id, tier="ai_enrichment", rule_key="ai_entity_enrichment",
                     fingerprint=f"ai_entity_enrichment:contract:{contract.id}", severity="info",
                     entity_type="contract", entity_id=contract.id, title="x", proposed_changes_json={"criticality": 2})
    db.add(row)
    db.commit()
    with pytest.raises(SuggestionForbidden):
        accept_suggestion(db, row.id, _admin(db))


def test_an_invalid_value_changes_nothing(db, make_asset):
    asset = make_asset(name="FIN-4", classification=None, criticality=None)
    row = _proposal(db, "asset", asset, {"criticality": 3, "owner_team": "No Such Team"})
    with pytest.raises(SuggestionActionError) as caught:
        accept_suggestion(db, row.id, _admin(db))
    assert caught.value.status == 400
    db.rollback()
    db.expire_all()
    assert db.get(Asset, asset.id).criticality is None and db.get(Suggestion, row.id).status == "pending"
    assert db.query(AuditEvent).filter_by(entity_type="asset", entity_id=asset.id, action="update").count() == 0


def test_cross_tenant_access_is_rejected(db, make_asset):
    other = _second_company(db)
    asset = make_asset(name="OTHER-1", company_id=other.id, classification=None)
    row = _proposal(db, "asset", asset, {"criticality": 2})
    home = db.query(Company.id).order_by(Company.id).first()[0]
    # A system action skips the check of what a person may see.
    for action in (lambda: accept_suggestion(db, row.id, _admin(db), company_ids=[home]),
                   lambda: accept_suggestion(db, row.id, "system", company_ids=[home]),
                   lambda: dismiss_suggestion(db, row.id, _admin(db), company_ids=[home]),
                   lambda: snooze_suggestion(db, row.id, _admin(db), company_ids=[home])):
        with pytest.raises(SuggestionNotFound):
            action()
    assert db.get(Asset, asset.id).criticality is None


@pytest.mark.parametrize("status, changes", [
    ("pending", {"criticality": 2}), ("pending", {}), ("snoozed", {"criticality": 2}),
    ("accepted", {"criticality": 2}), ("dismissed", {"criticality": 2}), ("auto_resolved", {"criticality": 2}),
])
def test_hidden_suggestion_has_the_same_result_as_a_missing_one(db, make_asset, status, changes):
    asset = make_asset(criticality=None)
    row = _proposal(db, "asset", asset, changes, status=status)
    editor = User(email="limited@example.test", display_name="Limited", role="editor", is_active=True)
    db.add(editor)
    admin = _admin(db)
    north = tags.create_tag(db, "North", admin.email)
    paid_rows.set_limits(db, [north.id], admin.email, user=editor)
    db.commit()

    for action in (accept_suggestion, dismiss_suggestion, snooze_suggestion):
        with pytest.raises(SuggestionNotFound) as missing:
            action(db, -1, editor)
        with pytest.raises(SuggestionNotFound) as hidden:
            action(db, row.id, editor)
        assert hidden.value.status == missing.value.status == 404
        assert str(hidden.value) == str(missing.value)

    db.commit()
    db.refresh(row)
    db.refresh(asset)
    assert row.status == status and row.resolved_by is None and row.snoozed_until is None
    assert asset.criticality is None
    assert not db.query(AuditEvent).filter_by(entity_type="suggestion", entity_id=row.id).count()

    # Once the asset is visible, the same editor gets the ordinary state-specific outcome.
    assert tags.apply_form_tags(db, asset, "North") == []
    db.commit()
    if status not in ("pending", "snoozed"):
        for action in (accept_suggestion, dismiss_suggestion, snooze_suggestion):
            with pytest.raises(SuggestionConflict):
                action(db, row.id, editor)
    elif not changes:
        with pytest.raises(SuggestionActionError, match="no proposed changes"):
            accept_suggestion(db, row.id, editor)
    else:
        assert accept_suggestion(db, row.id, editor).status == "accepted"
        assert asset.criticality == 2


def test_a_record_moved_to_another_company_is_not_changed(db, make_asset):
    other = _second_company(db)
    asset = make_asset(name="MOVED", classification=None)
    row = _proposal(db, "asset", asset, {"criticality": 2})
    asset.company_id = other.id
    db.commit()
    for actor in (_admin(db), "system"):
        with pytest.raises(SuggestionNotFound):
            accept_suggestion(db, row.id, actor)
    assert db.get(Asset, asset.id).criticality is None


def test_a_cross_company_business_app_link_is_refused(db, make_asset):
    other = _second_company(db)
    asset = make_asset(name="FIN-5")
    foreign = BusinessApplication(name="Foreign", name_key="foreign", company_id=other.id)
    db.add(foreign)
    db.commit()
    row = _proposal(db, "asset", asset, {"suggested_business_app_id": foreign.id})
    with pytest.raises(SuggestionActionError):
        accept_suggestion(db, row.id, _admin(db))
    db.rollback()
    assert db.query(BusinessApplicationAsset).count() == 0


def test_a_viewer_may_not_accept(db, make_asset):
    viewer = User(email="viewer@example.test", display_name="Viewer", role="viewer", is_active=True)
    db.add(viewer)
    asset = make_asset(name="FIN-6", classification=None)
    row = _proposal(db, "asset", asset, {"criticality": 2})
    with pytest.raises(SuggestionForbidden):
        accept_suggestion(db, row.id, viewer)


def test_accepting_twice_is_a_conflict(db, make_asset):
    asset = make_asset(name="FIN-7", classification=None)
    row = _proposal(db, "asset", asset, {"criticality": 2})
    accept_suggestion(db, row.id, _admin(db))
    db.commit()
    with pytest.raises(SuggestionConflict):
        accept_suggestion(db, row.id, _admin(db))


# ------------------------------------------------------------------ dismiss and snooze
def test_dismiss_records_who_and_why(db, make_asset):
    asset = make_asset(name="FIN-8")
    row = _proposal(db, "asset", asset, {"criticality": 2})
    suggestions.dismiss_suggestion(db, row.id, _admin(db), "  Wrong team  ")
    db.commit()
    row = db.get(Suggestion, row.id)
    assert (row.status, row.dismiss_reason, row.resolved_by) == ("dismissed", "Wrong team", "admin@example.test")
    assert db.query(AuditEvent).filter_by(entity_type="suggestion", entity_id=row.id, action="dismiss").count() == 1
    assert db.get(Asset, asset.id).criticality is None


def test_snooze_hides_it_for_thirty_days(db, make_asset):
    asset = make_asset(name="FIN-9")
    row = _proposal(db, "asset", asset, {"criticality": 2})
    suggestions.snooze_suggestion(db, row.id, _admin(db))
    db.commit()
    row = db.get(Suggestion, row.id)
    assert row.status == "snoozed" and (row.snoozed_until - today_utc()).days == 30
    with pytest.raises(SuggestionActionError):
        snooze_suggestion(db, row.id, _admin(db), days=0)


def test_legacy_checks_are_dismissed_on_the_suggestions_page(db, make_asset):
    asset = make_asset(name="OLD-1")
    row = Suggestion(company_id=asset.company_id, tier="deterministic", rule_key="warranty",
                     fingerprint=f"warranty:asset:{asset.id}", severity="medium", entity_type="asset",
                     entity_id=asset.id, title="Warranty ends soon")
    db.add(row)
    db.commit()
    dismiss_suggestion(db, row.id, _admin(db), reason="Accepted warranty risk")
    db.commit()
    assert db.get(Suggestion, row.id).status == "dismissed"


def test_the_allowlist_never_names_a_read_only_field():
    for fields in suggestion_actions.GOVERNANCE_FIELDS.values():
        assert not set(fields) & suggestion_actions.READ_ONLY_FIELDS
        assert not set(fields.values()) & suggestion_actions.READ_ONLY_FIELDS
