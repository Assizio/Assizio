# Assizio Core Changelog

All notable changes to **Assizio Core** are documented here under **New**, **Changed**, **Fixed**, **Security**, and **Removed**.

## 4.9.0 (30 December 2026)

Upgrade from 4.8.0 at 0007. No new Core schema migration, setting, or permission is required.

### New

- Evolved **My items** (`/my-assets`) into a tabbed Action Hub with **All**, **Needs action**, **My assets & loans**, and **Recent activity** views, surfacing pending owner confirmations, in-transit deliveries, active loans, recent confirmation and delivery history, and optional extension action queues in one place without JavaScript.

### Changed

- Added an `Extension.my_items_providers` hook so optional extension modules can contribute action cards to **My items** with server-side relative URL sanitisation, CSRF protection, and read-only licence safeguards while keeping Assizio Core strictly isolated.
- Added an **Open asset record** context-menu action helper (`data-ctx-asset-href`) in the shared list context menu script.

### Fixed

- Fixed database schema downgrade (`app/migrate.py`) to cleanly downgrade and drop extension version tables before downgrading the Core schema to base.
- Registered the `identities` feature area and `owner` action verb in the anonymous telemetry feature catalogue so extension route telemetry validates cleanly.

### Security

- Hardened **My items** relative action paths against control characters and protocol-relative redirects, scoped **Recent activity** strictly to the signed-in user's own confirmations, received deliveries, and asset access scope, and enforced read-only licence stripping on extension action buttons.

## 4.8.0 (30 December 2026)

Upgrade from 4.7.0 at 0006. Core schema advances to `0007` (an additive constraint update on `entity_links`); no new setting or permission is required in Assizio Core.

### Changed

- Widened the relationship graph `entity_links` check constraints (`0007`) to allow extension-contributed `identity` records and `instantiates` / `authenticates_as` relationships while keeping Assizio Core free of optional module tables.
- Added entitlement-aware dynamic registration for extension governance signals and entity types at startup so Core stays isolated when optional packages are not installed.
- Extended the shared Microsoft Entra connector with bounded, optional directory reads (app registrations, service principal sign-in reports, PIM role eligibility schedules, and role-assignable security groups) with strict next-link validation, 403/unlicensed degradation, and credential-secret stripping at the connector boundary.

## 4.7.0 (30 December 2026)

Upgrade from 4.6.0 at 0006. No new schema migration, setting, or permission is required in Assizio Core.

### New

- Added **in-transit asset move recovery**: editors and administrators can cancel an in-transit move (restoring the asset's prior lifecycle stage and writing an audit entry) or adjust the receiving location or person when confirming receipt, including without JavaScript.
- Added a no-JS **Load category fields** button on the New and Edit asset form so category-specific detail fields, custom fields, and subtype suggestions can be loaded without JavaScript.

### Changed

- Formally documented Assizio as a single-organisation deployment per instance (supporting multiple Microsoft 365 tenants per organisation; separate organisations should run separate instances).
- Surfaced the PostgreSQL 17 to 18 upgrade warning directly inside the Upgrading section of `docs/DEPLOY.md`.

### Fixed

- Fixed `/dashboard/edit` failing when a dashboard included a pinned saved-view tile.
- Preserved hand-set asset owners across connector syncs by clearing synced-owner provenance markers whenever an owner is changed manually, via CSV import, via REST API, or during asset merge.
- Fixed money parsing (`parse_money`) rejecting malformed comma-decimal values such as `2,50` instead of silently stripping the comma.
- Improved keyboard focus contrast on focal graph nodes and added mobile scroll padding so the floating bulk-action bar does not cover the last list row on narrow screens.

### Security

- Hardened SSO email auto-linking to fail closed when multiple Entra tenants are configured or tenant affinity conflicts with an existing directory link.
- Prevented unrecognised email addresses typed during failed sign-in attempts from being stored verbatim in security event logs.
- Hardened hash-chained audit log verification so erasure gaps are accepted only from verified, chronologically subsequent erasure events, and carried forward prior erasure ranges when an administrator is later erased.
- Prevented editing or linking GDPR-erased people and expunged clean restricted objects loaded inside privileged session blocks for tag-limited users.

## 4.6.0 (30 December 2026)

Upgrade from 4.5.0 at 0006. No new schema migration, setting, or permission is required in Assizio Core.

### Changed

- Added clean extension hooks across the Asset list, CSV exports, REST API v1 (`/api/v1/assets`), bulk selection, Governance Inbox auto-close guards, and multi-company audit scoping while keeping Assizio Core strictly isolated.
- Improved the Asset list `Use query` popover and filtered empty-state messaging when viewing extension-filtered asset lists.

### Fixed

- Hardened Asset list bulk selection (`Select all matching` and active-filter re-checks) so extension-filtered list views only operate on the matching records.
- Aligned Setup mode navigation checks in the Core test suite.

## 4.5.0 (29 December 2026)

Upgrade from 4.4.0 at 0005 (Core migrates to 0006 for per-company Setup mode, connector first-sync tracking, and three-valued security evidence columns).

### New

- Added per-company **Setup mode** under **Settings → Register set-up → Setup mode** (`/admin/setup`) for built-in Administrators: pauses weekly suggestion notifications and scheduled notification digests while connectors, owners, and baselines are loaded, calms Day-1 Home attention noise, displays a persistent calm top rail for Administrators, and provides a 4-step **Go-live readiness checklist** with one-click Day-1 baselining and full audit logging.
- Added a configurable **initial confirmation grace window** (default 30 days, adjustable from 0 to 365 days under **Settings → Owner confirmation**) so newly owned assets with a blank review date do not immediately appear overdue on Day 1.
- Added explicit **Three-Valued Evidence States** (`measured`, `measured_zero`, `missing_row`, `incomplete_import`, `stale_observation`) with last-measured timestamps, honest Asset List Health marks, Asset Detail last-measured stamps and case-guard notices, and auto-closure protection for open findings when source evidence is missing, incomplete, or stale.

### Changed

- Replaced full delete-and-reinsert writes for device security summaries with batched PostgreSQL upserts that preserve prior dated measurements whenever a device is absent from a sparse export or a security sync fails.
- Tracked each connector's earliest completed sync timestamp (`first_synced_at`) so newly enabled connectors are not judged before finishing their first sync.

### Fixed

- Prevented listed devices absent from a sparse security export or affected by an incomplete sync from being overwritten with zero findings or displayed as `Healthy`.

## 4.4.0 (29 December 2026)

Upgrade from 4.3.0 at 0005. No new schema migration, setting, or permission is required in Assizio Core.

### Changed

- Enriched Microsoft Intune device sync payloads with directory join type, jailbroken status, enrollment type, and SKU family posture fields, with bounded payload sizes during reconciliation.
- Extended design-system guardrail checks across optional extension stylesheets and updated the built-in roadmap snapshot.

### Fixed

- Fixed icon alignment, spacing, and typography inside inline tooltip badges on directory and posture tables.

## 4.3.0 (29 December 2026)

Upgrade from 4.2.1 at 0005 (or from 4.1.1 at 0003). No new schema migration, setting, or permission is required.

### New

- Added an **Editions and add-ons** overview page (`/editions`, linked from Settings and Help for non-Staff roles) and a calm summary of optional Intelligence and Identity connectors at the bottom of **Settings → Connectors**.

### Changed

- Overhauled the public README with a visual product tour (all 6 light and dark Harbourside screenshots), an Asset Intelligence architecture diagram, and clearer Core vs Intelligence vs Identity positioning.
- Standardised all `4.x` public release notes under canonical **New**, **Changed**, **Fixed**, **Security**, and **Removed** sections.
- Aligned PostgreSQL 18 support and PostgreSQL 17 logical-upgrade guidance in `docs/DEPLOY.md` and updated `docs/CONNECTORS.md` with live Microsoft 365 Business Premium connector verification notes.

## 4.2.1 (29 December 2026)

Upgrade from 4.2.0 at 0005 (or from 4.1.1 at 0003). No new schema migration, setting, or permission is required.

### Fixed

- Linked the fictional Harbourside demo leaver to their demo Microsoft Entra identity so `demo-data load` records their disabled account state under the linked-only leaver rule.
- Refreshed the built-in roadmap snapshot.

## 4.2.0 (29 December 2026)

Upgrade from 4.1.1 at 0003 (Core migrates to 0005).

### Changed

- Converted flexible asset, source record, and register JSON columns to PostgreSQL `JSONB` with GIN indexes for faster search and filtering.

### Fixed

- Automatic owner confirmations now require both a recent connector sync and recent device activity (`last_seen`) on the same live source record, and skip `in_repair`, `pending_disposal`, and inactive lifecycle stages.
- Named person owners consistently take precedence over team owners across confirmations, *My items*, search scope, and notifications.
- Changing an owner confirmation frequency recalculates `next_review` in a single batched update only for inheriting assets whose date still matches the previous calculated date (preserving manual overrides).
- Newly created assets with `last_reviewed` set and a blank `next_review` always calculate `next_review`.
- CSV people imports wrap user and team creation in savepoints and reject cross-company email collisions; Entra leaver states apply strictly to linked Entra identities.
- Surrounding whitespace is stripped from pasted API keys, tokens, client secrets, and URLs while preserving exact characters on user-chosen passwords.
- Nullable and date list sorts place blank values last in both ascending and descending directions.

### Security

- Hardened the default Docker Compose setup (`app` and `worker`) with a read-only root filesystem, bounded `noexec,nosuid,nodev` `/tmp` tmpfs, and `XDG_CACHE_HOME=/tmp/.cache`.
- Added a hash-verified `requirements-dev.lock` for development and test dependencies.

## 4.1.1 (27 December 2026)

Core is available as source under Apache 2.0. Build it locally with Docker Engine 28.0.0 or later and the Docker Compose plugin. A signed public Core Docker image is planned for a later release. Intelligence and Identity are coming separately (`licensing@assizio.com`).

### New

- Explore Assizio Core immediately with the fictional Harbourside demo company, or import your own people from Microsoft Entra ID and devices from Microsoft Intune.
- Manage tags, run basic Access Reviews, and verify the tamper-evident hash-chained audit log out of the box in Core.

### Fixed

- Docker Compose labels locally built images with the running release version.
- Pressing Escape dismisses hover label details and keeps them closed while the pointer remains over the label.
