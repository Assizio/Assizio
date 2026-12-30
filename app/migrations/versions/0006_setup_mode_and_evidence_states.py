"""Add Setup / Implementation mode, connector first-sync anchor, and three-valued evidence states (#697, #115).

- ``companies``: ``implementation_mode_enabled``, ``implementation_started_at``,
  ``implementation_exited_at``, ``implementation_baselined_at`` for per-company
  admin-controlled onboarding mode (#697).
- ``integrations``: ``first_synced_at`` anchored on the connector's first completed
  (``ok`` or ``partial``) sync, backfilled from ``integration_runs``, for first-sync
  coverage gating and paired connector grace clocks (#697).
- ``device_security`` and ``device_security_history``: ``evidence_state`` and
  ``last_measured_at`` for three-valued vulnerability/security evidence (#115).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

EVIDENCE_STATE_CHECK = (
    "evidence_state IN ('measured', 'measured_zero', 'missing_row', 'incomplete_import', 'stale_observation')"
)


def upgrade() -> None:
    # 1. Per-company Setup / Implementation Mode (#697)
    op.add_column(
        "companies",
        sa.Column("implementation_mode_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("companies", sa.Column("implementation_started_at", sa.DateTime(), nullable=True))
    op.add_column("companies", sa.Column("implementation_exited_at", sa.DateTime(), nullable=True))
    op.add_column("companies", sa.Column("implementation_baselined_at", sa.DateTime(), nullable=True))

    # 2. First completed sync anchor on integrations (#697)
    op.add_column("integrations", sa.Column("first_synced_at", sa.DateTime(), nullable=True))
    op.execute(
        sa.text(
            "UPDATE integrations AS i SET first_synced_at = sub.first_at "
            "FROM ("
            "  SELECT integration_id, MIN(COALESCE(finished_at, started_at)) AS first_at "
            "  FROM integration_runs "
            "  WHERE status IN ('ok', 'partial') "
            "  GROUP BY integration_id"
            ") AS sub "
            "WHERE i.id = sub.integration_id AND i.first_synced_at IS NULL"
        )
    )

    # 3. Three-Valued Evidence states on device_security & device_security_history (#115)
    op.add_column(
        "device_security",
        sa.Column("evidence_state", sa.String(length=24), nullable=False, server_default="measured"),
    )
    op.add_column("device_security", sa.Column("last_measured_at", sa.DateTime(), nullable=True))
    op.create_check_constraint("ck_device_security_evidence_state", "device_security", EVIDENCE_STATE_CHECK)
    op.execute(
        sa.text(
            "UPDATE device_security "
            "SET last_measured_at = synced_at, "
            "    evidence_state = CASE "
            "        WHEN (critical IS NOT NULL OR high IS NOT NULL OR medium IS NOT NULL OR low IS NOT NULL "
            "              OR eos IS NOT NULL OR eos_upcoming IS NOT NULL OR weaknesses IS NOT NULL) "
            "             AND COALESCE(critical, 0) = 0 AND COALESCE(high, 0) = 0 "
            "             AND COALESCE(medium, 0) = 0 AND COALESCE(low, 0) = 0 "
            "             AND COALESCE(eos, 0) = 0 AND COALESCE(eos_upcoming, 0) = 0 "
            "             AND COALESCE(weaknesses, 0) = 0 "
            "        THEN 'measured_zero' "
            "        ELSE 'measured' "
            "    END"
        )
    )

    op.add_column(
        "device_security_history",
        sa.Column("evidence_state", sa.String(length=24), nullable=False, server_default="measured"),
    )
    op.add_column("device_security_history", sa.Column("last_measured_at", sa.DateTime(), nullable=True))
    op.create_check_constraint(
        "ck_device_security_history_evidence_state", "device_security_history", EVIDENCE_STATE_CHECK
    )
    op.execute(
        sa.text(
            "UPDATE device_security_history "
            "SET last_measured_at = synced_at, "
            "    evidence_state = CASE "
            "        WHEN (critical IS NOT NULL OR high IS NOT NULL OR medium IS NOT NULL OR low IS NOT NULL "
            "              OR eos IS NOT NULL OR eos_upcoming IS NOT NULL OR weaknesses IS NOT NULL) "
            "             AND COALESCE(critical, 0) = 0 AND COALESCE(high, 0) = 0 "
            "             AND COALESCE(medium, 0) = 0 AND COALESCE(low, 0) = 0 "
            "             AND COALESCE(eos, 0) = 0 AND COALESCE(eos_upcoming, 0) = 0 "
            "             AND COALESCE(weaknesses, 0) = 0 "
            "        THEN 'measured_zero' "
            "        ELSE 'measured' "
            "    END"
        )
    )


def downgrade() -> None:
    op.drop_constraint("ck_device_security_history_evidence_state", "device_security_history", type_="check")
    op.drop_column("device_security_history", "last_measured_at")
    op.drop_column("device_security_history", "evidence_state")

    op.drop_constraint("ck_device_security_evidence_state", "device_security", type_="check")
    op.drop_column("device_security", "last_measured_at")
    op.drop_column("device_security", "evidence_state")

    op.drop_column("integrations", "first_synced_at")

    op.drop_column("companies", "implementation_baselined_at")
    op.drop_column("companies", "implementation_exited_at")
    op.drop_column("companies", "implementation_started_at")
    op.drop_column("companies", "implementation_mode_enabled")
