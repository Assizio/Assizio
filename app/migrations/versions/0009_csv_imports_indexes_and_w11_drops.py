"""Functional asset match indexes, CSV import tables, reconciliation queue & Wave 11 drops (Wave 12, v4.12.0).

1. Adds partial functional B-tree indexes on ``assets`` for case-insensitive whitespace-trimmed
   asset tag, serial number, Entra device ID, and short hostname lookups (paired with existing
   ``ix_assets_mac_addresses_gin``).
2. Adds ``csv_import_mappings``, ``csv_import_jobs`` (storing compressed CSV payload in Postgres
   for multi-container worker safety), and ``reconciliation_queue_items``.
3. Drops Wave 11's retired schema objects: ``stock_levels``, ``label_preferences``,
   ``warranty_lookups``, and ``locations.is_stockroom`` (preserving read-only ``stock_takes``,
   ``stock_take_items``, and ``stock_take_results``).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-30
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Functional match indexes on assets.
    op.create_index(
        "ix_assets_lower_tag",
        "assets",
        ["company_id", sa.text("lower(btrim(asset_tag, ' \t\r\n'))")],
        unique=False,
        postgresql_where=sa.text("merged_into_asset_id IS NULL"),
    )
    op.create_index(
        "ix_assets_lower_serial",
        "assets",
        ["company_id", sa.text("lower(btrim(serial_number, ' \t\r\n'))")],
        unique=False,
        postgresql_where=sa.text("serial_number IS NOT NULL AND merged_into_asset_id IS NULL"),
    )
    op.create_index(
        "ix_assets_lower_entra",
        "assets",
        ["company_id", sa.text("lower(btrim(entra_device_id, ' \t\r\n'))")],
        unique=False,
        postgresql_where=sa.text("entra_device_id IS NOT NULL AND merged_into_asset_id IS NULL"),
    )
    op.create_index(
        "ix_assets_short_host",
        "assets",
        ["company_id", sa.text("lower(split_part(btrim(hostname, ' \t\r\n'), '.', 1))")],
        unique=False,
        postgresql_where=sa.text("hostname IS NOT NULL AND merged_into_asset_id IS NULL"),
    )

    # 2. CSV import mappings, Postgres-backed CSV import jobs, and reconciliation queue items.
    op.create_table(
        "csv_import_mappings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), server_default=sa.text("first_company_id()"), nullable=False),
        sa.Column("header_signature", sa.String(length=64), nullable=False),
        sa.Column("header_names", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("column_map", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("updated_by", sa.String(length=254), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_id", "header_signature", name="uq_csv_import_mappings_company_sig"),
    )
    op.create_index(op.f("ix_csv_import_mappings_company_id"), "csv_import_mappings", ["company_id"], unique=False)

    op.create_table(
        "csv_import_jobs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("token", sa.String(length=64), nullable=False),
        sa.Column("company_id", sa.Integer(), server_default=sa.text("first_company_id()"), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("actor_email", sa.String(length=254), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=24), server_default="preview", nullable=False),
        sa.Column("payload_gzip", sa.LargeBinary(), nullable=True),
        sa.Column("raw_headers", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("column_map", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("auto_create_lookups", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("total_rows", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("processed_rows", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("unchanged_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("ambiguous_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("summary_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "status IN ('mapping', 'preview', 'queued', 'running', 'completed', 'failed', 'expired')",
            name="ck_csv_import_jobs_status",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_csv_import_jobs_company_id"), "csv_import_jobs", ["company_id"], unique=False)
    op.create_index("ix_csv_import_jobs_company_created", "csv_import_jobs", ["company_id", "created_at"], unique=False)
    op.create_index(op.f("ix_csv_import_jobs_expires_at"), "csv_import_jobs", ["expires_at"], unique=False)
    op.create_index("ix_csv_import_jobs_status_expires", "csv_import_jobs", ["status", "expires_at"], unique=False)
    op.create_index(op.f("ix_csv_import_jobs_token"), "csv_import_jobs", ["token"], unique=True)
    op.create_index(op.f("ix_csv_import_jobs_user_id"), "csv_import_jobs", ["user_id"], unique=False)

    op.create_table(
        "reconciliation_queue_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), server_default=sa.text("first_company_id()"), nullable=False),
        sa.Column("source_kind", sa.String(length=30), nullable=False),
        sa.Column("import_job_id", sa.Integer(), nullable=True),
        sa.Column("integration_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="open", nullable=False),
        sa.Column("reason", sa.String(length=40), nullable=False),
        sa.Column("incoming_label", sa.String(length=300), nullable=False),
        sa.Column("incoming_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("candidate_asset_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("match_key", sa.String(length=60), nullable=False),
        sa.Column("match_value", sa.String(length=300), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.Column("resolved_by", sa.String(length=254), nullable=True),
        sa.CheckConstraint("status IN ('open', 'resolved', 'dismissed')", name="ck_reconciliation_queue_items_status"),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["import_job_id"], ["csv_import_jobs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["integration_id"], ["integrations.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_reconciliation_queue_items_company_id"), "reconciliation_queue_items", ["company_id"], unique=False)
    op.create_index(
        "ix_reconciliation_queue_company_status_created",
        "reconciliation_queue_items",
        ["company_id", "status", "created_at"],
        unique=False,
    )
    op.create_index(op.f("ix_reconciliation_queue_items_import_job_id"), "reconciliation_queue_items", ["import_job_id"], unique=False)
    op.create_index(op.f("ix_reconciliation_queue_items_integration_id"), "reconciliation_queue_items", ["integration_id"], unique=False)

    # 3. Drop Wave 11's retired tables & column (string literals for dev/check_migrations.py).
    op.execute("DROP TABLE IF EXISTS stock_levels")
    op.execute("DROP TABLE IF EXISTS label_preferences")
    op.execute("DROP TABLE IF EXISTS warranty_lookups")
    op.drop_column("locations", "is_stockroom")


def downgrade() -> None:
    # 1. Recreate Wave 11 retired schema objects (post-0004 JSONB types) so downgrade("base") succeeds cleanly.
    op.add_column("locations", sa.Column("is_stockroom", sa.Boolean(), server_default=sa.text("false"), nullable=False))
    op.create_table(
        "warranty_lookups",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        sa.Column("maker", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
        sa.Column("warranty_start", sa.Date(), nullable=True),
        sa.Column("warranty_end", sa.Date(), nullable=True),
        sa.Column("cover", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("applied", sa.Boolean(), nullable=False),
        sa.Column("note", sa.String(length=300), nullable=False),
        sa.CheckConstraint("status IN ('found', 'not_found', 'ambiguous', 'error')", name="ck_warranty_lookups_status"),
        sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("asset_id"),
    )
    op.create_table(
        "label_preferences",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("preset", sa.String(length=30), nullable=False),
        sa.Column("fields", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_table(
        "stock_levels",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("location_id", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(length=30), nullable=False),
        sa.Column("model", sa.String(length=200), server_default="", nullable=False),
        sa.Column("minimum", sa.Integer(), nullable=False),
        sa.CheckConstraint("minimum >= 0", name="ck_stock_levels_minimum"),
        sa.ForeignKeyConstraint(["location_id"], ["locations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("location_id", "category", "model", name="uq_stock_levels_location_item"),
    )
    op.create_index(op.f("ix_stock_levels_location_id"), "stock_levels", ["location_id"], unique=False)

    # 2. Drop new Wave 12 tables.
    op.drop_index(op.f("ix_reconciliation_queue_items_integration_id"), table_name="reconciliation_queue_items")
    op.drop_index(op.f("ix_reconciliation_queue_items_import_job_id"), table_name="reconciliation_queue_items")
    op.drop_index("ix_reconciliation_queue_company_status_created", table_name="reconciliation_queue_items")
    op.drop_index(op.f("ix_reconciliation_queue_items_company_id"), table_name="reconciliation_queue_items")
    op.drop_table("reconciliation_queue_items")

    op.drop_index(op.f("ix_csv_import_jobs_user_id"), table_name="csv_import_jobs")
    op.drop_index(op.f("ix_csv_import_jobs_token"), table_name="csv_import_jobs")
    op.drop_index("ix_csv_import_jobs_status_expires", table_name="csv_import_jobs")
    op.drop_index(op.f("ix_csv_import_jobs_expires_at"), table_name="csv_import_jobs")
    op.drop_index("ix_csv_import_jobs_company_created", table_name="csv_import_jobs")
    op.drop_index(op.f("ix_csv_import_jobs_company_id"), table_name="csv_import_jobs")
    op.drop_table("csv_import_jobs")

    op.drop_index(op.f("ix_csv_import_mappings_company_id"), table_name="csv_import_mappings")
    op.drop_table("csv_import_mappings")

    # 3. Drop functional match indexes.
    op.drop_index("ix_assets_short_host", table_name="assets")
    op.drop_index("ix_assets_lower_entra", table_name="assets")
    op.drop_index("ix_assets_lower_serial", table_name="assets")
    op.drop_index("ix_assets_lower_tag", table_name="assets")
