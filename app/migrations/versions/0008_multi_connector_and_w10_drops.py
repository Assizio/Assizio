"""Multi-connector coexistence on device security & software posture + Wave 10 table drops (v4.11.0).

1. Adds nullable ``integration_id`` (FK -> ``integrations.id``, ON DELETE CASCADE on current-state
   tables ``device_security`` and ``device_software_posture``, ON DELETE SET NULL on append-only
   history tables ``device_security_history`` and ``device_software_posture_history``) so multiple
   instances of the same connector kind coexist cleanly without overwriting, marking each other
   stale, or colliding when an integration is removed.
2. Replaces single-source unique constraints with two partial unique indexes per table
   (``WHERE integration_id IS NOT NULL`` and ``WHERE integration_id IS NULL``) and backfills
   unambiguous ``integration_id`` values from ``source_records`` (including history tables and
   company-scoped software posture rows).
3. Drops the 10 tables retired in Wave 10 (v4.10.0) in FK-safe order.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-30
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Add nullable integration_id + FK + index on all four multi-connector tables.
    for table, ondelete in (
        ("device_security", "CASCADE"),
        ("device_security_history", "SET NULL"),
        ("device_software_posture", "CASCADE"),
        ("device_software_posture_history", "SET NULL"),
    ):
        op.add_column(table, sa.Column("integration_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            f"fk_{table}_integration_id",
            table,
            "integrations",
            ["integration_id"],
            ["id"],
            ondelete=ondelete,
        )
        op.create_index(op.f(f"ix_{table}_integration_id"), table, ["integration_id"], unique=False)

    # 2. Backfill unambiguous integration_id values from source_records across current and history tables.
    op.execute(
        sa.text(
            """
            WITH single_src AS (
                SELECT asset_id, source, MIN(integration_id) AS integration_id
                FROM source_records
                WHERE asset_id IS NOT NULL AND integration_id IS NOT NULL
                GROUP BY asset_id, source
                HAVING COUNT(DISTINCT integration_id) = 1
            )
            UPDATE device_security ds
               SET integration_id = s.integration_id
              FROM single_src s
             WHERE ds.asset_id = s.asset_id
               AND ds.source = s.source
               AND ds.integration_id IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            WITH single_src AS (
                SELECT asset_id, source, MIN(integration_id) AS integration_id
                FROM source_records
                WHERE asset_id IS NOT NULL AND integration_id IS NOT NULL
                GROUP BY asset_id, source
                HAVING COUNT(DISTINCT integration_id) = 1
            )
            UPDATE device_security_history dsh
               SET integration_id = s.integration_id
              FROM single_src s
             WHERE dsh.asset_id = s.asset_id
               AND dsh.source = s.source
               AND dsh.integration_id IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            WITH single_src AS (
                SELECT sr.asset_id, sr.source, i.company_id, MIN(sr.integration_id) AS integration_id
                FROM source_records sr
                JOIN integrations i ON i.id = sr.integration_id
                WHERE sr.asset_id IS NOT NULL AND sr.integration_id IS NOT NULL
                GROUP BY sr.asset_id, sr.source, i.company_id
                HAVING COUNT(DISTINCT sr.integration_id) = 1
            )
            UPDATE device_software_posture dsp
               SET integration_id = s.integration_id
              FROM single_src s
             WHERE dsp.asset_id = s.asset_id
               AND dsp.source_system = s.source
               AND dsp.company_id = s.company_id
               AND dsp.integration_id IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            WITH single_src AS (
                SELECT sr.asset_id, sr.source, i.company_id, MIN(sr.integration_id) AS integration_id
                FROM source_records sr
                JOIN integrations i ON i.id = sr.integration_id
                WHERE sr.asset_id IS NOT NULL AND sr.integration_id IS NOT NULL
                GROUP BY sr.asset_id, sr.source, i.company_id
                HAVING COUNT(DISTINCT sr.integration_id) = 1
            )
            UPDATE device_software_posture_history dsph
               SET integration_id = s.integration_id
              FROM single_src s
             WHERE dsph.asset_id = s.asset_id
               AND dsph.source_system = s.source
               AND dsph.company_id = s.company_id
               AND dsph.integration_id IS NULL
            """
        )
    )

    # 3. Replace single-source unique constraints with partial unique indexes.
    op.drop_constraint("uq_device_security_asset_source", "device_security", type_="unique")
    op.create_index(
        "uq_device_security_asset_integration",
        "device_security",
        ["asset_id", "integration_id"],
        unique=True,
        postgresql_where=sa.text("integration_id IS NOT NULL"),
    )
    op.create_index(
        "uq_device_security_asset_source_legacy",
        "device_security",
        ["asset_id", "source"],
        unique=True,
        postgresql_where=sa.text("integration_id IS NULL"),
    )

    op.drop_constraint("uq_device_software_posture_asset_source", "device_software_posture", type_="unique")
    op.create_index(
        "uq_device_software_posture_asset_integration",
        "device_software_posture",
        ["asset_id", "integration_id"],
        unique=True,
        postgresql_where=sa.text("integration_id IS NOT NULL"),
    )
    op.create_index(
        "uq_device_software_posture_company_asset_source_legacy",
        "device_software_posture",
        ["company_id", "asset_id", "source_system"],
        unique=True,
        postgresql_where=sa.text("integration_id IS NULL"),
    )

    # 4. Drop all 10 tables retired in Wave 10 (v4.10.0) in FK-safe order (string literals for check_migrations.py).
    op.execute("DROP TABLE IF EXISTS quick_answer_lookups")
    op.execute("DROP TABLE IF EXISTS quick_answer_drafts")
    op.execute("DROP TABLE IF EXISTS problem_report_replies")
    op.execute("DROP TABLE IF EXISTS feature_request_supporters")
    op.execute("DROP TABLE IF EXISTS problem_reports")
    op.execute("DROP TABLE IF EXISTS support_operators")
    op.execute("DROP TABLE IF EXISTS telemetry_warnings")
    op.execute("DROP TABLE IF EXISTS telemetry_daily")
    op.execute("DROP TABLE IF EXISTS telemetry_errors")
    op.execute("DROP TABLE IF EXISTS telemetry_events")


def downgrade() -> None:
    # 1. Recreate the 8 Core Wave 10 tables (post-0004 JSONB types) so downgrade("base") succeeds cleanly.
    op.create_table(
        "support_operators",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("display_name", sa.String(length=200), nullable=False),
        sa.Column("password_hash", sa.String(length=300), nullable=False),
        sa.Column("mfa_secret", sa.Text(), nullable=False),
        sa.Column("mfa_last_step", sa.BigInteger(), nullable=True),
        sa.Column("mfa_counter", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("failed_logins", sa.Integer(), nullable=False),
        sa.Column("locked_until", sa.DateTime(), nullable=True),
        sa.Column("last_sign_in_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    op.create_table(
        "telemetry_daily",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("feature", sa.String(length=60), nullable=False),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("outcome", sa.String(length=10), nullable=False),
        sa.Column("version", sa.String(length=20), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("total_ms", sa.BigInteger(), nullable=False),
        sa.Column("max_ms", sa.Integer(), nullable=False),
        sa.Column("people", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("day", "feature", "action", "role", "outcome", "version", name="uq_telemetry_daily_key"),
    )
    op.create_index(op.f("ix_telemetry_daily_day"), "telemetry_daily", ["day"], unique=False)
    op.create_table(
        "telemetry_errors",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("feature", sa.String(length=60), nullable=False),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("version", sa.String(length=20), nullable=False),
        sa.Column("error_type", sa.String(length=100), nullable=False),
        sa.Column("stack", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_telemetry_errors_at"), "telemetry_errors", ["at"], unique=False)
    op.create_table(
        "telemetry_events",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("feature", sa.String(length=60), nullable=False),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("outcome", sa.String(length=10), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(length=20), nullable=False),
        sa.Column("person", sa.String(length=32), nullable=True),
        sa.CheckConstraint("outcome IN ('ok', 'denied', 'error')", name="ck_telemetry_events_outcome"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_telemetry_events_at"), "telemetry_events", ["at"], unique=False)
    op.create_table(
        "telemetry_warnings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("rule", sa.String(length=80), nullable=False),
        sa.Column("week", sa.String(length=10), nullable=False),
        sa.Column("raised_at", sa.DateTime(), nullable=False),
        sa.Column("numbers", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("rule", "week", name="uq_telemetry_warnings_once_a_week"),
    )
    op.create_table(
        "problem_reports",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("uid", sa.String(length=32), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("page_path", sa.String(length=200), nullable=False),
        sa.Column("app_version", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("created_by_id", sa.Integer(), nullable=True),
        sa.Column("reporter_email", sa.String(length=254), nullable=False),
        sa.Column("reporter_name", sa.String(length=200), nullable=False),
        sa.Column("delivery_state", sa.String(length=12), nullable=False),
        sa.Column("delivery_attempts", sa.Integer(), nullable=False),
        sa.Column("delivery_next_at", sa.DateTime(), nullable=True),
        sa.Column("delivery_last_code", sa.Integer(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("delivery_state IN ('pending', 'sent', 'not_set')", name="ck_problem_reports_delivery_state"),
        sa.CheckConstraint("kind IN ('problem', 'feature')", name="ck_problem_reports_kind"),
        sa.CheckConstraint("status IN ('open', 'answered', 'closed')", name="ck_problem_reports_status"),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("uid"),
    )
    op.create_index("ix_problem_reports_delivery", "problem_reports", ["delivery_state", "delivery_next_at"], unique=False)
    op.create_index("ix_problem_reports_kind_created", "problem_reports", ["kind", "created_at"], unique=False)
    op.create_index("ix_problem_reports_reporter_kind_created", "problem_reports", ["created_by_id", "kind", "created_at"], unique=False)
    op.create_table(
        "feature_request_supporters",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("report_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("added_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["report_id"], ["problem_reports.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("report_id", "user_id", name="uq_feature_request_supporters_report_user"),
    )
    op.create_index(op.f("ix_feature_request_supporters_report_id"), "feature_request_supporters", ["report_id"], unique=False)
    op.create_index(op.f("ix_feature_request_supporters_user_id"), "feature_request_supporters", ["user_id"], unique=False)
    op.create_table(
        "problem_report_replies",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("report_id", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("operator_id", sa.Integer(), nullable=True),
        sa.Column("author_label", sa.String(length=200), nullable=False),
        sa.ForeignKeyConstraint(["operator_id"], ["support_operators.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["report_id"], ["problem_reports.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_problem_report_replies_report_id"), "problem_report_replies", ["report_id"], unique=False)

    # 2. Restore single-source unique constraints and drop integration_id columns.
    op.drop_index("uq_device_software_posture_company_asset_source_legacy", table_name="device_software_posture")
    op.drop_index("uq_device_software_posture_asset_integration", table_name="device_software_posture")
    op.execute(
        sa.text(
            """
            DELETE FROM device_software_posture a
             USING device_software_posture b
             WHERE a.company_id = b.company_id
               AND a.asset_id = b.asset_id
               AND a.source_system = b.source_system
               AND (a.last_synced_at < b.last_synced_at
                    OR (a.last_synced_at = b.last_synced_at AND a.id < b.id))
            """
        )
    )
    op.create_unique_constraint(
        "uq_device_software_posture_asset_source",
        "device_software_posture",
        ["company_id", "asset_id", "source_system"],
    )

    op.drop_index("uq_device_security_asset_source_legacy", table_name="device_security")
    op.drop_index("uq_device_security_asset_integration", table_name="device_security")
    op.execute(
        sa.text(
            """
            DELETE FROM device_security a
             USING device_security b
             WHERE a.asset_id = b.asset_id
               AND a.source = b.source
               AND (a.synced_at < b.synced_at
                    OR (a.synced_at = b.synced_at AND a.id < b.id))
            """
        )
    )
    op.create_unique_constraint("uq_device_security_asset_source", "device_security", ["asset_id", "source"])

    for table in (
        "device_software_posture_history",
        "device_software_posture",
        "device_security_history",
        "device_security",
    ):
        op.drop_index(op.f(f"ix_{table}_integration_id"), table_name=table)
        op.drop_constraint(f"fk_{table}_integration_id", table, type_="foreignkey")
        op.drop_column(table, "integration_id")
