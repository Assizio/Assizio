"""Add composite and partial indexes for 25k-asset Explorer and software impact scale (#630).

- ``ix_software_observations_open_title``: partial index on ``(company_id, title, version)`` where
  ``closed_at IS NULL`` for exact-product and version-filtered current inventory queries.
- ``ix_software_observations_closed_title``: partial index on ``(company_id, title, version)`` where
  ``closed_at IS NOT NULL`` for retained-history lookups without scanning active rows.
- ``ix_asset_tags_tag_asset``: covering composite index on ``(tag_id, asset_id)`` enabling index-only
  scans for tag-limited access filters across the register.
- ``ix_entity_links_observed``: partial index on ``(company_id)`` where
  ``status = 'active' AND origin LIKE 'observed:%'`` for O(1) observed-edge presence checks.
- ``ix_entity_links_company_status_id``: composite index on ``(company_id, status, id)`` for
  id-ordered bounded graph walks without sorting large frontiers.
- ``ix_assets_company_id_id``: composite index on ``(company_id, id)`` for index-only company
  membership verification during software inventory joins.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_software_observations_open_title",
        "software_observations",
        ["company_id", "title", "version"],
        postgresql_where=sa.text("closed_at IS NULL"),
    )
    op.create_index(
        "ix_software_observations_closed_title",
        "software_observations",
        ["company_id", "title", "version"],
        postgresql_where=sa.text("closed_at IS NOT NULL"),
    )
    op.create_index(
        "ix_asset_tags_tag_asset",
        "asset_tags",
        ["tag_id", "asset_id"],
    )
    op.create_index(
        "ix_entity_links_observed",
        "entity_links",
        ["company_id"],
        postgresql_where=sa.text("status = 'active' AND origin LIKE 'observed:%'"),
    )
    op.create_index(
        "ix_entity_links_company_status_id",
        "entity_links",
        ["company_id", "status", "id"],
    )
    op.create_index(
        "ix_assets_company_id_id",
        "assets",
        ["company_id", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_assets_company_id_id", table_name="assets")
    op.drop_index("ix_entity_links_company_status_id", table_name="entity_links")
    op.drop_index("ix_entity_links_observed", table_name="entity_links")
    op.drop_index("ix_asset_tags_tag_asset", table_name="asset_tags")
    op.drop_index("ix_software_observations_closed_title", table_name="software_observations")
    op.drop_index("ix_software_observations_open_title", table_name="software_observations")
