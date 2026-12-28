"""Person erasure and subject access: the platform's kinds of record (issue #498; app/platform/services/pseudonymise.py).

The audit log is the one place the app otherwise never edits: erasing a person is the single sanctioned exception, and it
replaces the person's identifying values with their token and keeps every event, its time, its action and its record.
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Integer, JSON, MetaData, String, Table, Text, and_, or_, select, text
from sqlalchemy.orm import Session

from app.models import (
    AccessDecision, AccessReview, ApiToken, AppSetting, AuditEvent, EmailLog, Job, PasswordReset,
    ProblemReply, ProblemReport, SignInAccount,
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
_QUICK_ANSWER_DRAFTS = Table(
    "quick_answer_drafts", _RESIDUAL,
    Column("id", Integer, primary_key=True),
    Column("report_id", Integer),
    Column("requested_by", String(254)),
    Column("status", String(20)),
    Column("token_expires_at", DateTime),
    Column("text", Text),
    Column("failure", String(200)),
    Column("outcome", String(20)),
    Column("created_at", DateTime),
    Column("finished_at", DateTime),
    Column("decided_at", DateTime),
)
_QUICK_ANSWER_LOOKUPS = Table(
    "quick_answer_lookups", _RESIDUAL,
    Column("id", Integer, primary_key=True),
    Column("draft_id", Integer),
    Column("tool", String(60)),
    Column("arguments", JSON),
    Column("results", Integer),
    Column("outcome", String(20)),
    Column("at", DateTime),
)


def _draft_where(i: Ident):
    about_them = _QUICK_ANSWER_DRAFTS.c.report_id.in_(select(ProblemReport.id).where(or_(
        ProblemReport.created_by_id == i.person_id, i.email_match(ProblemReport.reporter_email))))
    return or_(i.email_match(_QUICK_ANSWER_DRAFTS.c.requested_by), i.contains_email(_QUICK_ANSWER_DRAFTS.c.text), about_them)


def _lookup_where(i: Ident):
    return i.json_contains_email(_QUICK_ANSWER_LOOKUPS.c.arguments)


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


def _report_where(i: Ident):
    return or_(ProblemReport.created_by_id == i.person_id, i.email_match(ProblemReport.reporter_email),
               i.contains_email(ProblemReport.title), i.contains_email(ProblemReport.body))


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
    Kind("quick_answer_drafts", "Quick answer drafts", _QUICK_ANSWER_DRAFTS, _draft_where,
         replace(_QUICK_ANSWER_DRAFTS, _draft_where, emails=["requested_by"], tied_text=["text", "failure"]),
         "Who asked for a draft, and the draft text of an answer to their report (which can name them)",
         "Their address and name in the text replaced by their token"),
    Kind("quick_answer_lookups", "Quick answer lookups", _QUICK_ANSWER_LOOKUPS, _lookup_where,
         replace(_QUICK_ANSWER_LOOKUPS, json_cols=["arguments"]),
         "Search terms a model used, if they held their address", "Replaced by their token address",
         ("id", "draft_id", "tool", "arguments", "at")),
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
    Kind("problem_reports", "Problem reports and feature requests", ProblemReport, _report_where,
         replace(ProblemReport, _report_where, emails=["reporter_email"], tied_text=["title", "body"],
                 name_when=[("reporter_name", lambda i: or_(ProblemReport.created_by_id == i.person_id,
                                                            i.email_match(ProblemReport.reporter_email)))]),
         "Who sent it (a link, a copied name and a copied address) and what they wrote",
         "Copied name and address replaced by their token; their own addresses and name in the text replaced"),
    Kind("problem_report_replies", "Replies to problem reports", ProblemReply,
         lambda i: i.contains_email(ProblemReply.body), replace(ProblemReply, text=["body"]),
         "Their address, if a reply quotes it", "Their address replaced by their token address"),
    Kind("jobs", "Background jobs", Job, lambda i: i.email_match(Job.actor),
         replace(Job, emails=["actor"]), "Who started the job", "Replaced by their token address"),
    Kind("app_settings_actor", "Who last changed a setting", AppSetting, lambda i: i.email_match(AppSetting.updated_by),
         replace(AppSetting, emails=["updated_by"]), "Their email as the person who last saved a setting",
         "Replaced by their token address; the setting's value is never touched",
         ("key", "updated_at", "updated_by")),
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
