"""Platform models: people and sign-in, companies, roles, settings, audit, email log, backups, telemetry, jobs, problem reports, API tokens.

Part of the ORM models; ``app.models`` re-exports every name here (issue #415).
"""

from __future__ import annotations

import hashlib
import math
import secrets
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    event,
    false,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.db import Base
from app.models.common import utcnow
from app.product import LEGACY_TOKEN_PREFIXES, TOKEN_PREFIX


class User(Base):
    """A person in the organisation (2.51.0, docs/PEOPLE-AREAS-SPEC.md): owner, assigned user, licence holder, team
    member, leaver. What lets the person sign in to the register lives on their ``SignInAccount`` (at most one, sharing
    the person's id). The sign-in fields are read and written on an instance through the account (design call 6). In SQL
    they live on ``SignInAccount``: join it (``.join(SignInAccount, SignInAccount.person_id == User.id)``). The old
    columns on ``users`` were dropped by migration 0047 (#404)."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(200))
    department: Mapped[str | None] = mapped_column(String(200), default=None)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # #267 (docs/NOTES-NOTIFY-SPEC.md call 3): plain text written in the register, never by an import.
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Joiners and leavers (2.13.0, migration 0016): the person's Microsoft Entra account as the last
    # people import read it (app/reporting/services/leavers.py): "enabled", "disabled" (accountEnabled false) or
    # "not_found" (linked to an Entra identity but missing from a complete listing); None when no
    # import has matched them. ``entra_state_since`` is when the current state was first read.
    entra_account_state: Mapped[str | None] = mapped_column(String(20), default=None)
    entra_state_since: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    entra_checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # 2.47.0 (migration 0035, docs/TENANTS-ROLES-SPEC.md): the company the person belongs to (the first company when
    # nobody chose one; the database default, migration 0035).
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))

    # Joined in the same statement, so reading a person's role costs no query of its own.
    account: Mapped[SignInAccount | None] = relationship(back_populates="person", uselist=False, lazy="joined",
                                                         cascade="all, delete-orphan", passive_deletes=True)

    if TYPE_CHECKING:
        role: str | None
        custom_role_id: int | None
        is_owner: bool
        is_break_glass: bool
        password_hash: str | None
        failed_logins: int
        locked_until: datetime | None
        entra_tenant_id: str | None
        entra_object_id: str | None
        last_sign_in_at: datetime | None
        mfa_secret: str | None
        mfa_enabled_at: datetime | None
        mfa_counter: int
        mfa_last_step: int | None
        mfa_failures: int

    __table_args__ = (
        CheckConstraint("entra_account_state IS NULL OR entra_account_state IN ('enabled', 'disabled', 'not_found')",
                        name="ck_users_entra_account_state"),
    )

    def __init__(self, **kwargs: Any) -> None:
        """A new person gets a sign-in account carrying any sign-in fields given (role viewer by default, as the old
        column default), unless ``sign_in=False``."""
        sign_in = kwargs.pop("sign_in", True)
        fields = {key: kwargs.pop(key) for key in list(kwargs) if key in SIGN_IN_FIELDS}
        super().__init__(**kwargs)
        if sign_in or fields:
            self.account = SignInAccount(**fields)


# The sign-in fields (migration 0039) and what a person without an account reads for each.
SIGN_IN_FIELDS: dict[str, Any] = {
    "role": None, "custom_role_id": None, "is_owner": False, "is_break_glass": False, "password_hash": None,
    "failed_logins": 0, "locked_until": None, "entra_tenant_id": None, "entra_object_id": None,
    "last_sign_in_at": None, "mfa_secret": None, "mfa_enabled_at": None, "mfa_counter": 0, "mfa_last_step": None,
    "mfa_failures": 0,
}


def _sign_in_field(name: str) -> hybrid_property:
    def fget(self: User) -> Any:
        account = self.account
        return getattr(account, name) if account is not None else SIGN_IN_FIELDS[name]

    def fset(self: User, value: Any) -> None:
        # Fail closed: setting a sign-in field never gives a person a way in by itself (design call 5); an account is
        # created on purpose, with its role chosen, through User(...) or SignInAccount(...).
        if self.account is None:
            raise ValueError(f"{self.email} has no sign-in account; {name} cannot be set")
        setattr(self.account, name, value)

    def expr(cls: type[User]) -> Any:
        # #404: these used to compile to a correlated subquery per field. A filter or a column joins the account.
        raise AttributeError(f"User.{name} is not a column: join SignInAccount "
                             f"(.join(SignInAccount, SignInAccount.person_id == User.id)) and use SignInAccount.{name}")

    return hybrid_property(fget, fset, expr=expr)


for _name in SIGN_IN_FIELDS:
    setattr(User, _name, _sign_in_field(_name))


class SignInAccount(Base):
    """What lets a person sign in to the register (migration 0039, docs/PEOPLE-AREAS-SPEC.md design calls 1
    and 2). It shares the person's id (``person_id`` is the primary key), so a person has at most one, and every row
    that pointed at a user's id before the split (tokens, saved filters, limits, personal reports and dashboards,
    recovery codes, invitations, reset links) still names the same account. Microsoft sign-in matches it by tenant and
    object id only (call 5)."""

    __tablename__ = "sign_in_accounts"

    person_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    password_hash: Mapped[str | None] = mapped_column(String(300), default=None)  # None = cannot sign in locally
    role: Mapped[str] = mapped_column(String(20), default="viewer")
    # 2.44.0: an Owner is an admin who can never be limited by tag and who alone makes Owners
    # (docs/TAG-ACCESS-SPEC.md, design call 15). Only admins may carry it.
    is_owner: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # A named admin who may still sign in with a password after password sign-in is switched off for everyone else.
    is_break_glass: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # Microsoft Entra ID sign-in (2.2.0): the tenant and object id together identify the account for good.
    entra_tenant_id: Mapped[str | None] = mapped_column(String(36), default=None)
    entra_object_id: Mapped[str | None] = mapped_column(String(36), default=None)
    last_sign_in_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # Authenticator app for password sign-in (2.18.0; app/platform/services/local_mfa.py): the TOTP secret as a Fernet token, the
    # counter that is part of the session stamp, the last accepted step and the consecutive wrong codes.
    mfa_secret: Mapped[str | None] = mapped_column(String(300), default=None)
    mfa_enabled_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    mfa_counter: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    mfa_last_step: Mapped[int | None] = mapped_column(BigInteger, default=None)
    mfa_failures: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    # 2.47.0: the custom role of an account whose role is "custom".
    custom_role_id: Mapped[int | None] = mapped_column(ForeignKey("custom_roles.id", ondelete="RESTRICT"),
                                                       index=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    person: Mapped[User] = relationship(back_populates="account")

    __table_args__ = (
        CheckConstraint("(mfa_secret IS NULL) = (mfa_enabled_at IS NULL)", name="ck_sign_in_accounts_mfa_secret_pair"),
        UniqueConstraint("entra_tenant_id", "entra_object_id", name="uq_sign_in_accounts_entra_identity"),
        CheckConstraint("(entra_tenant_id IS NULL) = (entra_object_id IS NULL)",
                        name="ck_sign_in_accounts_entra_identity_pair"),
        CheckConstraint("role IN ('staff', 'viewer', 'editor', 'admin', 'custom')", name="ck_sign_in_accounts_role"),
        CheckConstraint("(role = 'custom') = (custom_role_id IS NOT NULL)", name="ck_sign_in_accounts_custom_role_pair"),
        CheckConstraint("NOT is_owner OR role = 'admin'", name="ck_sign_in_accounts_owner_is_admin"),
    )

class Company(Base):
    """A company of the organisation (2.47.0, migration 0035, issue #80). Every connection, asset and person belongs
    to one; the Microsoft tenants listed for it are the tenants people may sign in from (app/platform/services/companies.py)."""

    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    name_key: Mapped[str] = mapped_column(String(200), unique=True)  # lower(trim(name))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # 4.5.0 (migration 0006, #697): per-company Setup / Implementation Mode for calm staged onboarding.
    implementation_mode_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    implementation_started_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    implementation_exited_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    implementation_baselined_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    tenants: Mapped[list[CompanyTenant]] = relationship(back_populates="company", order_by="CompanyTenant.id",
                                                        cascade="all, delete-orphan", passive_deletes=True)


class CompanyTenant(Base):
    """A Microsoft tenant listed for a company (2.47.0). A tenant id belongs to one company at most."""

    __tablename__ = "company_tenants"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), unique=True)  # a GUID, lower case
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    company: Mapped[Company] = relationship(back_populates="tenants")


class CustomRole(Base):
    """A role an organisation builds itself (2.47.0, migration 0035, issue #83; app/platform/services/permissions.py)."""

    __tablename__ = "custom_roles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100), unique=True)  # lower(trim(name))
    # {"areas": {"assets": "view" | "edit", ...}, "actions": ["run_connectors", ...]}; read through permissions.clean
    permissions: Mapped[dict | None] = mapped_column(JSONB, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UserInvitation(Base):
    """An emailed link a person uses once to set their own password (2.16.0, migration 0018).

    Only the SHA-256 of the link's token is stored. Written only by app/platform/services/invitations.py.
    """

    __tablename__ = "user_invitations"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    created_by: Mapped[str] = mapped_column(String(254))
    used_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class EndedSession(Base):
    """A browser session that was signed out (#341, migration 0045).

    Each session gets a random id at sign-in; signing out records it here until the session could no longer be
    valid anyway (``expires_at``), so a copied session cookie stops working. Old rows are pruned at sign-out.
    Written only by app/security.py.
    """

    __tablename__ = "ended_sessions"

    sid: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class RateLimit(Base):
    """One rate-limited key's recent events (#412, migration 0049): the shared state of the sign-in, password reset,
    support sign-in and collector registration-code limiters, so every web worker counts the same failures.

    ``hits`` are the times of the key's events still inside the window (at most the limiter's limit); ``expires_at``
    is when the newest leaves it, after which the row is only waiting to be purged (security.purge_rate_limits).
    The table is UNLOGGED in PostgreSQL: it is emptied by a crash, as the in-process limiters were by a restart.
    Written only by app/security.py.
    """

    __tablename__ = "rate_limits"

    scope: Mapped[str] = mapped_column(String(32), primary_key=True)
    key: Mapped[str] = mapped_column(String(130), primary_key=True)
    hits: Mapped[list] = mapped_column(ARRAY(DateTime), default=list)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class AuditEvent(Base):
    """Append-only change log: who changed what, when. The database refuses every edit and delete (migration 0067, #541),
    except the seal columns being filled in once and a person's erasure (docs/AUDIT-INTEGRITY-SPEC.md)."""

    __tablename__ = "audit_events"
    __table_args__ = (UniqueConstraint("seal_seq", name="uq_audit_events_seal_seq"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(254))  # user email, or "connector:defender" etc.
    action: Mapped[str] = mapped_column(String(40))  # create / update / delete / login / sync ...
    entity_type: Mapped[str] = mapped_column(String(40), index=True)
    entity_id: Mapped[int | None] = mapped_column(Integer, index=True, default=None)
    summary: Mapped[str] = mapped_column(String(500))
    changes: Mapped[dict | None] = mapped_column(JSON, default=None)  # {field: [old, new]}
    # The hash chain (3.13.0, #541; app/platform/services/audit_chain.py). Empty until the sealer reaches the row.
    seal_seq: Mapped[int | None] = mapped_column(BigInteger, default=None)  # 1, 2, 3 ... in the order rows were sealed
    prev_hash: Mapped[str | None] = mapped_column(String(64), default=None)  # the previous row's row_hash
    row_hash: Mapped[str | None] = mapped_column(String(64), default=None)  # SHA-256 over this row's content and the two above
    erased_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)  # set when a person's erasure rewrote the row


class AppSetting(Base):
    """Instance-wide settings edited in the app (1.2.0: branding), one JSON value per key.

    Read and written only through app/platform/services/app_settings.py, which audits every change.
    """

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict | list | str | int | float | bool | None] = mapped_column(JSONB, nullable=True, default=None)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    updated_by: Mapped[str | None] = mapped_column(String(254), default=None)


class EmailLog(Base):
    """One email the register tried to send (2.3.0): who to, which email, and the result.

    Written only by app/platform/services/mail.py. Holds no email text beyond the subject and never a
    secret. Rows older than mail.LOG_RETENTION_DAYS are deleted automatically.
    """

    __tablename__ = "email_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    template_key: Mapped[str] = mapped_column(String(40))
    recipient: Mapped[str] = mapped_column(String(254))
    subject: Mapped[str] = mapped_column(String(300))
    transport: Mapped[str] = mapped_column(String(10))  # smtp / graph
    status: Mapped[str] = mapped_column(String(10))  # sent / failed
    error: Mapped[str | None] = mapped_column(String(500), default=None)  # never contains secrets
    actor: Mapped[str] = mapped_column(String(254))


class BackupRun(Base):
    """One backup or restore test result (2.51.0, #88; migration 0038; docs/HOSTED-SERVICE-SPEC.md).

    Written only by ``python -m app.cli backup-record``, which the server's backup scripts call after each nightly copy,
    month-end copy, daily server backup check and restore test. Holds no storage details (no account, container,
    file name or key): organisation admins see when the last backup ran and whether it worked, nothing more.
    """

    __tablename__ = "backup_runs"
    __table_args__ = (CheckConstraint("kind IN ('nightly', 'monthly', 'server', 'restore_test')",
                                      name="ck_backup_runs_kind"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)  # nightly / monthly / server / restore_test
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    finished_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, default=None)
    message: Mapped[str] = mapped_column(String(300), default="")  # scrubbed; never a storage detail


class TelemetryEvent(Base):
    """One use of a feature (2.51.0, #269; migration 0039). Only identifiers and numbers: never contents, names,
    email addresses, search text, filter values, record ids, paths or addresses. ``person`` is a keyed hash
    (services/telemetry.person_ref) whose key is a server setting and never stored in the database."""

    __tablename__ = "telemetry_events"
    __table_args__ = (CheckConstraint("outcome IN ('ok', 'denied', 'error')", name="ck_telemetry_events_outcome"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    feature: Mapped[str] = mapped_column(String(60))
    action: Mapped[str] = mapped_column(String(80))
    role: Mapped[str] = mapped_column(String(20))
    outcome: Mapped[str] = mapped_column(String(10))  # ok / denied / error
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[str] = mapped_column(String(20))
    person: Mapped[str | None] = mapped_column(String(32), default=None)


class TelemetryError(Base):
    """An unhandled error (2.51.0, #269): the feature, the version, the exception's type and its stack as file, line
    and function names only. Never the exception's message or any request data."""

    __tablename__ = "telemetry_errors"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    feature: Mapped[str] = mapped_column(String(60))
    action: Mapped[str] = mapped_column(String(80))
    version: Mapped[str] = mapped_column(String(20))
    error_type: Mapped[str] = mapped_column(String(100))
    stack: Mapped[list | None] = mapped_column(JSONB, default=None)


class TelemetryDaily(Base):
    """Daily totals of telemetry events, kept two years after the events themselves go at 90 days (2.51.0, #269)."""

    __tablename__ = "telemetry_daily"
    __table_args__ = (UniqueConstraint("day", "feature", "action", "role", "outcome", "version",
                                       name="uq_telemetry_daily_key"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    feature: Mapped[str] = mapped_column(String(60))
    action: Mapped[str] = mapped_column(String(80))
    role: Mapped[str] = mapped_column(String(20))
    outcome: Mapped[str] = mapped_column(String(10))
    version: Mapped[str] = mapped_column(String(20))
    count: Mapped[int] = mapped_column(Integer, default=0)
    total_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    max_ms: Mapped[int] = mapped_column(Integer, default=0)
    people: Mapped[int] = mapped_column(Integer, default=0)


class TelemetryWarning(Base):
    """An early-warning rule that fired (2.51.0, #269): at most one notice per rule per week reaches the intake."""

    __tablename__ = "telemetry_warnings"
    __table_args__ = (UniqueConstraint("rule", "week", name="uq_telemetry_warnings_once_a_week"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    rule: Mapped[str] = mapped_column(String(80))
    week: Mapped[str] = mapped_column(String(10))  # ISO year and week, such as 2026-W49
    raised_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    numbers: Mapped[dict | None] = mapped_column(JSONB, default=None)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class JobRun(Base):
    """The result of one scheduled job run from ``python -m app.cli`` (2.50.0, #110; migration 0037).

    ``message`` is the job's own short summary, passed through the log scrubber (no addresses, names or secrets).
    A failed run is also emailed to the support accounts (app/platform/services/job_runs.py). Rows older than 400 days go.
    """

    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    job: Mapped[str] = mapped_column(String(40), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    exit_code: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(String(500), default="")
    notified: Mapped[bool] = mapped_column(Boolean, default=False)


class Job(Base):
    """One unit of background work for the worker (#411, 3.4.0; migration 0048; app/platform/services/jobs.py).

    ``state`` is queued, running, succeeded or failed. A worker claims a queued job whose ``run_at`` has come with
    FOR UPDATE SKIP LOCKED, so two workers never take the same one. ``slot_key`` is unique for ever: a schedule enqueues
    ``name@slot`` and a second worker's insert for the same slot does nothing. ``active_key`` is unique only while the job
    is queued or running (it is cleared when the job ends): "one import of this kind waiting at a time". ``payload`` is
    small and never holds a secret; ``message`` is scrubbed like a log line (no addresses, names or secrets).
    """

    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_claim", "state", "run_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    payload: Mapped[dict | None] = mapped_column(JSONB, default=None)
    actor: Mapped[str] = mapped_column(String(254), default="")
    state: Mapped[str] = mapped_column(String(12), default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    run_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    locked_by: Mapped[str | None] = mapped_column(String(80), default=None)
    slot_key: Mapped[str | None] = mapped_column(String(120), default=None, unique=True)
    active_key: Mapped[str | None] = mapped_column(String(120), default=None, unique=True)
    message: Mapped[str] = mapped_column(String(500), default="")


class JobWorker(Base):
    """A running worker's last sign of life (#411; migration 0048): pages say "no worker is running" from this."""

    __tablename__ = "job_workers"

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    version: Mapped[str] = mapped_column(String(20), default="")


class UserRecoveryCode(Base):
    """One single-use recovery code for a lost phone (2.18.0, migration 0020; app/platform/services/local_mfa.py).

    A code is a 4-character index plus a 10-character secret; only the secret's scrypt hash is stored, found
    by the index, so a sign-in checks one hash. ``used_at`` is set once, by a conditional UPDATE.
    """

    __tablename__ = "user_recovery_codes"
    __table_args__ = (UniqueConstraint("user_id", "code_index", name="uq_user_recovery_codes_user_index"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    code_index: Mapped[str] = mapped_column(String(4))
    code_hash: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class PasswordReset(Base):
    """A single-use password reset link (2.19.0, migration 0021; app/platform/services/password_reset.py).

    Only the SHA-256 of the token is stored. A link works once, until ``expires_at``, and is cancelled by a newer
    request or by any other password change. The per-account hourly limit counts rows by ``created_at``.
    """

    __tablename__ = "password_resets"
    __table_args__ = (Index("ix_password_resets_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class SupportOperator(Base):
    """A support account: how we sign in to a register to answer its reports (2.36.0, migration 0026;
    app/platform/services/support_access.py, docs/PROBLEM-REPORTS-SPEC.md).

    Not a register user and never in ``users``: no register page writes this table. Rows are made, disabled and listed
    only by ``python -m app.cli support-operator``, run on the server. ``mfa_secret`` is the authenticator secret
    encrypted with the install's encryption key; ``mfa_last_step`` stops a code working twice; ``mfa_counter`` is part
    of the session stamp, so a new secret or a disabled account ends every support session.
    """

    __tablename__ = "support_operators"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    display_name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(300))
    mfa_secret: Mapped[str] = mapped_column(Text)
    mfa_last_step: Mapped[int | None] = mapped_column(BigInteger, default=None)
    mfa_counter: Mapped[int] = mapped_column(Integer, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    last_sign_in_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProblemReport(Base):
    """A problem report or a feature request (2.36.0, migration 0026; app/platform/services/problem_reports.py).

    ``uid`` is the report's one identifier at the intake: random, made when the report is saved, sent with every
    attempt, so a retried report is accepted once. ``page_path`` is a path only (services/problem_reports.clean_page).
    The reporter is kept as a link and as copied name and address. ``delivery_*`` track sending to the intake: pending
    until accepted, ``not_set`` when the install has no intake.
    """

    __tablename__ = "problem_reports"
    __table_args__ = (
        CheckConstraint("kind IN ('problem', 'feature')", name="ck_problem_reports_kind"),
        CheckConstraint("status IN ('open', 'answered', 'closed')", name="ck_problem_reports_status"),
        CheckConstraint("delivery_state IN ('pending', 'sent', 'not_set')", name="ck_problem_reports_delivery_state"),
        Index("ix_problem_reports_kind_created", "kind", "created_at"),
        Index("ix_problem_reports_reporter_kind_created", "created_by_id", "kind", "created_at"),
        Index("ix_problem_reports_delivery", "delivery_state", "delivery_next_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    uid: Mapped[str] = mapped_column(String(32), unique=True)
    kind: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(120), default="")
    body: Mapped[str] = mapped_column(Text)
    page_path: Mapped[str] = mapped_column(String(200), default="/")
    app_version: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(10), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    reporter_email: Mapped[str] = mapped_column(String(254))
    reporter_name: Mapped[str] = mapped_column(String(200))
    delivery_state: Mapped[str] = mapped_column(String(12), default="pending")
    delivery_attempts: Mapped[int] = mapped_column(Integer, default=0)
    delivery_next_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    delivery_last_code: Mapped[int | None] = mapped_column(Integer, default=None)  # HTTP status, 0 = no answer
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    replies: Mapped[list["ProblemReply"]] = relationship(
        back_populates="report", cascade="all, delete-orphan", order_by="ProblemReply.id")


class ProblemReply(Base):
    """A reply from support to a report (2.36.0, migration 0026). ``author_label`` is copied, so it reads right after
    the support account is disabled."""

    __tablename__ = "problem_report_replies"

    id: Mapped[int] = mapped_column(primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("problem_reports.id", ondelete="CASCADE"), index=True)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    operator_id: Mapped[int | None] = mapped_column(ForeignKey("support_operators.id", ondelete="SET NULL"),
                                                    default=None)
    author_label: Mapped[str] = mapped_column(String(200))

    report: Mapped[ProblemReport] = relationship(back_populates="replies")


class FeatureSupporter(Base):
    """A person who wants a feature request (2.36.0, migration 0026). The person who asked is the first."""

    __tablename__ = "feature_request_supporters"
    __table_args__ = (UniqueConstraint("report_id", "user_id", name="uq_feature_request_supporters_report_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("problem_reports.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

# API tokens for /api/v1, plus the helpers that issue and check them.
#
# Design
# - The plaintext token is shown once, at creation. Only its SHA-256 is stored, so a
#   database leak does not hand out working tokens. Tokens are 256-bit random values,
#   so an unsalted fast hash is adequate (there is nothing to brute-force).
# - A token acts as the user who created it, limited to the permissions (``scopes``) the admin
#   ticked when making it (2.23.0, SCOPES below). It never grants more than its creator has: a
#   write also needs the creator to be an editor or admin at the time of the call. If the creator
#   is deactivated, the token stops working. Tokens made before 2.23.0 hold "read" only.
# - 3.13.0 (#540, docs/WRITE-TOKENS-SPEC.md "Expiry and service accounts"): every token expires, at most 365 days after
#   it is made (90 by default). A token belongs either to a person (``created_by``, as before) or to a service account
#   (``service_account_id``, a separate entity that acts with its own role and outlives the person who set it up).
# - Lookups compare hashes through the database index; the hash, not the token, is
#   what is compared, so timing reveals nothing useful.

# Prefixes a presented token may carry: new tokens use TOKEN_PREFIX, older ones a legacy prefix.
# Tokens are looked up by hash, so this check is only a cheap filter, not the credential test.
ACCEPTED_TOKEN_PREFIXES: tuple[str, ...] = (TOKEN_PREFIX, *LEGACY_TOKEN_PREFIXES)
_LAST_USED_GRANULARITY_SECONDS = 300  # avoid a write on every API call

# 2.23.0: what a token may do. The organisation picks any of them per token; "read" alone is the default.
SCOPES: dict[str, str] = {
    "read": "Read the register",
    "assets:create": "Add assets",
    "assets:update": "Change assets",
    "assets:retire": "Retire assets, or bring retired ones back",
    "requests:create": "Add software requests",
}
# 3.1.0 (issue 326): one line per permission on the API tokens page, saying what it allows.
SCOPE_HELP: dict[str, str] = {
    "read": "Assets, contracts, people and requests, as the person who made the token sees them.",
    "assets:create": "Create new assets.",
    "assets:update": "Edit assets that exist. Cannot retire them.",
    "assets:retire": "Kept apart from changing, so a feed that updates assets cannot retire them.",
    "requests:create": "Raise a software request on someone’s behalf.",
}
DEFAULT_SCOPES: tuple[str, ...] = ("read",)


MAX_LIFETIME_DAYS = 365  # 3.13.0 (#540): the longest a token may live
DEFAULT_LIFETIME_DAYS = 90
LIFETIME_CHOICES: tuple[int, ...] = (30, 90, 180, 365)
SERVICE_ACCOUNT_ROLES: tuple[str, ...] = ("viewer", "editor")  # what an integration may act as (an editor may change)


def _default_expiry() -> datetime:
    return utcnow() + timedelta(days=DEFAULT_LIFETIME_DAYS)


class ServiceAccount(Base):
    """A non-person identity an integration acts as (3.13.0, #540, migration 0066). It is a separate entity, not a token
    mode: it has its own role, can be disabled (which stops every token it owns at once) and is not removed when the
    person who set it up leaves (``created_by`` is set to NULL)."""

    __tablename__ = "service_accounts"
    __table_args__ = (CheckConstraint("role IN ('viewer', 'editor')", name="ck_service_accounts_role"),
                      UniqueConstraint("name", name="uq_service_accounts_name"))

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(String(500), default="", server_default="")
    role: Mapped[str] = mapped_column(String(20), default="viewer")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class AccessReview(Base):
    """Current responsibility for one source in a company. Missing rows mean unassigned."""

    __tablename__ = "access_reviews"
    __table_args__ = (
        UniqueConstraint("company_id", "kind", "subject_id", name="uq_access_review_subject"),
        CheckConstraint("kind IN ('person', 'service', 'integration', 'assistant')", name="ck_access_review_kind"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String(16))
    subject_id: Mapped[int] = mapped_column(Integer)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    purpose: Mapped[str] = mapped_column(String(500), default="")
    next_review: Mapped[date] = mapped_column(Date)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    __mapper_args__ = {"version_id_col": revision}


class AccessDecision(Base):
    """Dated evidence. Historical person identifiers survive changes to the current assignment."""

    __tablename__ = "access_decisions"
    __table_args__ = (
        UniqueConstraint("review_id", "revision", name="uq_access_decision_revision"),
        CheckConstraint("outcome IN ('retain', 'change', 'remove')", name="ck_access_decision_outcome"),
        CheckConstraint("length(trim(reason)) > 0", name="ck_access_decision_reason"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[int] = mapped_column(ForeignKey("access_reviews.id", ondelete="RESTRICT"))
    revision: Mapped[int] = mapped_column(Integer)
    reviewer_id: Mapped[int] = mapped_column(Integer)
    owner_id: Mapped[int] = mapped_column(Integer)
    purpose: Mapped[str] = mapped_column(String(500))
    outcome: Mapped[str] = mapped_column(String(10))
    reason: Mapped[str] = mapped_column(String(500))
    reviewed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    next_review: Mapped[date] = mapped_column(Date)
    permissions: Mapped[list[str]] = mapped_column(JSONB)


class ApiToken(Base):
    __tablename__ = "api_tokens"
    __table_args__ = (
        # A token has exactly one owner: a person or a service account (3.13.0, #540).
        CheckConstraint("(created_by IS NULL) <> (service_account_id IS NULL)", name="ck_api_tokens_one_owner"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # The person who owns the token. NULL for a service account's token: its owner is the account, so removing the
    # person who issued it must not remove it (that person is ``issued_by``, which is set to NULL instead).
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    scopes: Mapped[list] = mapped_column(JSONB, default=lambda: list(DEFAULT_SCOPES), server_default=text("""'["read"]'::jsonb"""))  # 2.23.0, migration 0024; #158 JSONB
    # 3.13.0 (#540, migration 0066)
    expires_at: Mapped[datetime] = mapped_column(DateTime, default=_default_expiry)
    expiry_recorded_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)  # the "expire" audit row is written once
    service_account_id: Mapped[int | None] = mapped_column(ForeignKey("service_accounts.id", ondelete="CASCADE"),
                                                           index=True, default=None)
    issued_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    warned_days: Mapped[int | None] = mapped_column(Integer, default=None)  # the smallest warning threshold already sent

    creator: Mapped[User | None] = relationship(foreign_keys=[created_by])
    service_account: Mapped[ServiceAccount | None] = relationship()

    def allows(self, scope: str) -> bool:
        """True when this token holds ``scope`` (an unknown stored value grants nothing)."""
        return scope in SCOPES and scope in (self.scopes or [])

    def is_expired(self, now: datetime | None = None) -> bool:
        return self.expires_at is not None and self.expires_at <= (now or utcnow())

    def days_left(self, now: datetime | None = None) -> int:
        """Whole days until expiry, rounded up; 0 or less once expired."""
        days = (self.expires_at - (now or utcnow())).total_seconds() / 86400
        return math.ceil(days) if days > 0 else math.floor(days)

    @property
    def owner_name(self) -> str:
        if self.service_account is not None:
            return self.service_account.name
        return self.creator.display_name if self.creator is not None else "removed person"


def hash_token(token: str) -> str:
    """Hex SHA-256 of a plaintext token."""
    return hashlib.sha256(token.encode()).hexdigest()


def clean_scopes(chosen) -> list[str]:
    """The known scopes among ``chosen``, in SCOPES order. Raises ValueError for an unknown one or none."""
    chosen = list(chosen or [])
    unknown = [s for s in chosen if s not in SCOPES]
    if unknown:
        raise ValueError(f"Unknown permission: {str(unknown[0])[:40]}")
    picked = [s for s in SCOPES if s in chosen]
    if not picked:
        raise ValueError("Choose at least one permission.")
    return picked


def expiry_from(lifetime_days=None, on=None, now: datetime | None = None) -> datetime:
    """When a token made now expires (3.13.0, #540). ``lifetime_days`` is a number of days; ``on`` is a date
    (``YYYY-MM-DD``, valid to the end of that day) and wins when given. Raises ValueError when the lifetime is not at
    least one day or is longer than MAX_LIFETIME_DAYS."""
    now = now or utcnow()
    limit = f"A token can last at most {MAX_LIFETIME_DAYS} days."
    if on not in (None, ""):
        try:
            day = date.fromisoformat(str(on).strip())
        except ValueError:
            raise ValueError("Enter the expiry date as year-month-day.") from None
        when = datetime(day.year, day.month, day.day, 23, 59, 59)
        if when <= now:
            raise ValueError("The expiry date must be in the future.")
        if when > now + timedelta(days=MAX_LIFETIME_DAYS):
            raise ValueError(limit)
        return when
    if lifetime_days in (None, ""):
        lifetime_days = DEFAULT_LIFETIME_DAYS
    try:
        days = int(str(lifetime_days).strip())
    except ValueError:
        raise ValueError("Choose how long the token lasts.") from None
    if days < 1:
        raise ValueError("A token must last at least one day.")
    if days > MAX_LIFETIME_DAYS:
        raise ValueError(limit)
    return now + timedelta(days=days)


def issue_token(db: Session, name: str, creator: User, scopes=DEFAULT_SCOPES, lifetime_days=None, *,
                expires_at: datetime | None = None, service_account: ServiceAccount | None = None) -> tuple[ApiToken, str]:
    """Create a token row and return it with the plaintext (show once, never store or log it).

    The token lasts ``lifetime_days`` (90 by default, 365 at most) unless ``expires_at`` is given (rotation keeps the
    old token's own date, already checked). For a person's token ``creator`` owns it. With ``service_account`` the
    account owns it and ``creator`` is only recorded as who issued it. Flushes but does not commit; the caller
    commits and writes the audit event.
    """
    plaintext = TOKEN_PREFIX + secrets.token_urlsafe(32)
    expires = expires_at or expiry_from(lifetime_days)
    row = ApiToken(name=name.strip()[:200], token_sha256=hash_token(plaintext), scopes=clean_scopes(scopes),
                   expires_at=expires, created_by=None if service_account else creator.id,
                   service_account_id=service_account.id if service_account else None,
                   issued_by=creator.id if service_account else None)
    db.add(row)
    db.flush()
    return row, plaintext


def user_for_token(db: Session, token: str) -> User | None:
    """The active creator of an active token, or None (see token_and_user)."""
    found = token_and_user(db, token)
    return None if found is None else found[1]


def _stamp_use(db: Session, row: ApiToken) -> None:
    now = utcnow()
    if row.last_used_at is None or (now - row.last_used_at).total_seconds() > _LAST_USED_GRANULARITY_SECONDS:
        row.last_used_at = now
        try:
            db.commit()
        except OperationalError:
            db.rollback()


def resolve_token(db: Session, token: str) -> tuple[ApiToken | None, User | None, str | None]:
    """(token, who it acts as, why not) for a presented API token (3.13.0, #540). ``who`` is the owning person, or for a
    service account's token a stand-in person built from the account (app/platform/services/service_accounts.py). When
    the token cannot be used, ``who`` is None and ``why`` is a fixed phrase: "expired" or "service account disabled"
    for a token the register knows, or "" for one that is revoked, unknown or owned by someone no longer active (the
    caller words those as before). The row is returned whenever one was found, so the caller can name it."""
    if not token or not token.startswith(ACCEPTED_TOKEN_PREFIXES) or len(token) > 200:
        return None, None, ""
    row = db.query(ApiToken).filter(ApiToken.token_sha256 == hash_token(token)).one_or_none()
    if row is None or not row.is_active:
        return row, None, ""
    if row.is_expired():
        return row, None, "expired"
    if row.service_account_id is not None:
        account = db.get(ServiceAccount, row.service_account_id)
        if account is None or not account.is_active:
            return row, None, "service account disabled"
        from app.platform.services import service_accounts

        who = service_accounts.principal(db, account)
    else:
        who = db.get(User, row.created_by) if row.created_by is not None else None
        if who is None or not who.is_active:
            return row, None, ""
    _stamp_use(db, row)
    return row, who, None


def token_and_user(db: Session, token: str) -> tuple[ApiToken, User] | None:
    """The usable token and its active creator, or None (revoked, expired, unknown, or a service account's token: only
    the API routes take those, through resolve_token). Updates last_used_at at most every 5 minutes.

    The stamp is best effort: a locked database must never fail an API call.
    """
    row, who, why = resolve_token(db, token)
    if row is None or who is None or row.service_account_id is not None:
        return None
    return row, who


# ------------------------------------------------------------------ links follow the address they were sent to
@event.listens_for(Session, "before_flush")
def _cancel_links_on_email_change(session: Session, _flush_context: Any, _instances: Any) -> None:
    """A changed email address cancels the account's open invitation and password reset links (after 3.19.1).

    A link went to the old address, so whoever reads that mailbox could still set the password of the account at its
    new one. Enforced here so every path that changes an address is covered; a change of letter case alone is the same
    address. Bulk ``update`` statements do not pass through here (erasure deletes the links itself). The count of
    links that were still usable is left in ``session.info["cancelled_links"]`` for the page that made the change, and
    ``session.info["audit_actor"]`` names who made it.
    """
    for person in list(session.dirty):
        if not isinstance(person, User) or person.id is None:
            continue
        history = inspect(person).attrs.email.history
        if not history.added:
            continue
        old = history.deleted[0] if history.deleted else None
        if old is not None and old.lower() == (history.added[0] or "").lower():
            continue
        now = utcnow()
        found = {}
        with session.no_autoflush:
            for name, model in (("invitations", UserInvitation), ("resets", PasswordReset)):
                rows = session.query(model).filter(model.user_id == person.id, model.used_at.is_(None),
                                                   model.cancelled_at.is_(None)).all()
                found[name] = sum(1 for row in rows if row.expires_at > now)
                for row in rows:
                    row.cancelled_at = now
        if not any(found.values()):
            continue
        session.info["cancelled_links"] = found
        session.add(AuditEvent(
            actor=str(session.info.get("audit_actor") or "system")[:254], action="update", entity_type="user",
            entity_id=person.id,
            summary=(f"Cancelled {found['invitations']} invitation and {found['resets']} password reset links of "
                     f"{old or 'an account'} because its email address changed")[:500]))
