"""The encryption keyring (2.50.0, #112; docs/HOSTING-READINESS-SPEC.md, design calls 13 to 17).

Secrets the register stores (connector credentials, authenticator secrets, mail, Microsoft sign-in and directory
client secrets, warranty keys) are Fernet tokens. From 2.50.0 every encryption and decryption goes through
``fernet(encryption_key)``, which builds a ``MultiFernet`` from a keyring: the current key first, then older keys.

Format: ``ENCRYPTION_KEY`` holds the current key; ``ENCRYPTION_OLD_KEYS`` holds older keys, comma-separated, newest
first. Settings joins them into one comma-separated string (``Settings.encryption_key``), so every caller that
already passes ``encryption_key`` around passes the whole ring. New tokens are always made with the current key;
decryption tries each key in turn.

Moving to a new key: put the new key in ``ENCRYPTION_KEY`` and the old one in ``ENCRYPTION_OLD_KEYS``, restart, run
``python -m app.cli rotate-encryption-key`` (re-encrypts every stored secret with the current key in one transaction:
either every secret moves or none does, so nothing is left readable by only one half of a half-finished run), check
with ``--check`` that nothing still needs the old key, then remove it and restart.

When an old key is lost, the secrets it protected cannot be read and the rotation stops (nothing changes).
``rotate(..., forget_unreadable=True)`` (``rotate-encryption-key --forget-unreadable``, 3.7.0, #499) clears exactly
those secrets, and only those: a secret that any key in the ring reads is re-encrypted as usual. What "cleared"
means for each kind is in ``_forget`` below; each is the state the app already shows when an admin removes that secret.

Start-up check: ``check(db, encryption_key)`` parses every key, encrypts and decrypts a test value, and decrypts the
stored check value (``CHECK_SETTING``), writing it on the first start. A key that cannot decrypt the check value is
not this register's key. Hosted registers refuse to start on any of those problems (main.create_app).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import select
from sqlalchemy.orm import Session

CHECK_SETTING = "encryption.check"  # value: a Fernet token of CHECK_PLAINTEXT, written on the first start
CHECK_PLAINTEXT = b"assizio encryption key check"

# Every app_settings key whose value is a Fernet token (tests/test_keyring.py fails when a new one is not listed).
STORED_SETTING_KEYS = (
    CHECK_SETTING,
    "sso.client_secret",
    "mail.smtp_password",
    "mail.graph_client_secret",
    "entra_directory.client_secret",
    "warranty.lenovo.secret",
    "mailboxes.certificate_key",  # issue #271: the Exchange worker's private key (app/m365/services/exchange_cert.py)
)


class KeyringError(Exception):
    """A keyring that cannot be used; the message never holds a key or a secret."""


def keys_of(encryption_key: str) -> list[str]:
    """The keys in a keyring string, current first, without blanks or repeats."""
    seen: list[str] = []
    for part in (encryption_key or "").split(","):
        item = part.strip()
        if item and item not in seen:
            seen.append(item)
    return seen


def fernet(encryption_key: str) -> MultiFernet:
    """The MultiFernet for a keyring string. Raises ValueError for an empty ring or a malformed key."""
    keys = keys_of(encryption_key)
    if not keys:
        raise ValueError("no encryption key")
    return MultiFernet([Fernet(k.encode()) for k in keys])


def current(encryption_key: str) -> Fernet:
    """The current key alone (to tell which stored tokens still need an older key)."""
    keys = keys_of(encryption_key)
    if not keys:
        raise ValueError("no encryption key")
    return Fernet(keys[0].encode())


def join(current_key: str, old_keys: str) -> str:
    """The keyring string Settings builds from ENCRYPTION_KEY and ENCRYPTION_OLD_KEYS."""
    return ",".join(keys_of(f"{current_key},{old_keys}")) if (current_key or "").strip() else ""


def validate(encryption_key: str) -> list[str]:
    """Problems with the keyring itself (no database): unparseable keys and a failed round trip."""
    keys = keys_of(encryption_key)
    if not keys:
        return ["ENCRYPTION_KEY is not set."]
    problems = []
    for position, key in enumerate(keys):
        try:
            Fernet(key.encode())
        except (ValueError, TypeError):
            label = "ENCRYPTION_KEY" if position == 0 else f"key {position} in ENCRYPTION_OLD_KEYS"
            problems.append(f"{label} is not a valid key (32 bytes, url-safe base64).")
    if problems:
        return problems
    ring = fernet(encryption_key)
    try:
        if ring.decrypt(ring.encrypt(CHECK_PLAINTEXT)) != CHECK_PLAINTEXT:
            problems.append("The encryption self-test failed.")
    except InvalidToken:
        problems.append("The encryption self-test failed.")
    return problems


def check(db: Session, encryption_key: str, write: bool = True) -> list[str]:
    """Keyring problems including the stored check value; writes the check value on the first start (flushes)."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.models import AppSetting, utcnow

    problems = validate(encryption_key)
    if problems:
        return problems
    ring = fernet(encryption_key)
    row = db.get(AppSetting, CHECK_SETTING)
    if row is None or not row.value:
        if not write:
            return []
        # A wrong key must not be locked in as the first check value: it has to read a stored secret first (#351).
        for _where, _row, token in inventory(db).locations:
            if _where.row_key == CHECK_SETTING and _where.table == "app_settings":
                continue
            try:
                ring.decrypt(token.encode())
            except (InvalidToken, ValueError):
                return ["ENCRYPTION_KEY cannot decrypt the secrets already stored in this register: it is not the "
                        "key they were stored with. Put the right key back (or the old one in "
                        "ENCRYPTION_OLD_KEYS). No check value was written."]
            break
        token = ring.encrypt(CHECK_PLAINTEXT).decode()
        now = utcnow()
        if row is None:
            db.execute(
                pg_insert(AppSetting)
                .values(key=CHECK_SETTING, value=token, updated_at=now, updated_by="start-up")
                .on_conflict_do_nothing(index_elements=[AppSetting.key])
            )
        else:
            row.value = token
            row.updated_at, row.updated_by = now, "start-up"
        db.flush()
        row = db.get(AppSetting, CHECK_SETTING, populate_existing=True)
        if row is None or not row.value:
            return ["The stored encryption check value does not match."]
    try:
        if ring.decrypt(str(row.value).encode()) != CHECK_PLAINTEXT:
            return ["The stored encryption check value does not match."]
    except (InvalidToken, ValueError):
        return ["ENCRYPTION_KEY cannot decrypt this register's stored check value: it is not the key this register's "
                "secrets were stored with. Put the right key back (or the old one in ENCRYPTION_OLD_KEYS)."]
    return []


@dataclass
class Location:
    """Where one stored token lives (never its value)."""

    table: str
    column: str
    row_key: str


@dataclass
class Inventory:
    locations: list[tuple[Location, object, str]] = field(default_factory=list)  # (where, the row, the token)


def inventory(db: Session) -> Inventory:
    """Every stored secret token in the database, with the row that holds it."""
    from app.models import AppSetting, Integration, SignInAccount, SupportOperator

    out = Inventory()
    for setting in db.execute(select(AppSetting).where(AppSetting.key.in_(STORED_SETTING_KEYS))).scalars():
        if isinstance(setting.value, str) and setting.value:
            out.locations.append((Location("app_settings", "value", setting.key), setting, setting.value))
    for integration in db.execute(select(Integration).where(Integration.secrets_encrypted.isnot(None))).scalars():
        if integration.secrets_encrypted:
            out.locations.append((Location("integrations", "secrets_encrypted", str(integration.id)), integration,
                                  integration.secrets_encrypted))
    for account in db.execute(select(SignInAccount).where(SignInAccount.mfa_secret.isnot(None))).scalars():
        if account.mfa_secret:
            out.locations.append((Location("users", "mfa_secret", str(account.person_id)), account,
                                  account.mfa_secret))
    for operator in db.execute(select(SupportOperator)).scalars():
        if operator.mfa_secret:
            out.locations.append((Location("support_operators", "mfa_secret", str(operator.id)), operator,
                                  operator.mfa_secret))
    return out


@dataclass
class Forgotten:
    """One secret that no key in the ring could read, and what the operator enters again (never the secret)."""

    where: str  # "integrations.secrets_encrypted #3"
    what: str  # "connector credentials of 'vCenter' (id 3)"
    enter_again: str  # what to do next


@dataclass
class RotationResult:
    moved: int
    already_current: int
    unreadable: list[str]
    forgotten: list[Forgotten] = field(default_factory=list)  # only with forget_unreadable; the secrets cleared


def needs_old_key(db: Session, encryption_key: str) -> tuple[int, int, list[str]]:
    """(on the current key, on an older key, unreadable locations) without changing anything."""
    ring, now_key = fernet(encryption_key), current(encryption_key)
    on_current = on_old = 0
    unreadable: list[str] = []
    for where, _row, token in inventory(db).locations:
        try:
            now_key.decrypt(token.encode())
            on_current += 1
            continue
        except (InvalidToken, ValueError):
            pass
        try:
            ring.decrypt(token.encode())
            on_old += 1
        except (InvalidToken, ValueError):
            unreadable.append(f"{where.table}.{where.column} #{where.row_key}")
    return on_current, on_old, unreadable


_SETTING_LABELS = {
    "sso.client_secret": ("the Microsoft sign-in client secret", "enter it again under Settings, People and sign-in, Sign-in"),
    "mail.smtp_password": ("the mail server password", "enter it again under Settings, Email and notifications, Email"),
    "mail.graph_client_secret": ("the email client secret (Microsoft 365)",
                                 "enter it again under Settings, Email and notifications, Email"),
    "entra_directory.client_secret": ("the people import client secret",
                                      "enter it again under Settings, People and sign-in, People import"),
    "warranty.lenovo.secret": ("the Lenovo warranty client ID", "enter it again under Settings, Connectors, Warranty lookups"),
    "mailboxes.certificate_key": ("the mailboxes certificate and its private key",
                                  "make a new certificate under Mailboxes, Settings and upload its .cer to the app "
                                  "registration again"),
    CHECK_SETTING: ("the encryption check value", "nothing: it is written again with the current key"),
}


def describe(db: Session, where: Location, row: object) -> Forgotten:
    """Name the record behind a stored token for the operator (a name or id, never the secret)."""
    label = f"{where.table}.{where.column} #{where.row_key}"
    if where.table == "app_settings":
        what, again = _SETTING_LABELS.get(where.row_key, (f"the setting {where.row_key}", "enter it again"))
        return Forgotten(label, what, again)
    if where.table == "integrations":
        return Forgotten(label, f"the credentials of connector '{getattr(row, 'name', '')}' (id {where.row_key})",
                         "enter them again under Connectors; the connector is switched off until you switch it on")
    if where.table == "users":
        from app.models import User

        user = db.get(User, int(where.row_key))
        who = f"{user.email} (id {where.row_key})" if user is not None else f"id {where.row_key}"
        return Forgotten(label, f"the authenticator app of {who}",
                         "they set up a new app at their next sign-in, or an admin resets it under Settings, "
                         "People and sign-in, Register users")
    who = f"{getattr(row, 'email', '')} (id {where.row_key})"
    return Forgotten(label, f"the authenticator secret of support account {who}",
                     "the account is switched off; add it again with `support-operator add` (same email address)")


def _forget(db: Session, encryption_key: str, where: Location, row: object) -> None:
    """Clear one unreadable secret to the state the app already handles for a secret that was never entered or was
    removed by an admin. Audited as ``cli`` (never the secret). Flushes at the end of rotate."""
    from app.models import AppSetting, Integration, SupportOperator, utcnow
    from app.platform.services import audit

    what = describe(db, where, row).what
    if where.table == "app_settings":
        assert isinstance(row, AppSetting)
        if where.row_key == CHECK_SETTING:
            row.value = current(encryption_key).encrypt(CHECK_PLAINTEXT).decode()
        else:
            from app.platform import extensions

            if extensions.load().forget_secret(where.row_key, db, "cli"):
                return
            row.value = None  # what the Settings pages store when an admin clears the secret
        row.updated_at, row.updated_by = utcnow(), "cli"
        audit.record(db, "cli", "update", "settings", None, f"Cleared {what}: no key could read it (rotate-encryption-key)")
    elif where.table == "integrations":
        assert isinstance(row, Integration)
        row.secrets_encrypted = None
        row.enabled = False
        audit.record(db, "cli", "update", "integration", row.id,
                     f"Cleared {what}: no key could read them (rotate-encryption-key); the connector is switched off")
    elif where.table == "users":
        from app.models import User
        from app.platform.services import local_mfa

        user = db.get(User, int(where.row_key))
        if user is not None:
            local_mfa.remove(db, user, "cli", "no key could read the authenticator secret (rotate-encryption-key)")
    else:
        assert isinstance(row, SupportOperator)
        row.mfa_secret = ""  # the column is NOT NULL; an empty secret never verifies a code
        row.is_active = False
        row.mfa_counter = (row.mfa_counter or 1) + 1  # ends any session
        audit.record(db, "cli", "update", "support_operator", row.id,
                     f"Cleared {what} and switched the account off: no key could read it (rotate-encryption-key)")


def rotate(db: Session, encryption_key: str, forget_unreadable: bool = False) -> RotationResult:
    """Re-encrypt every stored secret with the current key. Without ``forget_unreadable`` it flushes only when every
    token was readable. With it, a token that no key in the ring reads is cleared (``_forget``) and listed in
    ``forgotten``; a token any key reads is always re-encrypted, never cleared. The caller commits once, so the move
    (and every clearing) is all or nothing."""
    ring, now_key = fernet(encryption_key), current(encryption_key)
    moved = current_count = 0
    unreadable: list[str] = []
    planned: list[tuple[Location, object, str]] = []
    lost: list[tuple[Location, object]] = []
    for where, row, token in inventory(db).locations:
        try:
            now_key.decrypt(token.encode())
            current_count += 1
            continue
        except (InvalidToken, ValueError):
            pass
        try:
            planned.append((where, row, ring.rotate(token.encode()).decode()))
        except (InvalidToken, ValueError):
            unreadable.append(f"{where.table}.{where.column} #{where.row_key}")
            lost.append((where, row))
    if unreadable and not forget_unreadable:
        return RotationResult(0, current_count, unreadable)
    for where, row, new_token in planned:
        setattr(row, where.column, new_token)
        moved += 1
    forgotten = [describe(db, where, row) for where, row in lost]
    for where, row in lost:
        _forget(db, encryption_key, where, row)
    db.flush()
    return RotationResult(moved, current_count, [], forgotten)
