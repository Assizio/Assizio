"""Decisions for an operational finding. Storage and authorisation belong to the caller."""
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Ticket:
    reference: str
    url: str
    owner: str
    state: str
    at: datetime

    def __post_init__(self):
        if self.at.tzinfo:
            object.__setattr__(self, "at", self.at.astimezone(timezone.utc).replace(tzinfo=None))
        link = urlsplit(self.url)
        if (not self.reference.strip() or len(self.reference) > 100 or len(self.url) > 500 or not self.owner.strip()
                or len(self.owner) > 200
                or link.scheme != "https" or not link.hostname or link.username is not None
                or "\\" in self.url or any(c.isspace() for c in self.url)
                or self.state not in {"open", "pending", "resolved", "closed"}):
            raise ValueError("Check the ticket reference, HTTPS address and state.")


@dataclass(frozen=True)
class Event:
    action: str
    actor: str
    at: datetime
    reason: str
    owner: int | None
    state: str
    ticket: Ticket | None = None
    until: date | None = None


@dataclass(frozen=True)
class Case:
    state: str = "open"
    owner: int | None = None
    ticket: Ticket | None = None
    until: date | None = None
    revision: int = 0

    def decide(self, action, *, actor, at, reason, revision, owner=None, until=None,
               ticket=None, cleared=False):
        """Return the new snapshot and one history event. An identical ticket replay is a no-op."""
        if revision != self.revision:
            raise ValueError("This case has changed. Review it again.")
        reason = reason.strip()
        if not actor.strip() or not reason or len(reason) > 300:
            raise ValueError("Record the operator and a reason of up to 300 characters.")
        closed = self.state in {"resolved", "dismissed"}
        changes = {}
        if action == "ticket":
            if not isinstance(ticket, Ticket):
                raise ValueError("A ticket update is required.")
            if self.ticket == ticket:
                return self, None
            if self.ticket and (ticket.reference != self.ticket.reference or ticket.at <= self.ticket.at):
                raise ValueError("Review the current reference and last ticket update.")
            changes["ticket"] = ticket
        elif action == "ticket_failed":
            pass  # Record the failure without replacing the last successful update.
        elif action == "reopen" and closed:
            changes.update(state="open", until=None)
        elif closed:
            raise ValueError("Reopen the case first.")
        elif action == "assign" and type(owner) is int and owner > 0:
            changes.update(owner=owner)
        elif action == "unassign":
            changes.update(owner=None)
            if self.state == "investigating":
                changes.update(state="open")
        elif action == "investigate" and self.owner:
            changes.update(state="investigating", until=None)
        elif action == "snooze" and until and until > at.date():
            changes.update(state="snoozed", until=until)
        elif action == "dismiss":
            changes.update(state="dismissed", until=None)
        elif action in {"resolve", "auto_resolve"} and cleared is True:
            changes.update(state="resolved", until=None)
        else:
            raise ValueError("Check the action, owner, snooze date or evidence that the finding has cleared.")
        result = replace(self, revision=revision + 1, **changes)
        return result, Event(action, actor, at, reason, result.owner, result.state, result.ticket, result.until)
