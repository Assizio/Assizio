"""Company, reviewer and evidence fixtures for periodic reviews (#571).

Core's tests. Those that need ee/ are in ee/tests/test_access_reviews.py.
"""

import csv
from dataclasses import replace
from datetime import datetime, timedelta
from io import StringIO

import pytest
from fastapi import HTTPException

from app.models import AccessLimit, ApiToken, Company, CustomRole, ServiceAccount, Tag, User
from app.platform.services import access, service_accounts
from app.platform.services.access_reviews import (
    Review, decide, evidence_csv, person_subject, review_company, unassigned_service,
)


NOW = datetime(2026, 12, 12, 10, 17)


NEXT = NOW.date() + timedelta(days=90)


@pytest.fixture
def reviewer(db):
    actor = db.query(User).filter_by(email="admin@example.test").one()
    actor.is_owner = True
    db.flush()
    access.install(db, actor)
    return actor


@pytest.fixture
def person(db, reviewer):
    role = CustomRole(name="Buyer", name_key="buyer",
                      permissions={"areas": {"assets": "view", "people": "unknown"}, "actions": ["see_reports"]})
    tag = Tag(name="Infra", name_key="infra")
    db.add_all([role, tag])
    db.flush()
    user = User(email="buyer@example.test", display_name="=Buyer", company_id=reviewer.company_id,
                role="custom", custom_role_id=role.id, password_hash="private-fixture")
    db.add(user)
    db.flush()
    db.add(AccessLimit(user_id=user.id, tag_id=tag.id))
    db.flush()
    return user


def decision(db, actor, row, **changes):
    values = dict(owner_id=actor.id, outcome="retain", reason="Restricted note", next_review=NEXT, now=NOW)
    return decide(db, actor, row, **{**values, **changes})


@pytest.mark.parametrize("outcome", ["retain", "change", "remove"])
def test_decisions_preserve_access_and_capture_dated_evidence(db, reviewer, person, outcome):
    pending = Review(person_subject(db, person))
    assert pending.flags(NOW.date()) == ("Unassigned", "Date missing", "Never used")
    assert pending.subject.permissions[:3] == ("Custom", "Assets (view)", "See reports")
    assert pending.subject.permissions[3].startswith("Permitted tag IDs ")
    done = decision(db, reviewer, pending, outcome=outcome)
    assert done.previous.reason == "Restricted note"
    assert done.previous.subject == pending.subject
    assert not done.outstanding(NOW.date())
    assert "Due today" in done.flags(NEXT) and done.outstanding(NEXT)
    assert "Overdue" in done.flags(NEXT + timedelta(days=1))
    assert person.role == "custom" and person.is_active and not db.dirty
    other = Review(person_subject(db, reviewer))
    report = evidence_csv(db, reviewer, reviewer.company_id, [other, done], NOW)
    assert "Restricted note" not in report and "private-fixture" not in report
    first, second = csv.DictReader(StringIO(report.lstrip("\ufeff")))
    assert first["Outstanding"] == "Yes" and first["Last decision"] == ""
    assert second["Outstanding"] == "No" and second["Name"] == "'=Buyer"
    assert second["Last decision"] == outcome and second["Reviewer ID"] == str(reviewer.id)
    assert second["Exported UTC"] == second["Reviewed UTC"] == NOW.isoformat()


def test_legacy_service_needs_explicit_assignment_without_inheriting_its_creator(db, reviewer):
    service = ServiceAccount(name="Importer", role="viewer", created_by=reviewer.id)
    db.add(service)
    db.flush()
    for i, (scopes, active, days) in enumerate([
        (["read", "assets:update"], True, 1), (["assets:create"], False, 1), (["assets:retire"], True, 0),
    ]):
        db.add(ApiToken(service_account_id=service.id, token_sha256=f"{i:064d}", name="private-fixture",
                        scopes=scopes, is_active=active, expires_at=NOW + timedelta(days=days), last_used_at=NOW))
    db.flush()
    row = Review(unassigned_service(db, reviewer, service.id, NOW))
    assert row.subject.company_id is None and row.owner_id is None
    assert row.subject.last_used_at == NOW
    assert row.subject.permissions == ("Viewer", "Read the register", "No inventory grant")
    assert "private-fixture" not in repr(row)
    with pytest.raises(ValueError, match="company"):
        decision(db, reviewer, row)
    with pytest.raises(HTTPException):
        evidence_csv(db, reviewer, reviewer.company_id, [row], NOW)
    service.role = "editor"
    assert unassigned_service(db, reviewer, service.id, NOW).permissions == (
        "Editor", "Change assets", "Read the register", "No inventory grant")
    service.is_active = False
    assert not unassigned_service(db, reviewer, service.id, NOW).active
    principal = service_accounts.principal(db, service)
    access.install(db, principal)
    with pytest.raises(HTTPException):
        review_company(db, principal, reviewer.company_id)
    reviewer.is_owner = False
    access.install(db, reviewer)
    with pytest.raises(HTTPException):
        unassigned_service(db, reviewer, service.id, NOW)


def test_reviewer_scope_precedes_any_results(db, reviewer, person):
    other = Company(name="Second", name_key="second")
    db.add(other)
    db.flush()
    company = reviewer.company_id
    assert review_company(db, reviewer, other.id) == other.id
    row = Review(person_subject(db, reviewer))
    reviewer.is_owner = False
    db.flush()
    with pytest.raises(HTTPException):
        review_company(db, reviewer, other.id)
    with pytest.raises(HTTPException):
        decision(db, reviewer, row)
    with pytest.raises(HTTPException):
        evidence_csv(db, reviewer, company, [replace(row, subject=replace(row.subject, company_id=other.id,
                                                                           owner_only=False))], NOW)
    access.install(db, person)
    with pytest.raises(HTTPException):
        review_company(db, reviewer, company)
    for tags in (frozenset(), frozenset({1})):
        access.install(db, reviewer)
        db.info[access.INFO_KEY] = tags
        with pytest.raises(HTTPException):
            evidence_csv(db, reviewer, company, [], NOW)
    access.install(db, reviewer)
    for role in ("staff", "viewer", "editor"):
        reviewer.role = role
        with pytest.raises(HTTPException):
            review_company(db, reviewer, company)


def test_invalid_decision_and_history_are_refused(db, reviewer, person):
    foreign = Company(name="Other", name_key="other")
    db.add(foreign)
    db.flush()
    owner = User(email="other@example.test", display_name="Other", company_id=foreign.id)
    db.add(owner)
    db.flush()
    row = Review(person_subject(db, person))
    for invalid in (dict(reason="  "), dict(reason="a" * 501), dict(outcome="approve"), dict(owner_id=True),
                    dict(owner_id=owner.id), dict(next_review=NOW.date())):
        with pytest.raises(ValueError):
            decision(db, reviewer, row, **invalid)
    done = decision(db, reviewer, row)
    with pytest.raises(ValueError, match="different record"):
        evidence_csv(db, reviewer, reviewer.company_id, [replace(done, subject=person_subject(db, reviewer))], NOW)
    person.is_active = False
    db.flush()
    with pytest.raises(ValueError, match="active owner"):
        decision(db, reviewer, row, owner_id=person.id)
