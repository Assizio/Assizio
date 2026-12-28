"""Synthetic operational case and service desk lifecycle."""
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.collaboration.services.case_workflow import Case, Ticket

EXCHANGE = json.loads((Path(__file__).parent / "fixtures/freshservice_exchange.json").read_text())
NOW = datetime(2026, 12, 12, 9)


def step(case, action, **kwargs):
    return case.decide(action, at=NOW, actor="Operator", revision=case.revision,
                       reason="Repair checked", **kwargs)


def test_finding_to_verified_closure_and_recurrence():
    case, assigned = step(Case(), "assign", owner=4)
    case, started = step(case, "investigate")
    assert started.state == "investigating" and assigned.owner == 4
    tickets = [Ticket(**{**t, "at": datetime.fromisoformat(t["at"])}) for t in EXCHANGE["tickets"]]
    case, linked = step(case, "ticket", ticket=tickets[0])
    assert step(case, "ticket", ticket=tickets[0]) == (case, None)
    case, failed = step(case, "ticket_failed")
    assert failed.ticket == linked.ticket
    case, closed = step(case, "ticket", ticket=tickets[1])
    assert closed.ticket.state == "closed" and case.state == "investigating"
    with pytest.raises(ValueError):
        step(case, "ticket", ticket=tickets[0])
    with pytest.raises(ValueError):
        step(case, "resolve")
    case, resolved = step(case, "resolve", cleared=True)
    assert resolved.state == "resolved" and resolved.actor == "Operator" and resolved.at == NOW
    case, reopened = step(case, "reopen")
    assert reopened.reason == "Repair checked" and case.state == "open"
    case, automatic = step(case, "auto_resolve", cleared=True)
    assert automatic.state == "resolved"


def test_reminders_and_stale_decisions():
    case, event = step(Case(), "snooze", until=NOW.date() + timedelta(days=7))
    assert event.until == case.until and case.state == "snoozed"
    with pytest.raises(ValueError, match="changed"):
        case.decide("dismiss", actor="Other", at=NOW, reason="Duplicate", revision=0)
    case, dismissed = step(case, "dismiss")
    assert dismissed.until is None and case.state == "dismissed"
    with pytest.raises(ValueError):
        step(case, "snooze", until=NOW.date() + timedelta(days=1))
    with pytest.raises(ValueError):
        case.decide("reopen", actor="Other", at=NOW, reason=" ", revision=case.revision)
