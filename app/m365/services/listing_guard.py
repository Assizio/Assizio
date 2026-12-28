"""A Microsoft 365 listing that comes back empty is held once before it empties the register (3.7.0, issue #490
"Guard M365 and collector syncs against empty/partial listings retiring existing records"; docs/M365-DIRECTORY-SPEC.md).

A Graph hiccup or a changed permission can answer a listing with no rows and no error. Applying that would delete every
account or retire every site, app, agent or mailbox the register holds. The rule, the same for every listing:

- A listing with no rows, for a tenant the register already holds rows for, is not applied the first time. The import
  keeps what it has and says the listing was not read.
- The same empty answer on the next import of that tenant is believed: the register then follows it down to zero. A
  tenant that really has no shared mailboxes left reaches zero one import later.
- Any listing with rows, or a tenant with nothing held, clears the memory.

The memory is one ``app_settings`` row per tenant and listing (no schema change, no audit entry; machine state, not a
setting a person edits). Functions flush and never commit; the caller commits.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AppSetting, CompanyTenant, utcnow
from app.platform.services import companies

KEY_PREFIX = "m365.empty_listing"
HELD_TEXT = ("Microsoft returned no {what}, although {held} are held. Nothing was changed; if the next import also "
             "returns none, they are removed.")


def _key(part: str, tenant: str) -> str:
    return f"{KEY_PREFIX}.{part}.{tenant}"[:100]


def hold_empty(db: Session, part: str, tenant: str, listed: int, held: int) -> bool:
    """True when this import must leave the ``part`` listing of ``tenant`` alone: it came back empty (``listed`` is 0)
    although the register holds ``held`` live rows, and it is the first empty answer in a row. The second one in a row
    returns False (the zero is believed). Records or clears the memory; flushes."""
    key = _key(part, tenant)
    row = db.get(AppSetting, key)
    if listed > 0 or held <= 0:
        if row is not None:
            db.delete(row)
            db.flush()
        return False
    if row is not None:
        db.delete(row)  # the second empty answer in a row: believed, and the memory starts again
        db.flush()
        return False
    db.add(AppSetting(key=key, value={"empty_since": utcnow().isoformat(timespec="seconds"), "held": held},
                      updated_by="import"))
    db.flush()
    return True


def held_text(what: str, held: int) -> str:
    return HELD_TEXT.format(what=what, held=held)


def tenant(db, user, column):
    """Company scope clause matching a Microsoft 365 ``tenant_id`` column to ``user.company_id``."""
    # Imports without a tenant mapping use the first company.
    company = select(CompanyTenant.company_id).where(CompanyTenant.tenant_id == column).scalar_subquery()
    return func.coalesce(company, companies.first_company(db).id) == user.company_id


def last_import_view(record: dict | None) -> dict | None:
    """Format a stored last-import JSON record for page display: timestamp, ok flag, message and skipped parts."""
    if not record:
        return None
    try:
        at = datetime.fromisoformat(str(record.get("at")))
    except ValueError:
        at = None
    raw_skipped = record.get("skipped")
    skipped = raw_skipped if isinstance(raw_skipped, dict) else {}
    return {"at": at, "ok": record.get("ok") is True, "message": str(record.get("message") or ""),
            "skipped": [str(v) for v in skipped.values()]}
