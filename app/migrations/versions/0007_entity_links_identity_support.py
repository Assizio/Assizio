"""Allow extension-contributed ``identity`` nodes and NHI edge relationships on ``entity_links`` (#965).

Widens the three CHECK constraints on ``entity_links`` so first-class Non-Human Identity
records (contributed by the optional Identity module) can participate in the relationship
graph with ``instantiates`` (App Registration -> Service Principal) and ``authenticates_as``
(Application / Asset -> Identity) edges while keeping Core's schema completely free of
commercial tables.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-30
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

_OLD_TYPES = (
    "'asset', 'business_app', 'person', 'supplier', 'contract', 'team', "
    "'location', 'certificate', 'licence', 'business_service'"
)
_NEW_TYPES = _OLD_TYPES + ", 'identity'"

_OLD_RELS = (
    "'hosted_on', 'depends_on', 'owned_by', 'used_by', 'administers', 'supplied_by', "
    "'governed_by', 'secures', 'authenticates_via', 'member_of', 'located_at', 'supports'"
)
_NEW_RELS = _OLD_RELS + ", 'instantiates', 'authenticates_as'"


def upgrade() -> None:
    op.drop_constraint("ck_entity_links_source_type", "entity_links", type_="check")
    op.drop_constraint("ck_entity_links_target_type", "entity_links", type_="check")
    op.drop_constraint("ck_entity_links_relationship_type", "entity_links", type_="check")

    op.create_check_constraint("ck_entity_links_source_type", "entity_links", f"source_type IN ({_NEW_TYPES})")
    op.create_check_constraint("ck_entity_links_target_type", "entity_links", f"target_type IN ({_NEW_TYPES})")
    op.create_check_constraint(
        "ck_entity_links_relationship_type", "entity_links", f"relationship_type IN ({_NEW_RELS})"
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "DELETE FROM entity_links "
            "WHERE source_type = 'identity' OR target_type = 'identity' "
            "   OR relationship_type IN ('instantiates', 'authenticates_as')"
        )
    )
    op.drop_constraint("ck_entity_links_source_type", "entity_links", type_="check")
    op.drop_constraint("ck_entity_links_target_type", "entity_links", type_="check")
    op.drop_constraint("ck_entity_links_relationship_type", "entity_links", type_="check")

    op.create_check_constraint("ck_entity_links_source_type", "entity_links", f"source_type IN ({_OLD_TYPES})")
    op.create_check_constraint("ck_entity_links_target_type", "entity_links", f"target_type IN ({_OLD_TYPES})")
    op.create_check_constraint(
        "ck_entity_links_relationship_type", "entity_links", f"relationship_type IN ({_OLD_RELS})"
    )
