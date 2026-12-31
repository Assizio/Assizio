"""Drop Wave 15 retired software_requests and software_reviews tables (Wave 16, Item 1 cleanup).

All live Software Request records and reviews were migrated into ``software_decisions`` and
``software_decision_history`` in Core migration ``0011`` (v4.15.0), and ORM declarations were
removed in v4.15.0 so running instances on v4.15.0 no longer touch these tables.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-31
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    present = set(sa.inspect(bind).get_table_names())

    if "software_reviews" in present:
        op.drop_table("software_reviews")

    if "software_requests" in present:
        op.drop_table("software_requests")


def downgrade() -> None:
    bind = op.get_bind()
    present = set(sa.inspect(bind).get_table_names())

    if "software_requests" not in present:
        op.create_table(
            "software_requests",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("fs_ticket", sa.String(length=40), nullable=True),
            sa.Column("fs_url", sa.String(length=500), nullable=True),
            sa.Column("application_name", sa.String(length=300), nullable=False),
            sa.Column("application_type", sa.String(length=30), nullable=True),
            sa.Column("version_required", sa.String(length=100), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("purpose", sa.Text(), nullable=True),
            sa.Column("requester_email", sa.String(length=254), nullable=True),
            sa.Column("application_owner", sa.String(length=200), nullable=True),
            sa.Column("owner_id", sa.Integer(), nullable=True),
            sa.Column("deployment", sa.Text(), nullable=True),
            sa.Column("cost", sa.Numeric(precision=14, scale=2), nullable=True),
            sa.Column("currency", sa.String(length=3), nullable=False),
            sa.Column("needed_by", sa.Date(), nullable=True),
            sa.Column("contract_term", sa.String(length=100), nullable=True),
            sa.Column("supplier_id", sa.Integer(), nullable=True),
            sa.Column("company_is_supplier", sa.String(length=10), nullable=True),
            sa.Column("data_types_processed", sa.String(length=300), nullable=True),
            sa.Column("data_types_collected", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("contains_personal_data", sa.String(length=10), nullable=True),
            sa.Column("data_storage", sa.String(length=200), nullable=True),
            sa.Column("data_location", sa.String(length=200), nullable=True),
            sa.Column("retained_for_contract", sa.String(length=10), nullable=True),
            sa.Column("data_retention", sa.String(length=300), nullable=True),
            sa.Column("ai_used", sa.String(length=10), nullable=True),
            sa.Column("dpia_required", sa.String(length=10), nullable=True),
            sa.Column("grc_reference", sa.String(length=120), nullable=True),
            sa.Column("decision", sa.String(length=30), nullable=False),
            sa.Column("decision_date", sa.Date(), nullable=True),
            sa.Column("decided_by", sa.String(length=200), nullable=True),
            sa.Column("conditions", sa.Text(), nullable=True),
            sa.Column("asset_id", sa.Integer(), nullable=True),
            sa.Column("created_by", sa.String(length=254), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["supplier_id"], ["suppliers.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("fs_ticket"),
        )
        op.create_index("ix_software_requests_application_name", "software_requests", ["application_name"])
        op.create_index("ix_software_requests_asset_id", "software_requests", ["asset_id"])
        op.create_index("ix_software_requests_decision", "software_requests", ["decision"])
        op.create_index("ix_software_requests_owner_id", "software_requests", ["owner_id"])
        op.create_index("ix_software_requests_supplier_id", "software_requests", ["supplier_id"])

    if "software_reviews" not in present:
        op.create_table(
            "software_reviews",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("request_id", sa.Integer(), nullable=False),
            sa.Column("stage", sa.String(length=30), nullable=False),
            sa.Column("outcome", sa.String(length=30), nullable=False),
            sa.Column("reviewer", sa.String(length=200), nullable=True),
            sa.Column("review_date", sa.Date(), nullable=True),
            sa.Column("reference", sa.String(length=200), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.ForeignKeyConstraint(["request_id"], ["software_requests.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("request_id", "stage"),
        )
        op.create_index("ix_software_reviews_request_id", "software_reviews", ["request_id"])
