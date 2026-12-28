"""Subject access and erasure retain the case timeline and the evidence behind decisions."""

from datetime import datetime

from app.collaboration.services import operational_cases
from app.collaboration.services.case_workflow import Ticket
from app.models import CaseEvent, EntityLink, FreshserviceReference, RelationshipDecision, User
from app.platform.services.pseudonymise import ident_of, section_of
from app.register.services import person_erasure
from tests.helpers_collector_foundation import _connection  # noqa: F401
from tests.helpers_observed_rules import _admin  # noqa: F401
from tests.helpers_suggestions_inbox_ui import _risk  # noqa: F401


def _rows(db, ident, key):
    kind = next(k for k in person_erasure.ALL_KINDS if k.key == key)
    section = section_of(db, ident, kind)
    return [dict(zip(section.headers, row)) for row in section.rows]


def _person(db):
    person = User(email="riley@example.test", display_name="Riley Morgan", role="viewer")
    db.add(person)
    db.flush()
    return person


def test_case_history_export_and_erasure(db, make_asset):
    case = _risk(db, make_asset())
    person = _person(db)
    admin = _admin(db)
    address, name = person.email, person.display_name
    at = datetime(2026, 12, 7, 10)
    record = operational_cases.record
    record(db, case, address.upper(), at, "investigate", f"Checked by {name}")
    record(db, case, admin.email, at, "ticket_failed", f"Contact {address.upper()}")
    record(db, case, admin.email, at, "ticket", "Linked", Ticket("T1", "https://desk.test/1", address, "open", at))
    record(db, case, admin.email, at, "ticket", "Updated", Ticket("T1", "https://desk.test/1", name, "pending", at))
    record(db, case, admin.email, at, "investigate", "Unrelated")
    case.case_owner_id = person.id
    record(db, case, admin.email, at, "assign", "Assigned")
    db.flush()

    ident = ident_of(db, person)
    events = _rows(db, ident, "case_events")
    assert [e["revision"] for e in events] == ["1", "2", "3", "4", "6"]
    assert events[0]["actor"] == address.upper() and address in events[2]["ticket"]
    assert [r["id"] for r in _rows(db, ident, "suggestions")] == [str(case.id)]
    result = person_erasure.erase(db, person, admin)
    db.flush()
    db.expire_all()

    history = db.query(CaseEvent).filter_by(suggestion_id=case.id).order_by(CaseEvent.revision).all()
    assert [e.revision for e in history] == list(range(1, 7))
    assert all(e.at == at and e.state == "open" for e in history)
    assert history[0].actor == person.email == f"erased-{result.ref}@erased.invalid"
    assert history[0].reason == f"Checked by {person.display_name}"
    assert history[1].reason == f"Contact {person.email}"
    assert history[2].ticket == {"reference": "T1", "url": "https://desk.test/1", "owner": person.email,
                                 "state": "open", "at": at.isoformat()}
    assert history[3].ticket["owner"] == person.display_name
    assert history[4].reason == "Unrelated" and all(e.actor == admin.email for e in history[1:])
    assert history[5].owner_id == case.case_owner_id == person.id
    assert case.case_revision == 6 and result.counts["case_events"] > 0


def test_review_and_undo_copies_use_the_same_token(db, make_asset):
    client, server = make_asset(), make_asset()
    person = _person(db)
    admin = _admin(db)
    connection = _connection(db, "freshservice")
    connection.enabled = False
    decision = RelationshipDecision(company_id=client.company_id, client_id=client.id, server_id=server.id,
                                    actor_id=admin.id, revision=1, state="cancelled", action="withdraw",
                                    threshold=5, window_days=14, evidence_ids=["fact"],
                                    snapshot={"proposals": [[23, "pending", person.email, None, "2026-12-07"]]})
    link = EntityLink(company_id=client.company_id, source_type="asset", source_id=client.id,
                      target_type="asset", target_id=server.id, relationship_type="depends_on", origin="manual",
                      metadata_json={"verified_by": person.id, "reason": f"Checked by {person.display_name}"})
    review = FreshserviceReference(company_id=connection.company_id, integration_id=connection.id,
                                   kind="request", local_id=1, external_id="REQ1",
                                   detail={"decision": "approved", "reviews": [{"reviewer": person.display_name}]})
    db.add_all([decision, link, review])
    db.flush()
    ident = ident_of(db, person)
    for key in ("relationship_decisions", "relationship_reviews", "freshservice_references"):
        assert len(_rows(db, ident, key)) == 1
    person_erasure.erase(db, person, admin)
    db.flush()
    db.expire_all()
    assert decision.snapshot["proposals"][0][2] == person.email
    assert decision.evidence_ids == ["fact"] and decision.revision == 1
    assert link.metadata_json == {"verified_by": person.id, "reason": f"Checked by {person.display_name}"}
    assert review.detail == {"decision": "approved", "reviews": [{"reviewer": person.display_name}]}
