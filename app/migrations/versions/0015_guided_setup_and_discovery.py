"""Add 7-stage guided setup state, per-group finding triage decisions, and first-discovery snapshots (Wave 21, Items 26-28).

Preserves Wave 5's ``companies.implementation_mode_*`` columns as the authoritative notification-pausing
gate (M7) and adds:
- ``setup_stage_states``: per-company status for the 7 skippable onboarding stages
  (``connect``, ``discover``, ``compare``, ``reconcile``, ``assign``, ``govern``, ``go_live``).
- ``finding_triage_decisions``: audited per-finding-group disposition decisions
  (``investigate_now``, ``assign_team``, ``defer_until``, ``accept_risk``) written alongside
  Wave 17 Governance Inbox case updates.
- ``first_discovery_snapshots``: point-in-time three-valued metric baselines for onboarding-vs-now
  pilot comparisons (``#587``).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-31
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

STAGE_KEY_CHECK = (
    "stage_key IN ('connect', 'discover', 'compare', 'reconcile', 'assign', 'govern', 'go_live')"
)
STAGE_STATUS_CHECK = "status IN ('pending', 'in_progress', 'completed', 'skipped')"
TRIAGE_DISPOSITION_CHECK = (
    "disposition IN ('investigate_now', 'assign_team', 'defer_until', 'accept_risk')"
)
TRIAGE_SEVERITY_CHECK = "severity IN ('all', 'critical', 'high', 'medium', 'low', 'info')"
TRIAGE_AFFECTED_CHECK = "affected_count >= 0"
TRIAGE_DEFER_CHECK = "(disposition != 'defer_until') OR (defer_until IS NOT NULL)"
TRIAGE_ACCEPT_CHECK = "(disposition != 'accept_risk') OR (LENGTH(BTRIM(justification)) >= 10)"
SNAPSHOT_KIND_CHECK = "kind IN ('onboarding', 'milestone', 'go_live')"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "setup_stage_states" not in tables:
        op.create_table(
            "setup_stage_states",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("company_id", sa.Integer(), nullable=False),
            sa.Column("stage_key", sa.String(length=32), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("TIMEZONE('utc', NOW())")),
            sa.Column("updated_by_id", sa.Integer(), nullable=True),
            sa.Column("updated_by_email", sa.String(length=254), nullable=False, server_default=""),
            sa.Column("note", sa.String(length=300), nullable=False, server_default=""),
            sa.CheckConstraint(STAGE_KEY_CHECK, name="ck_setup_stage_states_stage_key"),
            sa.CheckConstraint(STAGE_STATUS_CHECK, name="ck_setup_stage_states_status"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["updated_by_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("company_id", "stage_key", name="uq_setup_stage_states_company_stage"),
        )
        op.create_index("ix_setup_stage_states_company_id", "setup_stage_states", ["company_id"], unique=False)
        op.create_index("ix_setup_stage_states_updated_by_id", "setup_stage_states", ["updated_by_id"], unique=False)

    if "finding_triage_decisions" not in tables:
        op.create_table(
            "finding_triage_decisions",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("company_id", sa.Integer(), nullable=False),
            sa.Column("rule_key", sa.String(length=60), nullable=False),
            sa.Column("severity", sa.String(length=20), nullable=False, server_default="all"),
            sa.Column("disposition", sa.String(length=30), nullable=False),
            sa.Column("assigned_team_id", sa.Integer(), nullable=True),
            sa.Column("assigned_user_id", sa.Integer(), nullable=True),
            sa.Column("defer_until", sa.Date(), nullable=True),
            sa.Column("justification", sa.String(length=500), nullable=False, server_default=""),
            sa.Column("affected_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("decided_by_id", sa.Integer(), nullable=True),
            sa.Column("decided_by_email", sa.String(length=254), nullable=False, server_default=""),
            sa.Column("decided_at", sa.DateTime(), nullable=False, server_default=sa.text("TIMEZONE('utc', NOW())")),
            sa.CheckConstraint(TRIAGE_DISPOSITION_CHECK, name="ck_finding_triage_decisions_disposition"),
            sa.CheckConstraint(TRIAGE_SEVERITY_CHECK, name="ck_finding_triage_decisions_severity"),
            sa.CheckConstraint(TRIAGE_AFFECTED_CHECK, name="ck_finding_triage_decisions_affected_count"),
            sa.CheckConstraint(TRIAGE_DEFER_CHECK, name="ck_finding_triage_decisions_defer"),
            sa.CheckConstraint(TRIAGE_ACCEPT_CHECK, name="ck_finding_triage_decisions_accept"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["assigned_team_id"], ["teams.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["assigned_user_id"], ["users.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["decided_by_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_finding_triage_decisions_company_id", "finding_triage_decisions", ["company_id"], unique=False)
        op.create_index(
            "ix_finding_triage_decisions_company_rule",
            "finding_triage_decisions",
            ["company_id", "rule_key", "decided_at"],
            unique=False,
        )
        op.create_index("ix_finding_triage_decisions_assigned_team_id", "finding_triage_decisions", ["assigned_team_id"], unique=False)
        op.create_index("ix_finding_triage_decisions_assigned_user_id", "finding_triage_decisions", ["assigned_user_id"], unique=False)
        op.create_index("ix_finding_triage_decisions_decided_by_id", "finding_triage_decisions", ["decided_by_id"], unique=False)

    if "first_discovery_snapshots" not in tables:
        op.create_table(
            "first_discovery_snapshots",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("company_id", sa.Integer(), nullable=False),
            sa.Column("label", sa.String(length=120), nullable=False, server_default="Onboarding baseline"),
            sa.Column("kind", sa.String(length=24), nullable=False, server_default="onboarding"),
            sa.Column("captured_at", sa.DateTime(), nullable=False, server_default=sa.text("TIMEZONE('utc', NOW())")),
            sa.Column("captured_by_id", sa.Integer(), nullable=True),
            sa.Column("captured_by_email", sa.String(length=254), nullable=False, server_default=""),
            sa.Column("metrics_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.CheckConstraint(SNAPSHOT_KIND_CHECK, name="ck_first_discovery_snapshots_kind"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["captured_by_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_first_discovery_snapshots_company_id", "first_discovery_snapshots", ["company_id"], unique=False)
        op.create_index("ix_first_discovery_snapshots_captured_by_id", "first_discovery_snapshots", ["captured_by_id"], unique=False)
        op.create_index(
            "ix_first_discovery_snapshots_company_captured",
            "first_discovery_snapshots",
            ["company_id", "captured_at"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "first_discovery_snapshots" in tables:
        existing_ix = {idx["name"] for idx in insp.get_indexes("first_discovery_snapshots")}
        for ix in (
            "ix_first_discovery_snapshots_company_captured",
            "ix_first_discovery_snapshots_captured_by_id",
            "ix_first_discovery_snapshots_company_id",
        ):
            if ix in existing_ix:
                op.drop_index(ix, table_name="first_discovery_snapshots")
        op.drop_table("first_discovery_snapshots")

    if "finding_triage_decisions" in tables:
        existing_ix = {idx["name"] for idx in insp.get_indexes("finding_triage_decisions")}
        for ix in (
            "ix_finding_triage_decisions_decided_by_id",
            "ix_finding_triage_decisions_assigned_user_id",
            "ix_finding_triage_decisions_assigned_team_id",
            "ix_finding_triage_decisions_company_rule",
            "ix_finding_triage_decisions_company_id",
        ):
            if ix in existing_ix:
                op.drop_index(ix, table_name="finding_triage_decisions")
        op.drop_table("finding_triage_decisions")

    if "setup_stage_states" in tables:
        existing_ix = {idx["name"] for idx in insp.get_indexes("setup_stage_states")}
        for ix in (
            "ix_setup_stage_states_updated_by_id",
            "ix_setup_stage_states_company_id",
        ):
            if ix in existing_ix:
                op.drop_index(ix, table_name="setup_stage_states")
        op.drop_table("setup_stage_states")
