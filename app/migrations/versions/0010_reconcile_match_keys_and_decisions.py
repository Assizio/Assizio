"""Reconciliation match keys on source_records, asset_do_not_merge, and immutable reconciliation_decisions (Wave 13, Item 18).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-30
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Expanded hardware / cloud / EDR match keys on source_records with partial functional B-tree indexes.
    op.add_column("source_records", sa.Column("bios_uuid", sa.String(length=100), nullable=True))
    op.add_column("source_records", sa.Column("cloud_instance_id", sa.String(length=200), nullable=True))
    op.add_column("source_records", sa.Column("edr_agent_id", sa.String(length=200), nullable=True))
    op.create_index(
        "ix_source_records_bios_uuid",
        "source_records",
        [sa.text("lower(btrim(bios_uuid, ' \t\r\n'))")],
        unique=False,
        postgresql_where=sa.text("bios_uuid IS NOT NULL"),
    )
    op.create_index(
        "ix_source_records_cloud_instance_id",
        "source_records",
        [sa.text("lower(btrim(cloud_instance_id, ' \t\r\n'))")],
        unique=False,
        postgresql_where=sa.text("cloud_instance_id IS NOT NULL"),
    )
    op.create_index(
        "ix_source_records_edr_agent_id",
        "source_records",
        [sa.text("lower(btrim(edr_agent_id, ' \t\r\n'))")],
        unique=False,
        postgresql_where=sa.text("edr_agent_id IS NOT NULL"),
    )

    # 2. Permanent Do-Not-Merge rules between two distinct assets in the same company.
    op.create_table(
        "asset_do_not_merge",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("asset_low_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("asset_high_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_by_email", sa.String(length=254), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("asset_low_id < asset_high_id", name="ck_asset_do_not_merge_order"),
        sa.UniqueConstraint("company_id", "asset_low_id", "asset_high_id", name="uq_asset_do_not_merge_pair"),
    )
    op.create_index("ix_asset_do_not_merge_company_id", "asset_do_not_merge", ["company_id"])
    op.create_index("ix_asset_do_not_merge_asset_low_id", "asset_do_not_merge", ["asset_low_id"])
    op.create_index("ix_asset_do_not_merge_asset_high_id", "asset_do_not_merge", ["asset_high_id"])

    # 3. Immutable structured reconciliation decision history.
    op.create_table(
        "reconciliation_decisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("queue_item_id", sa.Integer(), sa.ForeignKey("reconciliation_queue_items.id", ondelete="SET NULL"), nullable=True),
        sa.Column("decision", sa.String(length=32), nullable=False),
        sa.Column("candidate_asset_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("surviving_asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("merged_asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("matching_keys", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("conflicting_keys", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("rule_outcome", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("reason", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("reviewer_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reviewer_email", sa.String(length=254), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "decision IN ('merged', 'kept_separate', 'deferred', 'relationship_corrected')",
            name="ck_reconciliation_decisions_decision",
        ),
    )
    op.create_index("ix_reconciliation_decisions_company_id", "reconciliation_decisions", ["company_id"])
    op.create_index("ix_reconciliation_decisions_queue_item_id", "reconciliation_decisions", ["queue_item_id"])
    op.create_index("ix_reconciliation_decisions_surviving_asset_id", "reconciliation_decisions", ["surviving_asset_id"])
    op.create_index("ix_reconciliation_decisions_merged_asset_id", "reconciliation_decisions", ["merged_asset_id"])
    op.create_index("ix_reconciliation_decisions_created_at", "reconciliation_decisions", ["created_at"])


def downgrade() -> None:
    op.drop_table("reconciliation_decisions")
    op.drop_table("asset_do_not_merge")
    op.drop_index("ix_source_records_edr_agent_id", table_name="source_records")
    op.drop_index("ix_source_records_cloud_instance_id", table_name="source_records")
    op.drop_index("ix_source_records_bios_uuid", table_name="source_records")
    op.drop_column("source_records", "edr_agent_id")
    op.drop_column("source_records", "cloud_instance_id")
    op.drop_column("source_records", "bios_uuid")
