"""Unify Governance Inbox onto stored Suggestion rows and drop Wave 16 coverage-alert tables (Wave 17, Item 15).

1. Adds recheck provenance, auto-close policy, and three-valued evidence completeness columns
   to ``suggestions`` with strict CHECK constraints.
2. Migrates historical/active rows from ``suggestion_dismissals`` idempotently into
   ``suggestions`` (preserving company scoping, snooze dates, reasons, actors, and fingerprints).
   ``suggestion_dismissals`` itself stays in PostgreSQL for one release (registered in
   ``app/migrate.py:RETIRED_TABLES_PENDING_DROP``) and is dropped in Wave 18 Core ``0014``
   per ``dev/check_migrations.py``.
3. Backfills ``evidence_completeness`` for existing open rows with ``evidence_json->>'auto_close_blocked'``.
4. Drops Wave 16's 5 retired Core coverage-alert tables in FK-safe order:
   ``coverage_gaps``, ``coverage_alert_exclusions``, ``coverage_alert_people``,
   ``coverage_alert_teams``, ``coverage_alerts``.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-31
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

_RECHECK_OUTCOMES = ("still_open", "cleared", "kept_open_incomplete", "kept_open_stale", "not_supported")
_AUTO_CLOSE_POLICIES = ("safe_when_complete", "manual_confirm_only")
_EVIDENCE_COMPLETENESS = ("complete", "incomplete_feed", "stale_feed")

_LEGACY_LABELS = {
    "leaver": "Held by a leaver",
    "warranty": "Warranty ending",
    "unseen": "Not seen by any tool",
    "end_of_support": "End of support",
    "dormant_admin": "Admin account not used",
    "leaver_access": "Leaver still has access",
    "risky_app": "App with high-risk permissions",
    "guest_privilege": "Guest with privileged access",
}
_LEGACY_SEVERITY = {
    "leaver": "high",
    "warranty": "low",
    "unseen": "medium",
    "end_of_support": "medium",
    "dormant_admin": "high",
    "leaver_access": "high",
    "risky_app": "high",
    "guest_privilege": "medium",
}


def _in_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _migrate_suggestion_dismissals(bind) -> None:
    """Copy the newest dismissal/snooze per target from suggestion_dismissals into suggestions."""
    insp = sa.inspect(bind)
    if "suggestion_dismissals" not in set(insp.get_table_names()):
        return

    default_company = bind.execute(sa.text("SELECT first_company_id()")).scalar()
    if default_company is None:
        return

    rows = bind.execute(
        sa.text(
            "SELECT d.id, d.check_key, d.asset_id, d.licence_product_id, d.subject_key, "
            "       d.fingerprint, d.until, d.reason, d.dismissed_by, d.dismissed_at, "
            "       a.company_id AS asset_company_id, a.category AS asset_category "
            "FROM suggestion_dismissals d "
            "LEFT JOIN assets a ON a.id = d.asset_id "
            "ORDER BY d.dismissed_at DESC, d.id DESC"
        )
    ).mappings().all()

    if not rows:
        return

    today = datetime.now(timezone.utc).date()
    seen_targets: set[tuple[int, str]] = set()

    for row in rows:
        check_key = str(row["check_key"] or "")
        if check_key not in _LEGACY_LABELS:
            continue

        entity_type: str | None = None
        entity_id: int | None = None
        subject_key: str | None = None
        company_id: int = int(default_company)

        if row["asset_id"] is not None:
            if row["asset_company_id"] is None:
                continue  # orphaned asset row
            company_id = int(row["asset_company_id"])
            entity_type = "certificate" if row["asset_category"] == "certificate" else "asset"
            entity_id = int(row["asset_id"])
            fp = f"{check_key}:{entity_type}:{entity_id}"[:200]
        elif row["subject_key"]:
            subject_key = str(row["subject_key"])[:120]
            kind, _, rest = subject_key.partition(":")
            if kind == "person" and rest.isdigit():
                person_company = bind.execute(
                    sa.text("SELECT company_id FROM users WHERE id = :uid"),
                    {"uid": int(rest)},
                ).scalar()
                if person_company is not None:
                    company_id = int(person_company)
                    entity_type = "person"
                    entity_id = int(rest)
                    fp = f"{check_key}:person:{entity_id}"[:200]
                else:
                    fp = f"{check_key}:subject:{subject_key}"[:200]
            else:
                fp = f"{check_key}:subject:{subject_key}"[:200]
        else:
            # Retired licence_product check (#418) — skip cleanly.
            continue

        target_key = (company_id, fp)
        if target_key in seen_targets:
            continue
        seen_targets.add(target_key)

        until_val = row["until"]
        # Expired snoozes must NOT be converted into permanent dismissals (skip cleanly).
        if until_val is not None and until_val <= today:
            continue
        is_snooze = until_val is not None and until_val > today
        status = "snoozed" if is_snooze else "dismissed"
        snoozed_until = until_val if is_snooze else None
        dismiss_reason = str(row["reason"] or "").strip()[:300] or None
        resolved_by = str(row["dismissed_by"] or "").strip()[:254] or None
        resolved_at = row["dismissed_at"] or datetime.now(timezone.utc).replace(tzinfo=None)
        facts_fp = str(row["fingerprint"] or "")

        # Idempotency: if a migrated row for this dismissal already exists, skip.
        already = bind.execute(
            sa.text(
                "SELECT id FROM suggestions "
                "WHERE company_id = :cid AND fingerprint = :fp "
                "  AND (evidence_json->>'migrated_from_dismissal_id' = :did "
                "       OR evidence_json->>'legacy_dismissal_id' = :did) "
                "LIMIT 1"
            ),
            {"cid": company_id, "fp": fp, "did": str(row["id"])},
        ).scalar()
        if already is not None:
            continue

        # If an open (pending/snoozed) suggestion already exists for (company_id, fp),
        # only apply the dismissal when the open finding's facts still match and it is not newer.
        open_row = bind.execute(
            sa.text(
                "SELECT id, evidence_json, updated_at FROM suggestions "
                "WHERE company_id = :cid AND fingerprint = :fp "
                "  AND status IN ('pending', 'snoozed') "
                "ORDER BY id DESC LIMIT 1"
            ),
            {"cid": company_id, "fp": fp},
        ).mappings().first()

        if open_row is not None:
            existing_ev = dict(open_row["evidence_json"] or {}) if isinstance(open_row["evidence_json"], dict) else {}
            existing_facts = existing_ev.get("facts")
            if existing_facts and facts_fp and existing_facts != facts_fp:
                continue  # facts already changed since the legacy dismissal: keep active finding open
            if open_row["updated_at"] is not None and resolved_at is not None and open_row["updated_at"] > resolved_at and not existing_ev.get("legacy_dismissal_id"):
                continue  # newer active finding resurfaced after dismissal: do not silently dismiss it
            existing_ev["migrated_from_dismissal_id"] = int(row["id"])
            if facts_fp and not existing_ev.get("facts"):
                existing_ev["facts"] = facts_fp
            existing_ev.pop("legacy_dismissal_id", None)
            bind.execute(
                sa.text(
                    "UPDATE suggestions "
                    "SET status = :status, snoozed_until = :until, dismiss_reason = :reason, "
                    "    resolved_by = :by, resolved_at = :at, evidence_json = CAST(:ev AS jsonb), "
                    "    updated_at = :at "
                    "WHERE id = :sid"
                ),
                {
                    "status": status,
                    "until": snoozed_until,
                    "reason": dismiss_reason,
                    "by": resolved_by,
                    "at": resolved_at,
                    "ev": json.dumps(existing_ev),
                    "sid": int(open_row["id"]),
                },
            )
            continue

        ev_payload = {
            "facts": facts_fp,
            "migrated_from_dismissal_id": int(row["id"]),
            "signal_keys": [],
        }
        bind.execute(
            sa.text(
                "INSERT INTO suggestions ("
                "  company_id, tier, rule_key, fingerprint, case_revision, investigating, severity, "
                "  entity_type, entity_id, subject_key, title, rationale, evidence_json, "
                "  confidence, status, snoozed_until, resolved_by, resolved_at, dismiss_reason, "
                "  auto_close_policy, evidence_completeness, created_at, updated_at"
                ") VALUES ("
                "  :cid, 'deterministic', :rule_key, :fp, 0, false, :severity, "
                "  :entity_type, :entity_id, :subject_key, :title, '', CAST(:ev AS jsonb), "
                "  1.0, :status, :until, :by, :at, :reason, "
                "  'safe_when_complete', 'complete', :at, :at"
                ")"
            ),
            {
                "cid": company_id,
                "rule_key": check_key,
                "fp": fp,
                "severity": _LEGACY_SEVERITY.get(check_key, "medium"),
                "entity_type": entity_type,
                "entity_id": entity_id,
                "subject_key": subject_key,
                "title": _LEGACY_LABELS[check_key],
                "ev": json.dumps(ev_payload),
                "status": status,
                "until": snoozed_until,
                "by": resolved_by,
                "at": resolved_at,
                "reason": dismiss_reason,
            },
        )


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    present = set(insp.get_table_names())

    # 1. Extend suggestions with recheck provenance, auto-close policy & evidence completeness.
    cols = {c["name"] for c in insp.get_columns("suggestions")}
    if "last_rechecked_at" not in cols:
        op.add_column("suggestions", sa.Column("last_rechecked_at", sa.DateTime(), nullable=True))
    if "recheck_outcome" not in cols:
        op.add_column("suggestions", sa.Column("recheck_outcome", sa.String(length=30), nullable=True))
    if "auto_close_policy" not in cols:
        op.add_column(
            "suggestions",
            sa.Column(
                "auto_close_policy",
                sa.String(length=30),
                nullable=False,
                server_default="safe_when_complete",
            ),
        )
    if "evidence_completeness" not in cols:
        op.add_column(
            "suggestions",
            sa.Column(
                "evidence_completeness",
                sa.String(length=20),
                nullable=False,
                server_default="complete",
            ),
        )

    existing_cks = {c["name"] for c in insp.get_check_constraints("suggestions")}
    if "ck_suggestions_recheck_outcome" not in existing_cks:
        op.create_check_constraint(
            "ck_suggestions_recheck_outcome",
            "suggestions",
            f"recheck_outcome IS NULL OR recheck_outcome IN ({_in_list(_RECHECK_OUTCOMES)})",
        )
    if "ck_suggestions_auto_close_policy" not in existing_cks:
        op.create_check_constraint(
            "ck_suggestions_auto_close_policy",
            "suggestions",
            f"auto_close_policy IN ({_in_list(_AUTO_CLOSE_POLICIES)})",
        )
    if "ck_suggestions_evidence_completeness" not in existing_cks:
        op.create_check_constraint(
            "ck_suggestions_evidence_completeness",
            "suggestions",
            f"evidence_completeness IN ({_in_list(_EVIDENCE_COMPLETENESS)})",
        )

    # Set manual_confirm_only for existing AI proposals (observed_connection follows safe_when_complete).
    bind.execute(
        sa.text(
            "UPDATE suggestions SET auto_close_policy = 'manual_confirm_only' "
            "WHERE tier = 'ai_enrichment'"
        )
    )

    # Backfill evidence_completeness & recheck_outcome for open rows blocked by incomplete/stale feeds.
    bind.execute(
        sa.text(
            "UPDATE suggestions "
            "SET evidence_completeness = CASE "
            "      WHEN evidence_json->>'auto_close_blocked' IN ('stale', 'stale_observation') THEN 'stale_feed' "
            "      ELSE 'incomplete_feed' "
            "    END, "
            "    recheck_outcome = CASE "
            "      WHEN evidence_json->>'auto_close_blocked' IN ('stale', 'stale_observation') THEN 'kept_open_stale' "
            "      ELSE 'kept_open_incomplete' "
            "    END "
            "WHERE status IN ('pending', 'snoozed') "
            "  AND evidence_json IS NOT NULL "
            "  AND COALESCE(evidence_json->>'auto_close_blocked', '') <> ''"
        )
    )

    # 2. Migrate suggestion_dismissals rows into unified suggestions rows.
    _migrate_suggestion_dismissals(bind)

    # 3. Drop Wave 16's 5 retired Core coverage-alert tables in FK-safe order (string literals for check_migrations.py).
    if "coverage_gaps" in present:
        op.drop_table("coverage_gaps")
    if "coverage_alert_exclusions" in present:
        op.drop_table("coverage_alert_exclusions")
    if "coverage_alert_people" in present:
        op.drop_table("coverage_alert_people")
    if "coverage_alert_teams" in present:
        op.drop_table("coverage_alert_teams")
    if "coverage_alerts" in present:
        op.drop_table("coverage_alerts")


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    present = set(insp.get_table_names())

    # 1. Restore Wave 16's 5 dropped Core coverage-alert tables.
    if "coverage_alerts" not in present:
        op.create_table(
            "coverage_alerts",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("name_key", sa.String(length=100), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("pairs", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("asset_filter", sa.String(length=1000), nullable=False),
            sa.Column("grace_days", sa.Integer(), nullable=False),
            sa.Column("recipients", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("last_run", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("created_by", sa.String(length=254), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("updated_by", sa.String(length=254), nullable=False),
            sa.CheckConstraint("grace_days BETWEEN 0 AND 90", name="ck_coverage_alerts_grace_days"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("name_key"),
        )

    if "coverage_alert_teams" not in present:
        op.create_table(
            "coverage_alert_teams",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("alert_id", sa.Integer(), nullable=False),
            sa.Column("team_id", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["alert_id"], ["coverage_alerts.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("alert_id", "team_id", name="uq_coverage_alert_teams_alert_team"),
        )
        op.create_index("ix_coverage_alert_teams_team_id", "coverage_alert_teams", ["team_id"], unique=False)

    if "coverage_alert_people" not in present:
        op.create_table(
            "coverage_alert_people",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("alert_id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["alert_id"], ["coverage_alerts.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("alert_id", "user_id", name="uq_coverage_alert_people_alert_user"),
        )
        op.create_index("ix_coverage_alert_people_user_id", "coverage_alert_people", ["user_id"], unique=False)

    if "coverage_alert_exclusions" not in present:
        op.create_table(
            "coverage_alert_exclusions",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("asset_id", sa.Integer(), nullable=False),
            sa.Column("tool", sa.String(length=20), nullable=False),
            sa.Column("review_on", sa.Date(), nullable=True),
            sa.Column("reason", sa.String(length=300), nullable=False),
            sa.Column("created_by", sa.String(length=254), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.CheckConstraint(
                "tool IN ('defender', 'intune', 'tenable', 'snow', 'vcenter', 'configmgr', 'azure')",
                name="ck_coverage_alert_exclusions_tool",
            ),
            sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("asset_id", "tool", name="uq_coverage_alert_exclusions_asset_tool"),
        )

    if "coverage_gaps" not in present:
        op.create_table(
            "coverage_gaps",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("alert_id", sa.Integer(), nullable=False),
            sa.Column("asset_id", sa.Integer(), nullable=False),
            sa.Column("seen_kind", sa.String(length=20), nullable=False),
            sa.Column("missing_kind", sa.String(length=20), nullable=False),
            sa.Column("found_at", sa.DateTime(), nullable=False),
            sa.Column("alerted_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["alert_id"], ["coverage_alerts.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "alert_id", "asset_id", "seen_kind", "missing_kind",
                name="uq_coverage_gaps_alert_asset_pair",
            ),
        )
        op.create_index("ix_coverage_gaps_alert_id", "coverage_gaps", ["alert_id"], unique=False)
        op.create_index("ix_coverage_gaps_asset_id", "coverage_gaps", ["asset_id"], unique=False)

    # 2. Drop the Wave 17 constraints & columns from suggestions (string literals for check_migrations.py).
    existing_cks = {c["name"] for c in insp.get_check_constraints("suggestions")}
    if "ck_suggestions_evidence_completeness" in existing_cks:
        op.drop_constraint("ck_suggestions_evidence_completeness", "suggestions", type_="check")
    if "ck_suggestions_auto_close_policy" in existing_cks:
        op.drop_constraint("ck_suggestions_auto_close_policy", "suggestions", type_="check")
    if "ck_suggestions_recheck_outcome" in existing_cks:
        op.drop_constraint("ck_suggestions_recheck_outcome", "suggestions", type_="check")

    cols = {c["name"] for c in insp.get_columns("suggestions")}
    if "evidence_completeness" in cols:
        op.drop_column("suggestions", "evidence_completeness")
    if "auto_close_policy" in cols:
        op.drop_column("suggestions", "auto_close_policy")
    if "recheck_outcome" in cols:
        op.drop_column("suggestions", "recheck_outcome")
    if "last_rechecked_at" in cols:
        op.drop_column("suggestions", "last_rechecked_at")
