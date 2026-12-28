"""The authorised workbook identifies the person's own role at each decision (#840)."""
from datetime import date, datetime

from app.models import AccessDecision, AccessReview, User
from app.register.services import person_erasure
from tests.test_lookups import _workbook


def _export(client, person, expected_count):
    response = client.post(f"/people/{person.id}/export", data={"csrf_token": client.csrf_token})
    assert response.status_code == 200
    book = _workbook(response.content)
    title = "Access review decisions"
    assert [title, str(expected_count)] in book["About this export"]
    sheets = [rows for name, rows in book.items() if name.endswith(title)]
    if not expected_count:
        assert not sheets
        return []
    [rows] = sheets
    assert rows[0] == ["id", "review_id", "revision", "outcome", "reviewed_at", "next_review",
                       "reviewer", "owner", "subject"]
    return rows[1:]


def test_access_decision_export_preserves_history_without_exposing_other_people(admin_client, db):
    reviewer = db.query(User).filter_by(email="admin@example.test").one()
    subject, owner, unrelated = [
        User(email=f"{name}@example.test", display_name=name, role="viewer")
        for name in ("Subject", "Owner", "Unrelated")
    ]
    db.add_all([subject, owner, unrelated])
    db.flush()
    when, due = datetime(2026, 12, 14, 9), date(2027, 3, 14)
    review = AccessReview(company_id=subject.company_id, kind="person", subject_id=subject.id,
                          owner_id=owner.id, next_review=due)
    # A different kind of subject can have the same numeric ID as an unrelated person.
    service = AccessReview(company_id=subject.company_id, kind="service", subject_id=unrelated.id,
                           owner_id=reviewer.id, next_review=due)
    db.add_all([review, service])
    db.flush()

    def decide(profile, outcome):
        decision = AccessDecision(review_id=profile.id, revision=profile.revision, reviewer_id=reviewer.id,
                                  owner_id=profile.owner_id, outcome=outcome, reviewed_at=when, next_review=due,
                                  purpose="Restricted purpose", reason=unrelated.email, permissions=["Private"])
        db.add(decision)
        db.flush()
        return [str(decision.id), str(profile.id), str(profile.revision), outcome, str(when), str(due)]

    first = decide(review, "change")
    review.owner_id = subject.id
    db.flush()
    second = decide(review, "retain")
    other = decide(service, "remove")
    db.commit()

    assert _export(admin_client, reviewer, 3) == [
        first + ["Yes", "No", "No"], second + ["Yes", "No", "No"], other + ["Yes", "Yes", "No"]]
    assert _export(admin_client, owner, 1) == [first + ["No", "Yes", "No"]]
    assert _export(admin_client, subject, 2) == [
        first + ["No", "No", "Yes"], second + ["No", "Yes", "Yes"]]
    assert _export(admin_client, unrelated, 0) == []

    person_erasure.erase(db, owner, reviewer)
    db.flush()
    db.expire_all()
    assert db.query(AccessDecision).count() == 3
    original = db.get(AccessDecision, int(first[0]))
    assert original.owner_id == owner.id and original.reason == unrelated.email
    assert original.purpose == "Restricted purpose" and original.permissions == ["Private"]
