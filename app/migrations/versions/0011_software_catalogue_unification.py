"""Wave 15 (v4.15.0, Item 1): Pre-install Software Catalogue decisions, decision history & zero-loss request migration.

Additive Core migration (zero-downtime safe: retired tables ``software_requests`` and
``software_reviews`` remain in Postgres until Wave 16 Core migration ``0012`` drops them).
- Extends ``software_decisions`` with pre-installation metadata (``title``, ``publisher``,
  ``conditions``, ``decision_date``, ``reviewer_id``, ``business_app_id``, ``supplier_id``,
  ``service_desk_ref``, ``service_desk_url``, ``pre_install``).
- Adds ``software_decision_history`` for immutable approval & review audit trail.
- Expands ``ck_freshservice_reference_kind`` to allow ``'software_decision'`` alongside
  ``'request'`` during rolling deploys, migrates existing ``software_requests`` +
  ``software_reviews`` into ``software_decisions`` + ``software_decision_history``, and
  re-keys ``freshservice_references`` (``kind='request'`` -> ``kind='software_decision'``).
"""
from __future__ import annotations

import hashlib
import json
from urllib.parse import urlparse

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def _normal(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def _product_key(
    publisher: str | None,
    title: str | None,
    edition: str | None = None,
    platform: str | None = None,
) -> str:
    values = (_normal(publisher), _normal(title), _normal(edition), _normal(platform))
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _clean_https_url(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text or len(text) > 500 or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    parsed = urlparse(text)
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    return text


def _map_decision(raw: str | None) -> tuple[str, bool]:
    val = (raw or "").strip().lower()
    if val in ("approved", "approved_conditions", "approved_with_conditions"):
        return "approved", False
    if val in ("denied", "rejected"):
        return "denied", False
    return "denied", True


def _map_personal_data(raw: str | None) -> str | None:
    val = (raw or "").strip().lower()
    return val if val in ("yes", "no") else None


def _map_ai_use(raw: str | None) -> str | None:
    val = (raw or "").strip().lower()
    if val == "yes":
        return "feature"
    if val == "no":
        return "none"
    if val in ("none", "feature", "service"):
        return val
    return None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("software_decisions")}

    add_cols: list[tuple[str, sa.Column]] = [
        ("title", sa.Column("title", sa.Text(), nullable=True)),
        ("publisher", sa.Column("publisher", sa.Text(), nullable=True)),
        ("conditions", sa.Column("conditions", sa.Text(), nullable=True)),
        ("decision_date", sa.Column("decision_date", sa.Date(), nullable=True)),
        ("reviewer_id", sa.Column("reviewer_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)),
        ("business_app_id", sa.Column("business_app_id", sa.Integer(), sa.ForeignKey("business_applications.id", ondelete="SET NULL"), nullable=True)),
        ("supplier_id", sa.Column("supplier_id", sa.Integer(), sa.ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True)),
        ("service_desk_ref", sa.Column("service_desk_ref", sa.String(120), nullable=True)),
        ("service_desk_url", sa.Column("service_desk_url", sa.String(500), nullable=True)),
        ("pre_install", sa.Column("pre_install", sa.Boolean(), nullable=False, server_default=sa.false())),
    ]
    for name, col in add_cols:
        if name not in existing_cols:
            op.add_column("software_decisions", col)

    existing_idx = {idx["name"] for idx in inspector.get_indexes("software_decisions")}
    for idx_name, col_name in (
        ("ix_software_decisions_reviewer_id", "reviewer_id"),
        ("ix_software_decisions_business_app_id", "business_app_id"),
        ("ix_software_decisions_supplier_id", "supplier_id"),
    ):
        if idx_name not in existing_idx:
            op.create_index(idx_name, "software_decisions", [col_name])

    if not inspector.has_table("software_decision_history"):
        op.create_table(
            "software_decision_history",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("decision_id", sa.Integer(), sa.ForeignKey("software_decisions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("stage", sa.String(40), nullable=False, server_default="decision"),
            sa.Column("decision", sa.String(30), nullable=False),
            sa.Column("reviewer_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("reviewer_name", sa.String(254), nullable=False, server_default=""),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("conditions", sa.Text(), nullable=True),
            sa.Column("recorded_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        )
        op.create_index(
            "ix_software_decision_history_decision_recorded",
            "software_decision_history",
            ["decision_id", "recorded_at"],
        )
        op.create_index(
            "ix_software_decision_history_company_id",
            "software_decision_history",
            ["company_id"],
        )

    # Expand FreshserviceReference kind check constraint to allow 'software_decision' alongside 'request'.
    if inspector.has_table("freshservice_references"):
        op.execute(sa.text("ALTER TABLE freshservice_references DROP CONSTRAINT IF EXISTS ck_freshservice_reference_kind"))
        op.create_check_constraint(
            "ck_freshservice_reference_kind",
            "freshservice_references",
            "kind IN ('asset','mapping','ticket','request','software_decision')",
        )

    # Backfill decision_date on existing software_decisions rows.
    op.execute(
        sa.text(
            "UPDATE software_decisions SET decision_date = CAST(decided_at AS DATE) "
            "WHERE decision_date IS NULL AND decided_at IS NOT NULL"
        )
    )

    # Zero-loss migration of existing software_requests + software_reviews -> software_decisions + history.
    if inspector.has_table("software_requests"):
        default_company_id = bind.execute(sa.text("SELECT id FROM companies ORDER BY id ASC LIMIT 1")).scalar()
        if default_company_id is not None:
            has_reviews = inspector.has_table("software_reviews")
            has_fs_refs = inspector.has_table("freshservice_references")
            has_observations = inspector.has_table("software_observations")

            # Preload freshservice_references company_id by legacy request id (kind='request').
            fs_ref_company: dict[int, int] = {}
            if has_fs_refs:
                for row in bind.execute(
                    sa.text(
                        "SELECT local_id, company_id FROM freshservice_references "
                        "WHERE kind = 'request' ORDER BY id ASC"
                    )
                ).mappings():
                    fs_ref_company.setdefault(row["local_id"], row["company_id"])

            # Preload open observed product keys on linked company assets with exact (publisher, title,
            # edition, platform) parity so pre_install stays TRUE unless an identical resolved catalogue
            # entry already exists (preventing platform-qualified Intune/Defender rows or null-publisher
            # observations from hiding migrated requests).
            observed_products: set[tuple[int, str]] = set()
            if has_observations:
                for obs in bind.execute(
                    sa.text(
                        """
                        SELECT DISTINCT o.company_id, o.publisher, o.title, o.edition, o.platform
                        FROM software_observations o
                        JOIN source_records sr
                          ON sr.integration_id = o.integration_id AND sr.external_id = o.device
                        JOIN assets a
                          ON a.id = sr.asset_id AND a.company_id = o.company_id
                        WHERE o.closed_at IS NULL
                          AND o.publisher IS NOT NULL AND btrim(o.publisher) <> ''
                          AND o.title IS NOT NULL AND btrim(o.title) <> ''
                        """
                    )
                ).mappings():
                    observed_products.add(
                        (
                            obs["company_id"],
                            _product_key(obs["publisher"], obs["title"], obs["edition"], obs["platform"]),
                        )
                    )

            reqs = bind.execute(
                sa.text(
                    """
                    SELECT r.id, r.fs_ticket, r.fs_url, r.application_name, r.description, r.purpose,
                           r.supplier_id, s.name AS supplier_name, r.contains_personal_data, r.ai_used,
                           r.grc_reference, r.decision, r.decision_date, r.decided_by, r.conditions,
                           r.owner_id, u.company_id AS owner_company_id,
                           sia.role AS owner_role, sia.is_owner AS owner_is_org_owner,
                           r.asset_id, a.company_id AS asset_company_id, r.created_by, r.created_at
                    FROM software_requests r
                    LEFT JOIN suppliers s ON s.id = r.supplier_id
                    LEFT JOIN assets a ON a.id = r.asset_id
                    LEFT JOIN users u ON u.id = r.owner_id
                    LEFT JOIN sign_in_accounts sia ON sia.person_id = u.id
                    ORDER BY COALESCE(r.decision_date, CAST(r.created_at AS DATE)) DESC, r.id DESC
                    """
                )
            ).mappings().all()

            for req in reqs:
                company_id = (
                    req["asset_company_id"]
                    or fs_ref_company.get(req["id"])
                    or req["owner_company_id"]
                    or default_company_id
                )
                title = (req["application_name"] or "").strip()
                if not title:
                    continue
                publisher = (req["supplier_name"] or "").strip() or None
                product = _product_key(publisher, title)
                decision_val, needs_review = _map_decision(req["decision"])
                pd_val = _map_personal_data(req["contains_personal_data"])
                ai_val = _map_ai_use(req["ai_used"])
                ticket_clean = (req["fs_ticket"] or "").strip()
                grc_clean = (req["grc_reference"] or "").strip()
                ref_val = (ticket_clean or grc_clean)[:120] or None
                url_val = _clean_https_url(req["fs_url"])
                notes_parts = [p.strip() for p in (req["purpose"], req["description"]) if p and p.strip()]
                if ticket_clean and grc_clean:
                    notes_parts.append(f"GRC reference: {grc_clean}")
                notes_val = "\n\n".join(notes_parts)[:2000] if notes_parts else None
                cond_val = (req["conditions"] or "").strip() or None
                decided_by = (req["decided_by"] or req["created_by"] or "").strip()[:254] or None
                decided_at = req["created_at"]
                reviewer_id = (
                    req["owner_id"]
                    if req["owner_id"] is not None
                    and (
                        req["owner_company_id"] == company_id
                        or (req["owner_role"] == "admin" and bool(req["owner_is_org_owner"]))
                    )
                    else None
                )
                is_pre_install = (company_id, product) not in observed_products

                existing_id = bind.execute(
                    sa.text(
                        "SELECT id FROM software_decisions WHERE company_id = :cid AND product = :prod"
                    ),
                    {"cid": company_id, "prod": product},
                ).scalar()

                if existing_id is None:
                    decision_id = bind.execute(
                        sa.text(
                            """
                            INSERT INTO software_decisions (
                                company_id, product, decision, needs_review, next_review,
                                personal_data, ai_use, notes, decided_by, decided_at,
                                title, publisher, conditions, decision_date, reviewer_id,
                                business_app_id, supplier_id, service_desk_ref, service_desk_url, pre_install
                            )
                            VALUES (
                                :company_id, :product, :decision, :needs_review, NULL,
                                :personal_data, :ai_use, :notes, :decided_by, :decided_at,
                                :title, :publisher, :conditions, :decision_date, :reviewer_id,
                                NULL, :supplier_id, :service_desk_ref, :service_desk_url, :pre_install
                            )
                            RETURNING id
                            """
                        ),
                        {
                            "company_id": company_id,
                            "product": product,
                            "decision": decision_val,
                            "needs_review": needs_review,
                            "personal_data": pd_val,
                            "ai_use": ai_val,
                            "notes": notes_val,
                            "decided_by": decided_by,
                            "decided_at": decided_at,
                            "title": title,
                            "publisher": publisher,
                            "conditions": cond_val,
                            "decision_date": req["decision_date"],
                            "reviewer_id": reviewer_id,
                            "supplier_id": req["supplier_id"],
                            "service_desk_ref": ref_val,
                            "service_desk_url": url_val,
                            "pre_install": is_pre_install,
                        },
                    ).scalar_one()
                else:
                    decision_id = existing_id
                    bind.execute(
                        sa.text(
                            """
                            UPDATE software_decisions
                            SET title = COALESCE(title, :title),
                                publisher = COALESCE(publisher, :publisher),
                                conditions = COALESCE(conditions, :conditions),
                                decision_date = COALESCE(decision_date, :decision_date),
                                reviewer_id = COALESCE(reviewer_id, :reviewer_id),
                                supplier_id = COALESCE(supplier_id, :supplier_id),
                                service_desk_ref = COALESCE(service_desk_ref, :service_desk_ref),
                                service_desk_url = COALESCE(service_desk_url, :service_desk_url),
                                personal_data = COALESCE(personal_data, :personal_data),
                                ai_use = COALESCE(ai_use, :ai_use),
                                notes = COALESCE(notes, :notes),
                                pre_install = CASE WHEN :pre_install THEN TRUE ELSE pre_install END
                            WHERE id = :id
                            """
                        ),
                        {
                            "id": decision_id,
                            "title": title,
                            "publisher": publisher,
                            "conditions": cond_val,
                            "decision_date": req["decision_date"],
                            "reviewer_id": reviewer_id,
                            "supplier_id": req["supplier_id"],
                            "service_desk_ref": ref_val,
                            "service_desk_url": url_val,
                            "personal_data": pd_val,
                            "ai_use": ai_val,
                            "notes": notes_val,
                            "pre_install": is_pre_install,
                        },
                    )

                # Record the migrated decision itself in software_decision_history.
                bind.execute(
                    sa.text(
                        """
                        INSERT INTO software_decision_history (
                            company_id, decision_id, stage, decision, reviewer_id,
                            reviewer_name, notes, conditions, recorded_at
                        )
                        VALUES (
                            :company_id, :decision_id, 'migrated_request', :decision, :reviewer_id,
                            :reviewer_name, :notes, :conditions, COALESCE(:recorded_at, timezone('utc', now()))
                        )
                        """
                    ),
                    {
                        "company_id": company_id,
                        "decision_id": decision_id,
                        "decision": (req["decision"] or decision_val)[:30],
                        "reviewer_id": reviewer_id,
                        "reviewer_name": (decided_by or "")[:254],
                        "notes": notes_val,
                        "conditions": cond_val,
                        "recorded_at": decided_at,
                    },
                )

                # Copy legacy software_reviews rows into software_decision_history.
                if has_reviews:
                    reviews = bind.execute(
                        sa.text(
                            """
                            SELECT stage, outcome, reviewer, review_date, reference, notes
                            FROM software_reviews
                            WHERE request_id = :rid
                            ORDER BY id ASC
                            """
                        ),
                        {"rid": req["id"]},
                    ).mappings().all()
                    for rev in reviews:
                        rev_notes = rev["notes"]
                        if rev["reference"]:
                            prefix = f"Reference: {rev['reference']}"
                            rev_notes = f"{prefix}\n{rev_notes}" if rev_notes else prefix
                        bind.execute(
                            sa.text(
                                """
                                INSERT INTO software_decision_history (
                                    company_id, decision_id, stage, decision, reviewer_id,
                                    reviewer_name, notes, conditions, recorded_at
                                )
                                VALUES (
                                    :company_id, :decision_id, :stage, :decision, NULL,
                                    :reviewer_name, :notes, NULL,
                                    COALESCE(CAST(:review_date AS TIMESTAMP), :fallback_at, timezone('utc', now()))
                                )
                                """
                            ),
                            {
                                "company_id": company_id,
                                "decision_id": decision_id,
                                "stage": (rev["stage"] or "review")[:40],
                                "decision": (rev["outcome"] or "not_recorded")[:30],
                                "reviewer_name": (rev["reviewer"] or "")[:254],
                                "notes": rev_notes,
                                "review_date": rev["review_date"],
                                "fallback_at": decided_at,
                            },
                        )

                # Re-key freshservice_references (kind='request', local_id=req.id) in the SAME company only.
                if has_fs_refs:
                    refs = bind.execute(
                        sa.text(
                            """
                            SELECT id, company_id, integration_id, external_id
                            FROM freshservice_references
                            WHERE kind = 'request' AND local_id = :rid AND company_id = :cid
                            ORDER BY id ASC
                            """
                        ),
                        {"rid": req["id"], "cid": company_id},
                    ).mappings().all()
                    for ref in refs:
                        collision = bind.execute(
                            sa.text(
                                """
                                SELECT id FROM freshservice_references
                                WHERE company_id = :cid AND integration_id = :iid
                                  AND kind = 'software_decision'
                                  AND (external_id = :ext OR local_id = :lid)
                                LIMIT 1
                                """
                            ),
                            {
                                "cid": ref["company_id"],
                                "iid": ref["integration_id"],
                                "ext": ref["external_id"],
                                "lid": decision_id,
                            },
                        ).scalar()
                        if collision is None:
                            bind.execute(
                                sa.text(
                                    """
                                    UPDATE freshservice_references
                                    SET kind = 'software_decision', local_id = :lid
                                    WHERE id = :id
                                    """
                                ),
                                {"lid": decision_id, "id": ref["id"]},
                            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("freshservice_references"):
        op.execute(sa.text("DELETE FROM freshservice_references WHERE kind = 'software_decision'"))
        op.execute(sa.text("ALTER TABLE freshservice_references DROP CONSTRAINT IF EXISTS ck_freshservice_reference_kind"))
        op.create_check_constraint(
            "ck_freshservice_reference_kind",
            "freshservice_references",
            "kind IN ('asset','mapping','ticket','request')",
        )

    if inspector.has_table("software_decision_history"):
        op.drop_index("ix_software_decision_history_company_id", table_name="software_decision_history")
        op.drop_index("ix_software_decision_history_decision_recorded", table_name="software_decision_history")
        op.drop_table("software_decision_history")

    existing_idx = {idx["name"] for idx in inspector.get_indexes("software_decisions")}
    for idx_name in (
        "ix_software_decisions_supplier_id",
        "ix_software_decisions_business_app_id",
        "ix_software_decisions_reviewer_id",
    ):
        if idx_name in existing_idx:
            op.drop_index(idx_name, table_name="software_decisions")

    existing_cols = {col["name"] for col in inspector.get_columns("software_decisions")}
    for col_name in (
        "pre_install",
        "service_desk_url",
        "service_desk_ref",
        "supplier_id",
        "business_app_id",
        "reviewer_id",
        "decision_date",
        "conditions",
        "publisher",
        "title",
    ):
        if col_name in existing_cols:
            op.drop_column("software_decisions", col_name)
