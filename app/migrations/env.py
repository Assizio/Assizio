"""Alembic environment. Always driven from app.migrate with a live connection; never from the CLI alone."""

from __future__ import annotations

from alembic import context

from app import models  # noqa: F401  (register every table on Base.metadata)
from app.db import Base
from app.migrate import _include_core

config = context.config
connection = config.attributes.get("connection")
if connection is None:  # pragma: no cover - guard against running `alembic` directly without app.migrate
    raise RuntimeError("Run migrations through app.migrate (the app runs them when it starts), not the alembic command.")

context.configure(
    connection=connection,
    target_metadata=Base.metadata,
    render_as_batch=False,  # PostgreSQL only (2.0.0): autogenerate plain ALTERs. Revisions 0001-0007 still use batch ops, which run as plain ALTERs here.
    compare_type=True,
    include_object=_include_core,  # not the search indexes (2.37.0) or an extension's tables (#1007): see app/migrate.py
)

with context.begin_transaction():
    context.run_migrations()
