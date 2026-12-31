"""Person erasure and subject access: the platform's kinds of record (issue #498; app/platform/services/pseudonymise.py).

The audit log is the one place the app otherwise never edits: erasing a person is the single sanctioned exception, and it
replaces the person's identifying values with their token and keeps every event, its time, its action and its record.
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Integer, MetaData, String, Table, Text, and_, or_, select, text
from sqlalchemy.orm import Session

from app.models import (
    AccessDecision, AccessReview, ApiToken, AppSetting, AuditEvent, EmailLog, FindingTriageDecision,
    FirstDiscoverySnapshot, Job, PasswordReset, SetupStageState, SignInAccount,
    UserInvitation, UserRecoveryCode,
)
from app.platform.services.pseudonymise import Ident, Kind, delete_rows, replace

# Residual tables written by Assizio Intelligence that stay in the database after a downgrade to Core (#1005, #1007).
# Kept on a private MetaData (never Base.metadata) so Core migrations and autogenerate stay free of commercial models,
# while stored_kinds() automatically skips absent tables on fresh Core installs and scrubs/exports them when present.
_RESIDUAL = MetaData()
_ASSISTANT_PREVIEWS = Table(
    "assistant_previews", _RESIDUAL,
    Column("id", Integer, primary_key=True),
    Column("user_id", Integer),
    Column("tool", String(60)),
    Column("summary", Text),
    Column("created_at", DateTime),
    Column("used_at", DateTime),
)
_ASSISTANT_CALLS = Table(
    "assistant_calls", _RESIDUAL,
    Column("id", Integer, primary_key=True),
    Column("user_id", Integer),
    Column("grant_id", Integer),
    Column("api_token_id", Integer),
    Column("tool", String(60)),
    Column("outcome", String(20)),
    Column("at", DateTime),
)
_ASSISTANT_CODES = Table(
    "assistant_codes", _RESIDUAL,
    Column("id", Integer, primary_key=True),
    Column("client_id", String(500)),
    Column("user_id", Integer),
    Column("created_at", DateTime),
    Column("expires_at", DateTime),
    Column("used_at", DateTime),
)
_ASSISTANT_GRANTS = Table(
    "assistant_grants", _RESIDUAL,
    Column("id", Integer, primary_key=True),
    Column("user_id", Integer),
    Column("client_id", String(500)),
    Column("client_name", String(100)),
    Column("resource", String(300)),
    Column("can_change", Boolean),
    Column("via", String(10)),
    Column("mfa", Boolean),
    Column("access_expires_at", DateTime),
    Column("refresh_expires_at", DateTime),
    Column("created_at", DateTime),
    Column("last_used_at", DateTime),
    Column("revoked_at", DateTime),
    Column("revoked_reason", String(100)),
)


def _decision_roles(i: Ident):
    """Use the owner at this revision, even if responsibility has since changed."""
    personal_reviews = select(AccessReview.id).where(
        AccessReview.kind == "person", AccessReview.subject_id == i.person_id)
    return {
        "reviewer": AccessDecision.reviewer_id == i.person_id,
        "owner": AccessDecision.owner_id == i.person_id,
        "subject": AccessDecision.review_id.in_(personal_reviews),
    }


def _audit_where(i: Ident):
    return or_(i.email_match(AuditEvent.actor), i.contains_email(AuditEvent.summary),
               i.json_contains_email(AuditEvent.changes),
               and_(AuditEvent.entity_type == "person", AuditEvent.entity_id == i.person_id))


_replace_audit = replace(AuditEvent, _audit_where, emails=["actor"], tied_text=["summary"], tied_json=["changes"])


def _scrub_audit(db: Session, i: Ident) -> int:
    """Pseudonymise the audit log under the database's one erasure exception (#541, migration 0067): the setting lasts for
    this transaction only, and the database stamps ``erased_at`` on each row whose text changed. The ids of those rows
    are kept on ``i.audit_rows`` for the erasure event, which lists them so verification can tell an erasure from an edit."""
    candidates = [row.id for row in db.execute(select(AuditEvent.id).where(_audit_where(i)))]
    before = _audit_text(db, candidates)
    db.execute(text("SELECT set_config('assizio.audit_erasure', 'on', true)"))
    count = _replace_audit(db, i)  # on an error the transaction is rolled back, and the setting goes with it
    db.execute(text("SELECT set_config('assizio.audit_erasure', 'off', true)"))
    after = _audit_text(db, candidates)
    i.audit_rows = sorted(key for key, value in after.items() if before.get(key) != value)
    return count


def _audit_text(db: Session, ids: list[int]) -> dict[int, tuple]:
    out: dict[int, tuple] = {}
    for start in range(0, len(ids), 5000):
        chunk = ids[start:start + 5000]
        for row in db.execute(select(AuditEvent.id, AuditEvent.actor, AuditEvent.summary, AuditEvent.changes)
                              .where(AuditEvent.id.in_(chunk))):
            out[row.id] = (row.actor, row.summary, repr(row.changes))
    return out


def _setup_stage_roles(i: Ident):
    return {
        "author": or_(SetupStageState.updated_by_id == i.person_id, i.email_match(SetupStageState.updated_by_email)),
        "mentioned": i.contains_email(SetupStageState.note),
    }


def _scrub_setup_stages(db: Session, ident: Ident) -> int:
    from sqlalchemy import update

    where = lambda i: or_(*_setup_stage_roles(i).values())
    n = replace(SetupStageState, where, emails=["updated_by_email"], tied_text=["note"])(db, ident)
    res = db.execute(
        update(SetupStageState)
        .where(
            SetupStageState.updated_by_id == ident.person_id,
            SetupStageState.updated_by_email != ident.token_email,
        )
        .values(updated_by_email=ident.token_email)
        .execution_options(synchronize_session=False)
    )
    return int(n) + int(getattr(res, "rowcount", 0) or 0)


def _triage_decision_roles(i: Ident):
    return {
        "decider": or_(
            FindingTriageDecision.decided_by_id == i.person_id,
            i.email_match(FindingTriageDecision.decided_by_email),
        ),
        "assignee": FindingTriageDecision.assigned_user_id == i.person_id,
        "mentioned": i.contains_email(FindingTriageDecision.justification),
    }


def _scrub_triage_decisions(db: Session, ident: Ident) -> int:
    from sqlalchemy import update

    where = lambda i: or_(*_triage_decision_roles(i).values())
    n = replace(FindingTriageDecision, where, emails=["decided_by_email"], tied_text=["justification"])(db, ident)
    res = db.execute(
        update(FindingTriageDecision)
        .where(
            FindingTriageDecision.decided_by_id == ident.person_id,
            FindingTriageDecision.decided_by_email != ident.token_email,
        )
        .values(decided_by_email=ident.token_email)
        .execution_options(synchronize_session=False)
    )
    return int(n) + int(getattr(res, "rowcount", 0) or 0)


def _discovery_snapshot_roles(i: Ident):
    return {
        "capturer": or_(
            FirstDiscoverySnapshot.captured_by_id == i.person_id,
            i.email_match(FirstDiscoverySnapshot.captured_by_email),
        ),
        "mentioned": i.contains_email(FirstDiscoverySnapshot.label),
    }


def _scrub_discovery_snapshots(db: Session, ident: Ident) -> int:
    from sqlalchemy import update

    where = lambda i: or_(*_discovery_snapshot_roles(i).values())
    n = replace(FirstDiscoverySnapshot, where, emails=["captured_by_email"], tied_text=["label"])(db, ident)
    res = db.execute(
        update(FirstDiscoverySnapshot)
        .where(
            FirstDiscoverySnapshot.captured_by_id == ident.person_id,
            FirstDiscoverySnapshot.captured_by_email != ident.token_email,
        )
        .values(captured_by_email=ident.token_email)
        .execution_options(synchronize_session=False)
    )
    return int(n) + int(getattr(res, "rowcount", 0) or 0)


def _email_where(i: Ident):
    return or_(i.email_match(EmailLog.recipient), i.email_match(EmailLog.actor), i.contains_email(EmailLog.subject),
               i.contains_email(EmailLog.error))


KINDS: tuple[Kind, ...] = (
    Kind("assistant_previews", "Assistant proposed changes", _ASSISTANT_PREVIEWS,
         lambda i: _ASSISTANT_PREVIEWS.c.user_id == i.person_id,
         delete_rows(_ASSISTANT_PREVIEWS, lambda i: _ASSISTANT_PREVIEWS.c.user_id == i.person_id),
         "Changes an assistant proposed for them (kept as hashes and a summary)", "Deleted",
         ("id", "tool", "summary", "created_at", "used_at")),
    Kind("assistant_calls", "Assistant tool calls", _ASSISTANT_CALLS,
         lambda i: _ASSISTANT_CALLS.c.user_id == i.person_id,
         delete_rows(_ASSISTANT_CALLS, lambda i: _ASSISTANT_CALLS.c.user_id == i.person_id),
         "Which assistant tools were called as them, and when", "Deleted"),
    Kind("assistant_codes", "Assistant sign-in codes", _ASSISTANT_CODES,
         lambda i: _ASSISTANT_CODES.c.user_id == i.person_id,
         delete_rows(_ASSISTANT_CODES, lambda i: _ASSISTANT_CODES.c.user_id == i.person_id),
         "Short-lived authorisation codes (hashed)", "Deleted",
         ("id", "client_id", "created_at", "expires_at", "used_at")),
    Kind("assistant_grants", "Connected assistants", _ASSISTANT_GRANTS,
         lambda i: _ASSISTANT_GRANTS.c.user_id == i.person_id,
         delete_rows(_ASSISTANT_GRANTS, lambda i: _ASSISTANT_GRANTS.c.user_id == i.person_id),
         "Assistants they connected (tokens kept as hashes, never exported)", "Deleted, so the assistants lose access"),
    Kind("audit_log", "Audit log", AuditEvent, _audit_where, _scrub_audit,
         "Their email as the actor of what they did, and their name and email in the summaries and changes of events about them",
         "Name and email replaced by their token; every event, its time, action and record kept",
         ("id", "at", "actor", "action", "entity_type", "entity_id", "summary", "changes")),
    Kind("access_decisions", "Access review decisions", AccessDecision,
         lambda i: or_(*_decision_roles(i).values()), lambda db, i: 0,
         "Decisions they reviewed, owned or were the subject of",
         "Decision history retained with the links to the pseudonymised person",
         ("id", "review_id", "revision", "outcome", "reviewed_at", "next_review"),
         derived_columns=_decision_roles),
    Kind("email_log", "Email log", EmailLog,
         _email_where,
         replace(EmailLog, _email_where, emails=["recipient", "actor"], tied_text=["subject", "error"]),
         "The address an email was sent to, who started it, and any address in its subject or error",
         "Address replaced by their token address; the subject, time and result kept"),
    Kind("jobs", "Background jobs", Job, lambda i: i.email_match(Job.actor),
         replace(Job, emails=["actor"]), "Who started the job", "Replaced by their token address"),
    Kind("app_settings_actor", "Who last changed a setting", AppSetting, lambda i: i.email_match(AppSetting.updated_by),
         replace(AppSetting, emails=["updated_by"]), "Their email as the person who last saved a setting",
         "Replaced by their token address; the setting's value is never touched",
         ("key", "updated_at", "updated_by")),
    Kind("setup_stage_states", "Guided setup stage updates", SetupStageState,
         lambda i: or_(*_setup_stage_roles(i).values()),
         _scrub_setup_stages,
         "Guided setup stage updates they made or are named in (leaves out other people's addresses)",
         "Address replaced by their token address; the stage status and timestamp stay",
         ("id", "stage_key", "status", "updated_at", "note"),
         derived_columns=_setup_stage_roles),
    Kind("finding_triage_decisions", "Setup finding triage decisions", FindingTriageDecision,
         lambda i: or_(*_triage_decision_roles(i).values()),
         _scrub_triage_decisions,
         "Setup finding disposition decisions they made, were assigned, or are named in (leaves out other people's addresses)",
         "Address replaced by their token address; the disposition record stays as evidence",
         ("id", "rule_key", "severity", "disposition", "defer_until", "justification", "decided_at"),
         derived_columns=_triage_decision_roles),
    Kind("first_discovery_snapshots", "First-discovery baseline snapshots", FirstDiscoverySnapshot,
         lambda i: or_(*_discovery_snapshot_roles(i).values()),
         _scrub_discovery_snapshots,
         "First-discovery baseline snapshots they captured or are named in (leaves out other people's addresses)",
         "Address replaced by their token address; the snapshot metrics stay",
         ("id", "label", "kind", "captured_at"),
         derived_columns=_discovery_snapshot_roles),
    Kind("invitations", "Invitation links", UserInvitation,
         lambda i: or_(UserInvitation.user_id == i.person_id, i.email_match(UserInvitation.created_by)),
         lambda db, i: (delete_rows(UserInvitation, lambda x: UserInvitation.user_id == x.person_id)(db, i)
                        + replace(UserInvitation, emails=["created_by"])(db, i)),
         "Links sent to them (kept as a hash), and links they sent to others",
         "Links sent to them deleted; the sender on links they sent replaced by their token address"),
    Kind("recovery_codes", "Authenticator recovery codes", UserRecoveryCode,
         lambda i: UserRecoveryCode.user_id == i.person_id, delete_rows(UserRecoveryCode, lambda i: UserRecoveryCode.user_id == i.person_id),
         "Hashes of their one-use recovery codes", "Deleted"),
    Kind("password_resets", "Password reset links", PasswordReset, lambda i: PasswordReset.user_id == i.person_id,
         delete_rows(PasswordReset, lambda i: PasswordReset.user_id == i.person_id),
         "Hashes of their password reset links", "Deleted"),
    Kind("api_tokens", "API tokens", ApiToken, lambda i: ApiToken.created_by == i.person_id,
         delete_rows(ApiToken, lambda i: ApiToken.created_by == i.person_id),
         "Tokens they made (kept as a hash), with name, permissions and last use", "Deleted, so they stop working"),
    Kind("sign_in", "Sign-in account", SignInAccount, lambda i: SignInAccount.person_id == i.person_id,
         delete_rows(SignInAccount, lambda i: SignInAccount.person_id == i.person_id),
         "Role, password (as a hash, never exported), authenticator secret (never exported), Microsoft tenant and object id, last sign-in",
         "Deleted: they can no longer sign in, by password or by Microsoft"),
)
