"""Erase a person by pseudonymisation (issue #498; decided on 8 December 2026, docs/HOUSEKEEPING-SPEC.md,
"Person erasure and subject access").

``erase`` replaces the person's name, email address and other identifying values with a token on every record in the map
(each domain's ``person_data.KINDS``), deletes what exists only for the person (their sign-in, tokens, saved settings,
notifications), keeps every security event and every business record, and writes one audit entry that names the
administrator and the token but nothing about the person. It does not commit: the caller commits once, so a failure
anywhere leaves the register exactly as it was.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.collaboration.services import person_data as collaboration_data
from app.connectors.services import person_data as connectors_data
from app.m365.services import person_data as m365_data
from app.models import AppSetting, Integration, User
from app.platform.services import access, audit, audit_chain
from app.platform.services import person_data as platform_data
from app.platform.services.pseudonymise import Ident, Kind, ident_of, is_erased, run_scrubs
from app.register.services import person_data as register_data
from app.reporting.services import person_data as reporting_data

# Every kind of record in Core's own tables (plus residual Intelligence tables left after a downgrade) that can hold a
# person's data, in the order erasure runs them. The person's own record is last.
ALL_KINDS: tuple[Kind, ...] = (
    *collaboration_data.KINDS, *m365_data.KINDS, *connectors_data.KINDS, *reporting_data.KINDS,
    *platform_data.KINDS, *register_data.KINDS,
)


def all_kinds() -> tuple[Kind, ...]:
    """Core's kinds, then any an extension adds for tables of its own, keeping the person's own record last. A key Core
    already has is Core's: the rule is the same whether or not the commercial package is installed (#1005)."""
    from app.platform import extensions

    ext_kinds = tuple(extensions.load().person_data_kinds())
    if not ext_kinds:
        return ALL_KINDS
    base = list(ALL_KINDS)
    existing_keys = {k.key for k in base}
    extra = [k for k in ext_kinds if k.key not in existing_keys]
    if not extra:
        return tuple(base)
    person_idx = next((i for i, k in enumerate(base) if k.key == "person"), len(base))
    return tuple(base[:person_idx] + extra + base[person_idx:])


class ErasureRefused(Exception):
    """The person cannot be erased; the message says why in plain words."""


@dataclass
class Result:
    ref: str
    counts: dict[str, int]
    left_in_settings: list[str] = field(default_factory=list)  # settings that still name the person's address


def check(person: User, admin: User) -> None:
    if is_erased(person):
        raise ErasureRefused("This person has already been erased.")
    if person.id == admin.id:
        raise ErasureRefused("You cannot erase your own account.")
    if person.role == "admin":
        raise ErasureRefused("Admin accounts cannot be erased here. Change the role in user management first.")


def _settings_mentions(db: Session, ident: Ident) -> list[str]:
    """Settings and connections are configuration, not records about a person, so erasure never edits them. This only says
    which of them still hold the person's address, so an administrator can look."""
    out: list[str] = []
    for key, in db.query(AppSetting.key).filter(ident.json_contains_email(AppSetting.value)):
        out.append(f"setting {key}")
    for name, in db.query(Integration.name).filter(ident.json_contains_email(Integration.settings)):
        out.append(f"connection {name}")
    return out


def erase(db: Session, person: User, admin: User) -> Result:
    check(person, admin)
    carried_ids: set[int] = set()
    with access.unlimited(db):  # whatever the caller's limit, the whole register is searched
        ident = ident_of(db, person)
        run_scrubs(db, ident, all_kinds())
        db.flush()
        db.expire(person)
        left = _settings_mentions(db, ident)
        # #1064: if a former admin who previously performed an erasure is themselves later erased,
        # carry forward the erased audit row IDs from their scrubbed erasure events into this new
        # hash-sealed erasure event so audit_chain.verify() remains valid without trusting erased rows.
        if ident.audit_rows:
            from app.models import AuditEvent

            prior_erasures = (
                db.query(AuditEvent.changes)
                .filter(
                    AuditEvent.id.in_(ident.audit_rows),
                    AuditEvent.action == "erase",
                    AuditEvent.entity_type == "person",
                )
                .all()
            )
            for (changes,) in prior_erasures:
                for lo, hi in audit_chain._extract_erasure_ranges(changes):
                    carried_ids.update(range(lo, hi + 1))
    all_erased_rows = sorted(set(ident.audit_rows) | carried_ids)
    # The entry names the administrator, the time (the log's own) and the token: nothing about the person.
    audit.record(db, admin.email, "erase", "person", person.id,
                 f"Erased {ident.token_name} (pseudonymised across the register)",
                 changes={"records_changed": dict(sorted(ident.counts.items())), "settings_still_naming_address": len(left),
                      # which audit rows were rewritten: verification (#541) accepts an erased row only if an event lists it
                      audit_chain.ERASED_IDS_KEY: audit_chain.ranges_of(all_erased_rows)})
    return Result(ident.ref, ident.counts, left)
