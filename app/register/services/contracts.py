"""Read-only rules for synced contracts (3.10.0, issue #520 Slice 1B).

A contract synced from a specialist tool (``source_system`` other than "manual") is a thin mirror: the tool owns its
name, kind, reference, dates, notice period, auto-renewal, cost, currency and status, and the sync is the only thing
that changes them. The register keeps its own governance on the same record: the supplier link, the owner, the
quantity, the internal notes and the asset links stay editable. A synced contract is never deleted; when it leaves the
tool the sync marks it ``stale``.

The rule is enforced below the pages: an ORM hook on ``Contract`` (app/register/models.py) refuses a change to a
source field, or a delete, of a synced contract outside a sync, whichever route or service attempts it. The routes
check first with ``ensure_source_unchanged`` and ``ensure_deletable`` so a person gets a plain 403, and the app maps
any ``ReadOnlySyncedRecordError`` that still escapes to 403 (app/main.py).
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.orm import Session

from app.models import Contract

# The fields the tool owns on a synced contract. Supplier, owner, quantity and notes are the register's own.
SOURCE_FIELDS: tuple[str, ...] = (
    "name", "kind", "reference", "start_date", "end_date", "notice_days", "auto_renew", "annual_cost", "currency",
    "status",
)
# Where the record came from and how it stands: written only by the sync.
MIRROR_FIELDS: tuple[str, ...] = (
    "source_system", "external_id", "external_url", "external_vendor_id", "raw_vendor_name", "sync_status",
    "last_synced_at", "company_id",
)
GUARDED_FIELDS: tuple[str, ...] = SOURCE_FIELDS + MIRROR_FIELDS

SYNC_STATUSES = {"active": "Active", "stale": "Stale", "archived": "Archived"}
SOURCE_LABELS = {"manual": "Manual", "freshservice": "Freshservice"}

_SYNC_FLAG = "assizio_contract_sync"


class ReadOnlySyncedRecordError(Exception):
    """A change to a field the source tool owns, or a delete, on a synced contract. Answered with 403."""

    def __init__(self, contract: Contract | None, fields: tuple[str, ...] = (), delete: bool = False):
        source = SOURCE_LABELS.get(getattr(contract, "source_system", "") or "", "its source tool")
        if delete:
            message = f"This contract is synced from {source} and cannot be deleted here."
        else:
            named = ", ".join(field.replace("_", " ") for field in fields) or "its source fields"
            message = (f"This contract is synced from {source}: {named} can only change there. The supplier, owner, "
                       f"quantity, notes and linked assets stay editable here.")
        super().__init__(message)
        self.fields = fields
        self.delete = delete


def source_label(contract: Contract) -> str:
    return SOURCE_LABELS.get(contract.source_system, (contract.source_system or "").title())


@contextmanager
def syncing(db: Session) -> Iterator[None]:
    """Inside this block the session may change source fields of synced contracts: only the sync uses it."""
    previous = db.info.get(_SYNC_FLAG)
    db.info[_SYNC_FLAG] = True
    try:
        yield
    finally:
        if previous is None:
            db.info.pop(_SYNC_FLAG, None)
        else:
            db.info[_SYNC_FLAG] = previous


def in_sync(db: Session | None) -> bool:
    return bool(db is not None and db.info.get(_SYNC_FLAG))


def snapshot(contract: Contract) -> dict:
    """The guarded fields' values, to compare after a form was applied."""
    return {field: getattr(contract, field) for field in GUARDED_FIELDS}


def changed_fields(contract: Contract, before: dict) -> tuple[str, ...]:
    return tuple(field for field in GUARDED_FIELDS if field in before and getattr(contract, field) != before[field])


def ensure_source_unchanged(contract: Contract, before: dict) -> None:
    """Raise ReadOnlySyncedRecordError when ``contract`` was synced and a guarded field differs from ``before``."""
    was_synced = (before.get("source_system") or "manual") != "manual"
    if not was_synced:
        return
    changed = changed_fields(contract, before)
    if changed:
        raise ReadOnlySyncedRecordError(contract, changed)


def ensure_deletable(contract: Contract) -> None:
    if contract.is_synced:
        raise ReadOnlySyncedRecordError(contract, delete=True)
