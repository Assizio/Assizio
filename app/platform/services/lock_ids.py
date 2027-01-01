"""Every PostgreSQL advisory lock id the register uses, in one place (#411, #384).

Two jobs that share an id make each skip the other's run, and two ids that differ only by accident are easy to
copy. Each lock is defined here once, with a name that says what it guards; the module that takes it imports it
(``from .lock_ids import EMAIL_ALERTS_LOCK_ID as ADVISORY_LOCK_ID``), so existing names keep working.
``tests/test_advisory_lock_ids.py`` checks that every id is unique, fits a signed 64-bit integer, and that no other
module defines a lock id of its own. To add a lock: add a constant here (next free number in its own block),
nothing else.

This module imports nothing, so ``app.migrate`` and ``app.connectors.reconcile`` can use it.
"""
from __future__ import annotations

# Held for the whole migration transaction: two starts during an upgrade must not run the same migration.
MIGRATION_LOCK_ID = 2_080_000_015
# Sync reconcile (app/connectors/reconcile.py, app/connectors/services/source_presence.py): serialises the retire/restore writes.
RECONCILE_LOCK_ID = 2_080_000_002
# Session-level lock class of a running sync (pg_advisory_lock(class, run id)); two-integer form.
RUN_LOCK_CLASS = 2_140_000_001
# Per-integration transaction lock class (Wave 12, Item 20): pg_advisory_xact_lock(class, integration_id).
INTEGRATION_SYNC_LOCK_CLASS = 2_140_000_002
# Deterministic sorted match-key lock class (Wave 12, Item 20): pg_advisory_xact_lock(class, key_hash) acquired in ascending order.
MATCH_KEY_LOCK_CLASS = 2_140_000_003
# Serialises case-insensitive Supplier / Location auto-creation during CSV imports (Wave 12, Item 11).
LOOKUP_CREATE_LOCK_CLASS = 2_140_000_004
# Serialises changes that could remove the last active admin (2.23.1).
ADMIN_CHANGE_LOCK_ID = 2_231_000_001
# One first admin, however many processes start at once.
BOOTSTRAP_LOCK_ID = 2_500_000_001

# Scheduled and manual jobs: one run at a time of each.
COVERAGE_ALERTS_LOCK_ID = 2_080_000_001
CONFIRMATIONS_LOCK_ID = 2_090_000_001
PEOPLE_IMPORT_LOCK_ID = 2_130_000_001
EMAIL_ALERTS_LOCK_ID = 2_170_000_001
LICENCE_IMPORT_LOCK_ID = 2_380_000_001
DIRECTORY_IMPORT_LOCK_ID = 2_450_000_001
SHAREPOINT_IMPORT_LOCK_ID = 2_460_000_001
DAILY_FACTS_LOCK_KEY = 2_480_001
MAILBOX_IMPORT_LOCK_ID = 2_530_000_001
AI_HOUSEKEEPING_LOCK_ID = 2_540_000_001
COLLECTOR_CHECK_LOCK_ID = 2_550_000_001
AI_ENRICHMENT_LOCK_ID = 2_712_000_001  # 3.12.0 (#522 Slice 3C): the daily AI enrichment proposals

# The job queue and worker (#411, 3.4.0).
JOB_HOUSEKEEPING_LOCK_ID = 2_600_000_001  # pruning finished jobs and stale workers: one worker at a time

# What's new (#347): one request announces a release; held until that request commits.
WHATS_NEW_ANNOUNCE_LOCK_ID = 2_570_000_347

# Tag rules at start-up (#481, 3.6.0): processes starting together take turns withdrawing broken rules and rechecking.
TAG_RULES_START_LOCK_ID = 2_600_000_481

# Notification daily digest (#477, app/collaboration/services/notification_mail.py).
NOTIFICATIONS_DIGEST_LOCK_ID = 2_680_000_001

# Hiding and deleting categories (#139, 3.12.0, app/register/services/categories.py): two admins at once must not both
# pass the "at least one category stays available" and "no asset uses it" checks. Held until the caller commits.
CATEGORY_CHANGE_LOCK_ID = 2_720_000_139

# Sealing the audit log into its hash chain (#541, 3.13.0, app/platform/services/audit_chain.py): one sealer at a time, so
# the sequence numbers have no gaps and no two rows follow the same row. Held until the batch commits.
AUDIT_SEAL_LOCK_ID = 2_730_000_541

# Loading the demo organisation (#1004, app/platform/services/demo_data.py): one load at a time, held until it is saved.
DEMO_LOAD_LOCK_ID = 2_740_001_004

# Unified Governance Inbox daily/manual evaluation (Wave 17, Item 15): one full sweep at a time.
SUGGESTIONS_EVALUATE_LOCK_ID = 2_750_000_017

# Daily Identity Risk time-decay recomputation and credential resiliency alerts (Wave 24, #967).
IDENTITY_RISK_LOCK_ID = 2_760_000_024
