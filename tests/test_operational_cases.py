"""Signed-in case journey and automatic closure, using synthetic local repairs."""
from lxml.html import document_fromstring

from tests.html_query import one, text
from app.models import CaseEvent, Suggestion, today_utc, utcnow
from tests.test_lifecycle_checks import _modules, _open, _repair, _run


def test_operational_case_journey(admin_client, db, make_asset):
    _modules(db, repairs=True)
    repair = _repair(db, make_asset(name="Repair journey"), 35)
    _run(db)
    row, = _open(db, "repair_overdue")
    ident = row.id

    def submit(action, revision, **extra):
        result = admin_client.post(f"/suggestions/inbox/{ident}/case", data={
            "csrf_token": admin_client.csrf_token, "action": action, "revision": revision,
            "reason": "Checked with the workshop", **extra})
        assert result.status_code == 303
        db.expire_all()
        return db.get(Suggestion, ident)

    assert submit("assign", 0).case_owner_id
    assert submit("investigate", 0).case_revision == 1
    stale = {"csrf_token": admin_client.csrf_token, "case_revision": "0"}
    for name in ("snooze", "dismiss"):
        assert admin_client.post(f"/suggestions/inbox/{ident}/{name}", data=stale).status_code == 303
        db.expire_all()
        assert db.get(Suggestion, ident).status == "pending"
    assert submit("investigate", 1).investigating
    ticket = dict(reference="INC-42", url="https://desk.example.test/tickets/42",
                  owner="Support", state="closed", updated="2026-12-10T12:00")
    assert submit("ticket", 2, **ticket).status == "pending"
    assert submit("ticket", 2, **ticket).case_revision == 3
    assert submit("resolve", 3).status == "pending"
    html = admin_client.get("/suggestions").text
    case = one(document_fromstring(html).xpath("//*[@id=$key]", key=f"inbox-{ident}"), "investigating case")
    assert "Investigating" in text(case)
    link = one(case.xpath(".//a[@href='https://desk.example.test/tickets/42']"), "case ticket")
    assert text(link) == "INC-42"
    repair.closed_at, repair.outcome, repair.returned_on = utcnow(), "repaired", today_utc()
    db.commit()
    assert submit("resolve", 3).status == "accepted"
    assert submit("reopen", 4).status == "pending"
    _run(db)
    events = db.query(CaseEvent).filter_by(suggestion_id=ident).order_by(CaseEvent.revision).all()
    assert [e.action for e in events] == ["assign", "investigate", "ticket", "resolve", "reopen", "auto_resolve"]
    assert all(e.at and e.actor and e.reason for e in events)
    assert "The rule no longer found" in admin_client.get("/suggestions?view=resolved").text
