"""Add custom-field JSONB query index, list_views timestamps, and drop retired suggestion_dismissals (Wave 18, Item 13).

1. Adds ``created_at`` and ``updated_at`` timestamps to ``list_views`` for personal view management.
2. Adds partial GIN index ``ix_assets_custom_attrs_gin`` on ``(attributes -> 'custom')`` for
   unified SQL custom-field queries across all 9 custom field types.
3. Drops Wave 17's retired ``suggestion_dismissals`` table cleanly after one-release retention.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-31
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    # 1. Timestamps on list_views (personal & shared views).
    lv_cols = {c["name"] for c in insp.get_columns("list_views")}
    if "created_at" not in lv_cols:
        op.add_column(
            "list_views",
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("TIMEZONE('utc', NOW())")),
        )
        op.alter_column("list_views", "created_at", server_default=None)
    if "updated_at" not in lv_cols:
        op.add_column(
            "list_views",
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("TIMEZONE('utc', NOW())")),
        )
        op.alter_column("list_views", "updated_at", server_default=None)

    # 2. Partial GIN index on assets.attributes -> 'custom' for custom-field queries.
    asset_indexes = {idx["name"] for idx in insp.get_indexes("assets")}
    if "ix_assets_custom_attrs_gin" not in asset_indexes:
        op.create_index(
            "ix_assets_custom_attrs_gin",
            "assets",
            [sa.text("(attributes -> 'custom')")],
            unique=False,
            postgresql_using="gin",
            postgresql_where=sa.text("attributes ? 'custom'"),
        )

    # 3. Drop Wave 17's retired suggestion_dismissals table.
    tables = set(insp.get_table_names())
    if "suggestion_dismissals" in tables:
        existing_idx = {idx["name"] for idx in insp.get_indexes("suggestion_dismissals")}
        for idx_name in (
            "ix_suggestion_dismissals_subject_key",
            "ix_suggestion_dismissals_licence_product_id",
            "ix_suggestion_dismissals_asset_id",
        ):
            if idx_name in existing_idx:
                op.drop_index(idx_name, table_name="suggestion_dismissals")
        op.drop_table("suggestion_dismissals")


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "suggestion_dismissals" not in tables:
        op.create_table(
            "suggestion_dismissals",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("check_key", sa.String(length=30), nullable=False),
            sa.Column("asset_id", sa.Integer(), nullable=True),
            sa.Column("licence_product_id", sa.Integer(), nullable=True),
            sa.Column("subject_key", sa.String(length=120), nullable=True),
            sa.Column("fingerprint", sa.String(length=200), nullable=False),
            sa.Column("until", sa.Date(), nullable=True),
            sa.Column("reason", sa.String(length=300), nullable=False),
            sa.Column("dismissed_by", sa.String(length=254), nullable=False),
            sa.Column("dismissed_at", sa.DateTime(), nullable=False),
            sa.CheckConstraint(
                "(asset_id IS NOT NULL)::int + (licence_product_id IS NOT NULL)::int "
                "+ (subject_key IS NOT NULL)::int = 1",
                name="ck_suggestion_dismissals_one_record",
            ),
            sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["licence_product_id"], ["licence_products.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_suggestion_dismissals_asset_id"), "suggestion_dismissals", ["asset_id"], unique=False)
        op.create_index(
            op.f("ix_suggestion_dismissals_licence_product_id"),
            "suggestion_dismissals",
            ["licence_product_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_suggestion_dismissals_subject_key"), "suggestion_dismissals", ["subject_key"], unique=False
        )

    asset_indexes = {idx["name"] for idx in insp.get_indexes("assets")}
    if "ix_assets_custom_attrs_gin" in asset_indexes:
        op.drop_index("ix_assets_custom_attrs_gin", table_name="assets")

    lv_cols = {c["name"] for c in insp.get_columns("list_views")}
    if "updated_at" in lv_cols:
        op.drop_column("list_views", "updated_at")
    if "created_at" in lv_cols:
        op.drop_column("list_views", "created_at")
