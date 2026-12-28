"""Stock-takes, comments and team notes belong to a company (#1008, S-H3 and S-M3)

Adds comments.company_id, the author's company, and teams.notes_company_id, the company that wrote the team's
description and notes. A comment already there takes its author's company as it is now; one whose author is gone stays
empty. A team's words take the only company with a member or an asset in it, and stay empty when several have. In a
register with several companies, words left empty are kept in the database but shown to nobody.

Adds stock_takes.company_id. A stock-take already there takes the company of the person who started it, when the person
who finished it is of the same company and the assets seen, if any, include one of that company's. With no such person
left it takes the one company every asset seen belongs to. Anything else stays empty, which hides it in a register with
several companies. A register with one company fills every row.

Numbered 0003 because #1005 adds 0002.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-27
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

BACKFILL_SQL = """
WITH known AS (
    SELECT t.id,
           (SELECT u.company_id FROM users u WHERE lower(u.email) = lower(t.started_by) LIMIT 1) AS starter,
           (SELECT u.company_id FROM users u WHERE lower(u.email) = lower(t.finished_by) LIMIT 1) AS finisher,
           (SELECT array_agg(DISTINCT a.company_id) FROM stock_take_items i JOIN assets a ON a.id = i.asset_id
             WHERE i.stock_take_id = t.id) AS held
      FROM stock_takes t
     WHERE t.company_id IS NULL
), placed AS (
    SELECT id, finisher, held,
           coalesce(starter, CASE WHEN cardinality(held) = 1 THEN held[1] END) AS company
      FROM known
)
UPDATE stock_takes t SET company_id = p.company
  FROM placed p
 WHERE p.id = t.id AND p.company IS NOT NULL
   AND coalesce(p.finisher, p.company) = p.company
   AND (p.held IS NULL OR p.held = ARRAY[p.company])
"""
COMMENTS_SQL = """
UPDATE comments c SET company_id = u.company_id FROM users u WHERE u.id = c.author_id AND c.company_id IS NULL
"""
TEAM_NOTES_SQL = """
WITH held AS (
    SELECT m.team_id AS id, u.company_id FROM team_members m JOIN users u ON u.id = m.user_id
     UNION
    SELECT t.id, a.company_id FROM teams t JOIN assets a ON lower(btrim(a.owner_group)) = t.name_key
), alone AS (
    SELECT id, min(company_id) AS company_id FROM held GROUP BY id HAVING count(DISTINCT company_id) = 1
)
UPDATE teams t SET notes_company_id = alone.company_id FROM alone
 WHERE alone.id = t.id AND t.notes_company_id IS NULL AND (t.description <> '' OR t.notes <> '')
"""
ONLY_COMPANY_SQL = """
UPDATE stock_takes SET company_id = first_company_id()
 WHERE company_id IS NULL AND (SELECT count(*) FROM companies) = 1
"""
ONLY_COMPANY_COMMENTS_SQL = """
UPDATE comments SET company_id = first_company_id()
 WHERE company_id IS NULL AND (SELECT count(*) FROM companies) = 1
"""
ONLY_COMPANY_NOTES_SQL = """
UPDATE teams SET notes_company_id = first_company_id()
 WHERE notes_company_id IS NULL AND (description <> '' OR notes <> '') AND (SELECT count(*) FROM companies) = 1
"""
COLUMNS = (("stock_takes", "company_id", "RESTRICT"), ("comments", "company_id", "SET NULL"),
           ("teams", "notes_company_id", "SET NULL"))


def upgrade() -> None:
    for table, column, on_delete in COLUMNS:
        op.add_column(table, sa.Column(column, sa.Integer(), nullable=True))
        op.create_foreign_key(f"{table}_{column}_fkey", table, "companies", [column], ["id"], ondelete=on_delete)
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column], unique=False)
    for statement in (BACKFILL_SQL, ONLY_COMPANY_SQL, COMMENTS_SQL, ONLY_COMPANY_COMMENTS_SQL, TEAM_NOTES_SQL,
                      ONLY_COMPANY_NOTES_SQL):
        op.execute(statement)


def downgrade() -> None:
    for table, column, _on_delete in reversed(COLUMNS):
        op.drop_index(op.f(f"ix_{table}_{column}"), table_name=table)
        op.drop_column(table, column)
