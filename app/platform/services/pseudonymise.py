"""Person erasure by pseudonymisation, and the subject-access export: the shared machinery (issue #498,
docs/HOUSEKEEPING-SPEC.md, "Person erasure and subject access").

What a person's data is, and what erasure does to each kind, is one table of ``Kind`` rows. Each domain lists its own kinds
in ``app/<domain>/services/person_data.py``; ``app/register/services/person_erasure.py`` runs them all in one
transaction, and the subject-access export reads the same rows by the same ``where`` clause, so what is exported is what
erasure would touch.

Pseudonymisation here means: the person's name, email address and other identifying values are replaced by a token made of
a random reference (``Ident.ref``), the same on every record of that person, so the history still reads as one person's
and nothing in it can be traced back by guessing. The reference comes from ``secrets.token_hex``: never from the name,
the email address or the person's id.

Nothing here commits; the caller owns the transaction, so a failure part-way leaves the register as it was.
"""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable, Iterable, cast as typing_cast

from sqlalchemy import Table, Text, and_, case, cast, delete, false, func, inspect, or_, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

ERASED_DOMAIN = "erased.invalid"  # RFC 2606: never resolves, so nothing can be sent to a token address
ERASED_PREFIX = "Erased person "
PERSONAL_MAILBOXES = ("user", "other")  # Mailbox.kind: never a shared, room or equipment mailbox
MAX_EXPORT_ROWS = 20000  # per kind; an export that reaches it says so on its About sheet

# Columns that hold a credential or a hash of one: the export leaves them out, and says "yes/no" through the sign-in
# columns that remain (role, MFA enabled, last sign-in).
SECRET_COLUMNS = frozenset({
    "password_hash", "mfa_secret", "token_sha256", "code_hash", "code_sha256", "access_sha256", "refresh_sha256",
    "old_refresh_sha256", "preview_sha256", "arguments_sha256", "result_key_hash", "secrets_encrypted",
    "collector_secrets", "stamp", "payload_gzip",
})


@dataclass
class Ident:
    """Who is being erased or exported: every value that identifies them, found before anything is changed."""

    person_id: int
    ref: str
    emails: tuple[str, ...]          # lower case, longest first
    names: tuple[str, ...]           # the register name and every directory name known for the person
    object_ids: tuple[str, ...]      # Microsoft Entra object ids of their accounts, lower case
    name_safe: bool                  # no other person has one of these names
    delegate_name_safe: bool = True  # nor any Microsoft 365 account or mailbox that is not theirs (#1005)
    counts: dict[str, int] = field(default_factory=dict)
    audit_rows: list[int] = field(default_factory=list)  # ids of the audit rows erasure rewrote (#541), for the erasure event
    # Snapshots and links may be deleted before a later kind needs the original tenant and object together.
    directory_subjects: tuple[tuple[str, str], ...] = ()

    @property
    def token_name(self) -> str:
        return f"{ERASED_PREFIX}{self.ref}"

    @property
    def token_email(self) -> str:
        return f"erased-{self.ref}@{ERASED_DOMAIN}"

    def note(self, key: str, n: int) -> None:
        if n:
            self.counts[key] = self.counts.get(key, 0) + n

    def swap_text(self, value: str | None, names: bool = False) -> str | None:
        """``value`` with every email address of the person replaced by the token address. With ``names``, their names are
        replaced as whole words too (only when no other person shares the name)."""
        if not value:
            return value
        out = value
        for email in self.emails:
            # Never inside a longer address: ann@example.org is not joann@example.org or ann@example.org.uk (#1005).
            out = re.sub(rf"(?<![\w+-])(?<!\w\.){re.escape(email)}(?![\w-]|\.\w)", self.token_email, out, flags=re.I)
        if names and self.name_safe:
            for name in self.names:
                out = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", self.token_name, out, flags=re.I)
        return out

    def swap_json(self, value: Any, names: bool = False) -> Any:
        """The same inside a JSON value: strings are swapped, an Entra object id of theirs becomes the token, and a string
        that is exactly their name becomes the token name."""
        if isinstance(value, str):
            if value.strip().lower() in self.object_ids:
                return self.ref
            if self.name_safe and value.strip().lower() in {n.lower() for n in self.names}:
                return self.token_name
            return self.swap_text(value, names)
        if isinstance(value, list):
            return [self.swap_json(v, names) for v in value]
        if isinstance(value, dict):
            return {k: self.swap_json(v, names) for k, v in value.items()}
        return value

    def swap_entry(self, value: Any) -> Any:
        """One entry of a list of people: replaced only when the whole entry is their address, object id or name, so
        nobody else whose name or address contains theirs is touched (#1005)."""
        entry = value.strip().lower() if isinstance(value, str) else None
        if entry in self.emails:
            return self.token_email
        if entry in self.object_ids:
            return self.ref
        return self.token_name if entry in self._entry_names else value

    @property
    def _entry_names(self) -> tuple[str, ...]:
        return tuple(n.lower() for n in self.names) if self.name_safe and self.delegate_name_safe else ()

    def listed(self, column) -> Any:
        """SQL: an entry of the JSON list is this person, by the rule of ``swap_entry``."""
        whole = cast(column, JSONB)
        entry = func.jsonb_array_elements_text(
            case((func.jsonb_typeof(whole) == "array", whole), else_=cast("[]", JSONB))).table_valued("value", name="entry").render_derived()
        mine = (*self.emails, *self.object_ids, *self._entry_names) or ("",)
        return select(1).select_from(entry).where(func.lower(func.btrim(entry.c.value)).in_(mine)).correlate_except(entry).exists()

    def email_match(self, column) -> Any:
        """SQL: the column holds exactly one of their addresses (ignoring case and surrounding spaces)."""
        return func.lower(func.btrim(column)).in_(self.emails or ("",))

    def contains_email(self, column) -> Any:
        """SQL: the text column mentions one of their addresses anywhere."""
        return or_(*(column.icontains(e, autoescape=True) for e in self.emails)) if self.emails else _never()

    def json_contains_email(self, column) -> Any:
        """SQL: the JSON column mentions one of their addresses or one of their Entra object ids."""
        text = cast(column, Text)
        found = [text.icontains(e, autoescape=True) for e in (*self.emails, *self.object_ids)]
        return or_(*found) if found else _never()

    def name_match(self, column) -> Any:
        """SQL: the column is exactly one of their names, and no other person has that name."""
        if not self.name_safe or not self.names:
            return _never()
        return func.lower(func.btrim(column)).in_(tuple(n.lower() for n in self.names))


def _never():
    return false()


def new_ref(db: Session) -> str:
    """A fresh random reference no erased person has: 48 random bits, never derived from anything about the person."""
    from app.models import User

    while True:
        ref = secrets.token_hex(6)
        if db.query(User.id).filter(User.email == f"erased-{ref}@{ERASED_DOMAIN}").first() is None:
            return ref


def is_erased(person) -> bool:
    return (person.email or "").endswith("@" + ERASED_DOMAIN) and (person.display_name or "").startswith(ERASED_PREFIX)


def stored_tables(db: Session) -> frozenset[str]:
    """The tables this database has. An edition's tables can be missing from a register that never had the edition, or
    that had them removed (#1005), and a query that names a missing table would stop the whole erasure."""
    return frozenset(db.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = ANY (current_schemas(false))")))


def ident_of(db: Session, person, ref: str | None = None) -> Ident:
    """Everything that identifies ``person``, read before any change: their email, the addresses and names the
    directory imports hold for accounts linked to them, and their Microsoft Entra object ids.

    An account linked to nobody that has one of the person's addresses is theirs too (#1005): nothing links it once a
    register has gone back to Core, and its roles, apps and sites are kept by object id only. One record can lead to
    another (a mailbox gives the object id of an account with a second address), so the search repeats until it finds
    nothing new."""
    from app.connectors.services.directory_privacy import linked_profiles
    from app.models import DirectoryAccount, LicenceHolder, Mailbox, PersonDirectoryLink, User

    have = stored_tables(db)

    def rows(model, *conditions) -> list:
        return db.query(model).filter(*conditions).all() if model.__tablename__ in have else []

    def lowered(column) -> Any:
        return func.lower(func.btrim(column))

    emails = {e for e in [(person.email or "").strip().lower()] if "@" in e}
    names = {n for n in [(person.display_name or "").strip()] if len(n) >= 3}
    profiles = list(linked_profiles(db, person.id, have))
    # Directory addresses can be reassigned across companies. A linked profile
    # still belongs to this subject, but an independently owned address must
    # never expand their global audit, mailbox or notes lookup.
    candidates = {address.strip().lower() for address, _ in profiles if address and "@" in address}
    if candidates:
        claimed = db.scalars(select(lowered(User.email)).where(
            User.id != person.id, lowered(User.email).in_(candidates),
        ))
        emails.update(candidates.difference(claimed))
    for _, display_name in profiles:
        if display_name and len(display_name.strip()) >= 3:
            names.add(display_name.strip())
    oids: set[str] = set()
    directory_subjects: set[tuple[str, str]] = set()
    account = person.account
    if account is not None and account.entra_object_id:
        oids.add(account.entra_object_id.lower())
        if account.entra_tenant_id:
            directory_subjects.add((account.entra_tenant_id.lower(), account.entra_object_id.lower()))
    for link in rows(PersonDirectoryLink, PersonDirectoryLink.person_id == person.id):
        oids.add(link.entra_object_id.lower())
        directory_subjects.add((link.tenant_id.lower(), link.entra_object_id.lower()))

    known: tuple[int, ...] = ()
    while known != (known := (len(emails), len(names), len(oids))):
        for model in (DirectoryAccount, LicenceHolder):
            for row in rows(model, or_(
                    model.user_id == person.id,
                    and_(model.user_id.is_(None), lowered(model.email).in_(tuple(emails) or ("",))),
                    func.lower(model.entra_object_id).in_(tuple(oids) or ("",)))):
                oids.add(row.entra_object_id.lower())
                if isinstance(row, DirectoryAccount) and (row.user_id == person.id or (
                        row.user_id is None and (row.email or "").strip().lower() in emails)):
                    directory_subjects.add((row.tenant_id.lower(), row.entra_object_id.lower()))
                emails.add((row.email or "").strip().lower())
                names.add((row.display_name or "").strip())
        for box in rows(Mailbox, own_mailbox(person.id, emails, names, oids)):
            oids.add(box.object_id.lower())
            directory_subjects.add((box.tenant_id.lower(), box.object_id.lower()))
            emails.update({(box.user_principal_name or "").strip().lower(), (box.primary_smtp or "").strip().lower()})
            if box.kind in PERSONAL_MAILBOXES:  # one that became shared may since be called "Sales"
                names.add((box.display_name or "").strip())
        emails = {e for e in emails if "@" in e}
        names = {n for n in names if len(n) >= 3}
        oids = {o for o in oids if o}

    called = tuple(n.lower() for n in names) or ("",)
    clash = db.query(User.id).filter(User.id != person.id, lowered(User.display_name).in_(called)).first() is not None
    # A name on its own in a delegate list could be any of these.
    others = any(rows(model, lowered(model.display_name).in_(called), func.lower(oid).not_in(tuple(oids) or ("",)))
                 for model, oid in ((DirectoryAccount, DirectoryAccount.entra_object_id),
                                    (LicenceHolder, LicenceHolder.entra_object_id), (Mailbox, Mailbox.object_id)))
    return Ident(
        person_id=person.id, ref=ref or new_ref(db),
        emails=tuple(sorted(emails, key=lambda e: (-len(e), e))),
        names=tuple(sorted(names, key=lambda n: (-len(n), n))),
        directory_subjects=tuple(sorted(directory_subjects)),
        object_ids=tuple(sorted(oids)), name_safe=not clash, delegate_name_safe=not others)


def own_mailbox(person_id: int, emails: Iterable[str], names: Iterable[str], object_ids: Iterable[str]) -> Any:
    """SQL: the mailbox is the person's own. Linked to them; or linked to nobody and either their account's (whatever its
    kind now: a leaver's mailbox is often made shared, and the import then drops the link), or at their address and
    still a personal one or still in their name. Never one that is linked to somebody else."""
    from app.models import Mailbox

    emails, names, object_ids = tuple(emails) or ("",), tuple(n.lower() for n in names) or ("",), tuple(object_ids) or ("",)
    at_their_address = or_(*(func.lower(func.btrim(c)).in_(emails) for c in (Mailbox.user_principal_name, Mailbox.primary_smtp)))
    still_theirs = or_(Mailbox.kind.in_(PERSONAL_MAILBOXES), func.lower(func.btrim(Mailbox.display_name)).in_(names))
    return or_(Mailbox.person_id == person_id,
               and_(Mailbox.person_id.is_(None),
                    or_(func.lower(Mailbox.object_id).in_(object_ids), and_(at_their_address, still_theirs))))


# ------------------------------------------------------------------ the map: one Kind per kind of record
@dataclass(frozen=True)
class Kind:
    """One kind of record that can hold a person's data. ``where`` selects the rows that hold it (used by the export and
    by ``scrub``); ``scrub`` does what erasure does to them and returns how many rows it changed; ``held`` and ``does``
    are the two cells of the specification's table (tests/test_lookups.py checks the table lists every key)."""

    key: str
    title: str
    model: Any
    where: Callable[[Ident], Any]
    scrub: Callable[[Session, Ident], int]
    held: str
    does: str
    columns: tuple[str, ...] | None = None  # the export's columns; None: every column except credentials
    # Expressions about this person, for records where exporting the raw identifiers would disclose other people.
    derived_columns: Callable[[Ident], dict[str, Any]] | None = None


def _table_name(model) -> str:
    return model.name if isinstance(model, Table) else model.__tablename__


def _col(model, name: str):
    return model.c[name] if isinstance(model, Table) else getattr(model, name)


def _column_names(model) -> tuple[str, ...]:
    return tuple(model.columns.keys()) if isinstance(model, Table) else tuple(inspect(model).columns.keys())


def _pk(model):
    return tuple(model.primary_key.columns) if isinstance(model, Table) else inspect(model).primary_key


def _has_updated_at(model) -> bool:
    return "updated_at" in _column_names(model)


def _values(model, values: dict) -> dict:
    """A scrub must not look like an edit: a model's own ``updated_at`` keeps its value."""
    out = dict(values)
    if _has_updated_at(model) and "updated_at" not in out:
        out["updated_at"] = _col(model, "updated_at")
    return out


def delete_rows(model, where: Callable[[Ident], Any]) -> Callable[[Session, Ident], int]:
    def run(db: Session, ident: Ident) -> int:
        return typing_cast(
            CursorResult[Any],
            db.execute(delete(model).where(where(ident)).execution_options(synchronize_session=False)),
        ).rowcount or 0
    return run


def replace(model, where: Callable[[Ident], Any] | None = None, *, emails: Iterable[str] = (), text: Iterable[str] = (),
            tied_text: Iterable[str] = (), json_cols: Iterable[str] = (), tied_json: Iterable[str] = (),
            names: Iterable[str] = (), name_when: Iterable[tuple[str, Callable[[Ident], Any]]] = (),
            blank: Iterable[str] = (), set_none: Iterable[str] = ()) -> Callable[[Session, Ident], int]:
    """Pseudonymise columns of ``model``:
    - ``emails``: a value that is exactly one of their addresses becomes the token address;
    - ``text`` / ``json_cols``: their addresses inside longer text (or JSON) are swapped, in any row that mentions them;
    - ``tied_text`` / ``tied_json``: as above, and their names too, in the rows ``where`` selects (rows that are about them);
    - ``names``: a value that is exactly their name becomes the token name (only when no one else has the name);
    - ``name_when``: (column, condition): the column becomes the token name where the condition holds, for a name kept beside
      an address or link that identifies the person;
    - ``blank`` / ``set_none``: the column is emptied (``""``) or set to NULL in the rows ``where`` selects.
    """
    emails, text, tied_text = tuple(emails), tuple(text), tuple(tied_text)
    json_cols, tied_json, names = tuple(json_cols), tuple(tied_json), tuple(names)
    name_when, blank, set_none = tuple(name_when), tuple(blank), tuple(set_none)

    def run(db: Session, ident: Ident) -> int:
        n = 0
        # Order matters: everything that selects rows by an address or by the link runs before the addresses change.
        if blank or set_none:
            assert where is not None
            values = {**{c: "" for c in blank}, **{c: None for c in set_none}}
            n += typing_cast(
                CursorResult[Any],
                db.execute(update(model).where(where(ident)).values(_values(model, values))
                           .execution_options(synchronize_session=False)),
            ).rowcount or 0
        for col, cond in name_when:
            n += typing_cast(
                CursorResult[Any],
                db.execute(update(model).where(cond(ident)).values(_values(model, {col: ident.token_name}))
                           .execution_options(synchronize_session=False)),
            ).rowcount or 0
        for cols, is_json, tied in ((text, False, False), (tied_text, False, True), (json_cols, True, False),
                                    (tied_json, True, True)):
            for col in cols:
                n += _rewrite(db, ident, model, col, is_json, where if tied else None, tied)
        for col in emails:
            attr = _col(model, col)
            n += typing_cast(
                CursorResult[Any],
                db.execute(update(model).where(ident.email_match(attr)).values(_values(model, {col: ident.token_email}))
                           .execution_options(synchronize_session=False)),
            ).rowcount or 0
        for col in names:
            attr = _col(model, col)
            n += typing_cast(
                CursorResult[Any],
                db.execute(update(model).where(ident.name_match(attr)).values(_values(model, {col: ident.token_name}))
                           .execution_options(synchronize_session=False)),
            ).rowcount or 0
        return n
    return run


def _rewrite(db: Session, ident: Ident, model, col: str, is_json: bool, where, tied: bool) -> int:
    attr = _col(model, col)
    mention = ident.json_contains_email(attr) if is_json else ident.contains_email(attr)
    cond = or_(mention, where(ident)) if tied and where is not None else mention
    pk = _pk(model)
    count = 0
    for row in db.execute(select(*pk, attr).where(cond)).all():
        *key, value = row
        new = ident.swap_json(value, tied) if is_json else ident.swap_text(value, tied)
        if new != value:
            db.execute(update(model).where(*(c == k for c, k in zip(pk, key))).values(_values(model, {col: new}))
                       .execution_options(synchronize_session=False))
            count += 1
    return count


def stored_kinds(db: Session, kinds: Iterable[Kind]) -> list[Kind]:
    """The kinds whose table this database has, in the same order."""
    have = stored_tables(db)
    return [kind for kind in kinds if _table_name(kind.model) in have]


def run_scrubs(db: Session, ident: Ident, kinds: Iterable[Kind]) -> None:
    for kind in stored_kinds(db, kinds):
        ident.note(kind.key, kind.scrub(db, ident))


# ------------------------------------------------------------------ the export's rows
@dataclass
class Section:
    key: str
    title: str
    headers: list[str]
    rows: list[list[str]]
    truncated: bool = False


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def section_of(db: Session, ident: Ident, kind: Kind) -> Section:
    names = [c for c in (kind.columns or _column_names(kind.model)) if c not in SECRET_COLUMNS]
    attrs = [_col(kind.model, n) for n in names]
    if kind.derived_columns:
        derived = kind.derived_columns(ident)
        names.extend(derived)
        attrs.extend(derived.values())
    order = _pk(kind.model)
    rows = db.execute(select(*attrs).where(kind.where(ident)).order_by(*order).limit(MAX_EXPORT_ROWS + 1)).all()
    truncated = len(rows) > MAX_EXPORT_ROWS
    return Section(kind.key, kind.title, names, [[_cell(v) for v in row] for row in rows[:MAX_EXPORT_ROWS]], truncated)
