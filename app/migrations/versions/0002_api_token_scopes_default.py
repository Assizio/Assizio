"""Give api_tokens.scopes its database default on registers created by 4.0.0.

4.1.0 added the default to 0001_initial.py after 4.0.0 had shipped, so a register created by 4.0.0 is at 0001 without
it (#1005). Setting it again on a newer register changes nothing. A default only fills in rows added later: the
permissions of every existing token stay exactly as they are.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-27
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("api_tokens", "scopes", existing_type=sa.JSON(), existing_nullable=False,
                    server_default=sa.text("""'["read"]'::json"""))


def downgrade() -> None:
    """Nothing to undo: 0001 as it stands today already sets this default."""
