# Assizio Core Changelog

All notable changes to **Assizio Core** are documented here under **New**, **Changed**, **Fixed**, **Security**, and **Removed**.

## 4.21.0 (31 December 2026)

Upgrade from 4.20.0 at `0014` (Core migrates to `0015`, adding `setup_stage_states`, `finding_triage_decisions`, and `first_discovery_snapshots` while preserving `companies.implementation_mode_*`). No new environment setting or connector permission change is required.

### New

- Added 7-stage skippable Guided Setup Mode (`connect`, `discover`, `compare`, `reconcile`, `assign`, `govern`, `go_live`) on `/admin/setup` with live readiness telemetry, progress bar, per-stage Mark done / Skip / Restore actions, and a dedicated Apply initial grace action.
- Added selective per-group Day-1 finding handling (`POST /admin/setup/triage`) keeping critical and high findings flagged prominently by default and recording audited dispositions (`investigate_now`, `assign_team`, `defer_until`, `accept_risk` with mandatory justification) directly onto Governance Inbox cases.
- Added Go-Live notification preview on `/admin/setup` showing exact notification channels and distinct recipients that will activate when exiting Setup Mode.
- Added the **First-Discovery Report** (`/reports/first-discovery`) with three-valued evidence badges (`Measured`, `Confirmed zero`, `Cannot determine — collection incomplete`), direct filtered drill-through links, Admin baseline snapshots (`POST /reports/first-discovery/snapshot`), and onboarding-vs-now pilot comparison deltas.

### Changed

- Updated Setup Mode enter and exit transitions to capture onboarding and go-live First-Discovery snapshots automatically and excluded active future snoozes from open Day-1 finding counts.

### Security

- Added multi-company audit scoping (`app/platform/services/audit_scope.py`), built-in Admin + CSRF protection for setup triage and baseline snapshot routes, tag-limit scoping on `/reports/first-discovery`, and GDPR subject-access export and erasure coverage for `setup_stage_states`, `finding_triage_decisions`, and `first_discovery_snapshots`.

## 4.20.0 (31 December 2026)

Upgrade from 4.19.0 at `0014`. No Core schema migration, environment setting, or connector permission change is required.

### Changed

- Extended Core's My items Action Hub (`app/collaboration/services/my_items_hub.py`, `app/register/templates/my_assets.html`, and `app/static/css/app.css`) with optional structured current-to-proposed diff pills, status badges, inline stale-state alerts, and danger action buttons for extension-contributed queues.
- Allowed company-allocated service accounts to read software catalogue summaries in `app/register/services/software_query.py` while keeping unallocated service accounts refused.
- Updated `app/platform/templates/help_using.html` to reference the current `get_person_access` assistant tool name.

### Security

- Added signed-in route rule in `app/platform/services/permissions.py` for `/my-assets/ai-proposals/{proposal_id}`.

## 4.19.0 (31 December 2026)

Upgrade from 4.18.0 at `0014`. No Core schema migration, environment setting, or connector permission change is required.

### Changed

- Refined Governance Inbox non-entity finding visibility and permission routing so extension-contributed findings enforce their owning module's entitlement and asset access rules cleanly.
- Added Aurora radio-card and summary-heading styling helpers with WCAG 2.2 AA checked-state contrast in `app/static/css/app.css`.

### Security

- Added built-in Admin route guards in `app/platform/services/permissions.py` for new connector and worker administration endpoints.

## 4.18.0 (31 December 2026)

Upgrade from 4.17.0 at `0013`. Core schema advances to `0014` (adding `created_at` and `updated_at` timestamps to `list_views`, adding partial GIN index `ix_assets_custom_attrs_gin` on `(attributes -> 'custom')`, and dropping Wave 17's retired `suggestion_dismissals` table). No new environment setting or connector permission is required.

### New

- Added Core's unified SQL query engine (`app/reporting/services/query_engine.py`) and extensible field registry (`app/reporting/services/field_registry.py`) covering Core entities (`asset`, `business_app`, `supplier`, `contract`, `person`, `location`, `team`, `licence`), all 9 custom field types (`custom.<key>`) with safe PostgreSQL casts, and extension query registration hooks (`Extension.query_entities`, `Extension.query_fields`).
- Added full Personal Views lifecycle management (create, rename, update columns and filters, set or clear default, delete, and reset columns) with a calm Views menu, in-place Manage Views sheet, and full no-JS `/list-views/manage` page (`DDR-040`), plus personal Saved Filter rename support on the asset list.

### Changed

- Unified canonical blank/`NULL` semantics across asset list filters, exports, and Core's SQL query engine: `NULL` and whitespace-only strings match identically as blank, omitted checkbox custom fields match `false`/blank, and negative comparisons (`neq`, `is_not`, `not_in`, `none_of`, `not_contains`) consistently include blank/`NULL` rows.

### Fixed

- Fixed unticked custom checkbox filters missing assets whose JSONB key was absent, and fixed person-field empty/not-empty and merged-person matching in asset list filters.
- Preserved caller `statement_timeout` cleanly across query savepoint execution.

### Security

- Enforced role permissions, field-level access checks, `#1009` tag-limit boundaries, company-scoped joins, and extension entitlement checks uniformly inside Core's SQL query engine.

### Removed

- Dropped Wave 17's retired `suggestion_dismissals` table via Core migration `0014` and removed its residual GDPR scrub helper.

## 4.17.0 (31 December 2026)

Upgrade from 4.16.0 at `0012`. Core schema advances to `0013` (extending `suggestions` with recheck provenance, auto-close policy, and three-valued evidence completeness, migrating active `suggestion_dismissals` into `suggestions`, and dropping the 5 retired `coverage_alerts*` tables from 4.16.0). No new environment setting or connector permission is required.

### New

- Unified leaver, warranty, unseen device, and end-of-support checks into stored `Suggestion` cases alongside lifecycle and compound risk findings, with uniform ownership, case history, snooze, dismiss, reopen, and resolution.
- Added the **Detailed list** and **Compact triage** (queue + side inspector) layout toggle on `/suggestions` (`DDR-039`, superseding `DDR-015`), working fully without JavaScript.
- Added an **Authorised Owner Picker** (plus **Assign to me** and **Unassign**) restricted to active non-staff users permitted to view and act on the finding's subject.
- Added inline per-rule **Recheck now** (`POST /suggestions/inbox/{id}/recheck`), three-valued incomplete/stale sync safeguards, daily scheduled `suggestions-evaluate`, and unrestricted-editor **Refresh all findings**.

### Changed

- Unified Home, Asset Detail, and the Asset List Health column to read from open stored `Suggestion` rows.
- Updated Setup Mode baselining and readiness counts to use unified stored `Suggestion` rows cleanly.

### Fixed

- Fixed a double `case_revision` increment during Setup Mode baselining.
- Removed the retired company filter picker on `/suggestions`.

### Security

- Enforced `people:none` privacy on case owner display and assignment, `#1009` tag-limit related-record withholding across Home and Asset Detail, and `unlimited=True` on `/suggestions/refresh`. Preserved GDPR scrubbing on residual `suggestion_dismissals` pending Core `0014` drop.

### Removed

- Retired `/suggestions/dismiss`, `/suggestions/restore`, and the `SuggestionDismissal` ORM model; dropped Wave 16's 5 retired Core `coverage_alerts*` tables via Core migration `0013`.

## 4.16.0 (31 December 2026)

Upgrade from 4.15.0 at `0011`. Core schema advances to `0012` (dropping the retired `software_requests` and `software_reviews` tables migrated in 4.15.0). No new environment setting or connector permission is required.

### Changed

- Unified Core governance signals (`app/platform/services/signals.py`), inbox drift checks (`app/collaboration/services/suggestion_rules.py`), sightings expected-only filtering (`app/connectors/services/sightings.py`), and asset list gap filtering (`app/register/services/assets.py`) on shared extension capability hooks.
- Updated connector help pages and role action descriptions to remove references to retired alert lists.

### Fixed

- Fixed multi-tool security signal and drift evaluation so exempting one security tool never silences an unexempted gap on another enabled security tool.
- Hardened the asset list gap filter subquery with explicit company-scoped, non-retired device-record checks and point-in-time reference dates.

### Security

- Maintained GDPR subject-access export and person erasure across retired tables pending drop while removing dropped `software_requests` and `software_reviews` references cleanly after Core `0012`.

### Removed

- Dropped the retired `software_requests` and `software_reviews` tables via Core migration `0012_drop_software_requests.py` (data was migrated into `software_decisions` and `software_decision_history` in 4.15.0).

## 4.15.0 (31 December 2026)

Upgrade from 4.14.0 at `0010`. Core schema advances to `0011` (extending `software_decisions` for pre-installation decisions, adding `software_decision_history`, and migrating existing software requests and reviews with zero data loss). No new environment setting or connector permission is required.

### New

- Added **Pre-installation Software Catalogue decisions** (`/software/decisions/new`, **Add decision** on `/software`) so whole-register editors and administrators can approve or deny software before it is installed, attach conditions, next review dates, personal data and AI assessments, HTTPS reference links, suppliers, and active-owner Business Applications, and review the immutable **Decision and review history** on each product page.
- Automatically converged pre-install decisions with discovered installations when connectors report matching software in `SoftwareSnapshot` / `SoftwareObservation`.
- Consolidated connector software ingestion onto `SoftwareSnapshot` / `SoftwareObservation` and device rollups, retiring connector-synthesised generic software assets while keeping manual ISO 27002 software assets untouched.

### Security

- Enforced whole-register `assets:edit` and `suppliers:edit`, CSRF, HTTPS-only reference URLs, active-owner company-scoped application links, multi-company isolation on flat-row retirement, and full GDPR export and erasure across `software_decisions`, `software_decision_history`, and residual retired request tables.

### Removed

- Retired the separate **Software requests** section (`/requests`, `POST /api/v1/requests`, and the `software_requests` module toggle); all existing requests and review histories migrate automatically into the Software Catalogue during upgrade.

## 4.14.0 (31 December 2026)

Upgrade from 4.13.0 at `0010` (no Core database migration is required). No new environment setting or connector permission is required.

### New

- Extended untouched-field tracking (`rendered_*` diffing) across all eight connector-managed fields (`os_name`, `os_version`, `ip_addresses`, `serial_number`, `hostname`, `manufacturer`, `model`, `assigned_user_id`) so editing unrelated details such as notes never accidentally locks technical fields against future connector updates.
- Added an explicit audited **Release manual override** control (`POST /assets/{asset_id}/release-override`, available inline in Asset Details) allowing editors to intentionally hand a manually pinned field back to connected tools.
- Added a **Field conflict** filter and formatted conflict view in the Reconciliation workspace.

### Fixed

- Protected pre-existing human-entered values on manual assets and manually cleared fields from being silently overwritten by connector syncs until explicitly released.

## 4.13.0 (31 December 2026)

Upgrade from 4.12.0 at `0009`. Core schema advances to `0010` (adding indexed `bios_uuid`, `cloud_instance_id`, and `edr_agent_id` columns on `source_records`, plus `asset_do_not_merge` and `reconciliation_decisions` tables). No new environment setting or connector permission is required.

### New

- Added expanded match keys (`bios_uuid`, `cloud_instance_id`, `edr_agent_id`) with partial functional B-tree indexes on `source_records`, integrated into batched matching and reconciliation with conflict guards so renamed machines match reliably while cloned machines with distinct BIOS UUIDs stay separate.
- Added permanent **Do not merge** protection (`asset_do_not_merge`) blocking manual and reconciliation merges until a reviewer removes the rule.
- Added immutable **Reconciliation decision history** (`reconciliation_decisions`) capturing every merge, separation, deferral, and relationship correction independently of asset notes.
- Added the **Reconciliation workspace** (`/reconciliation`) under Governance for whole-register Editors+ to triage ambiguous matches and identifier conflicts from spreadsheet imports and connectors, merge duplicates atomically, manage Do not merge rules, and inspect decision history.

### Security

- Enforced whole-register `assets:edit` permissions, company isolation, CSRF protection, and atomic merge+decision transactions across all `/reconciliation` routes.
- Added GDPR subject-access export and person erasure coverage for `asset_do_not_merge` and `reconciliation_decisions` with bystander-safe redaction.

## 4.12.0 (30 December 2026)

Upgrade from 4.11.0 at `0008`. Core schema advances to `0009` (adding indexed asset-matching support, CSV import mapping/job/reconciliation tables, and dropping the tables retired in `4.11.0`). No new environment setting or connector permission is required.

### New

- Added a unified, duplicate-free **CSV asset import wizard** (`/import/assets`) using shared canonical matching (`asset_tag`, `serial_number`, `hostname`) so re-importing the same spreadsheet or syncing connectors converges cleanly to one asset instead of creating duplicates.
- Added interactive **column mapping** remembered per spreadsheet header layout, plus opt-in **auto-creation of missing Suppliers and Locations** gated on caller edit permissions and audited.
- Added **possible-duplicate queueing** for ambiguous matches and hostname-vs-serial conflicts so uncertain rows are held for review rather than creating duplicate assets.
- Added **background worker CSV imports** storing compressed uploads in PostgreSQL (lifting the old 5,000-row cap up to 100,000 rows / 50 MB) with a live progress page and automatic payload cleanup on completion, failure, or expiry.
- Added functional B-tree match indexes and batched indexed lookups (`BatchedAssetIndex`) eliminating full-table asset preloads during connector syncs and imports.

### Changed

- Replaced the single global connector sync lock with per-integration locks, bounded striped sorted match-key locks, ascending `Asset.id FOR UPDATE` locking, and on-demand `tag_counters` pre-locking so multiple connectors sync concurrently without deadlocks.
- Added expired and orphaned CSV import payload cleanup to `notifications-housekeeping`.

### Security

- Re-verified user permissions, active status, tag-access limits, and company membership in the background worker before applying queued CSV imports, with session token binding, column/decompression caps, and GDPR subject-access / erasure coverage for import jobs and reconciliation queue items.

### Removed

- Dropped the database tables and column retired in `4.11.0` (`stock_levels`, `label_preferences`, `warranty_lookups`, `locations.is_stockroom`).

## 4.11.0 (30 December 2026)

Upgrade from 4.10.0 at `0007`. Core schema advances to `0008` (adding multi-connector `integration_id` scoping on security and software posture tables and dropping the Core tables retired in `4.10.0`). No new environment setting or connector permission is required.

### New

- Added **Organisation and Microsoft 365 tenants** management directly inside **Settings, People and sign-in, Sign-in** (`/admin/sign-in`) with admin consent callback `/admin/sso/consented`, allowing one Assizio instance to rename its organisation and accept sign-ins from multiple Microsoft 365 tenants.
- Added read-only **Historical stock-take counts** (`/reports/historical-counts`) preserving past stock-take audit records and a **Clear missing mark** action on affected assets.
- Added multi-connector `integration_id` scoping and partial unique indexes (`0008`) on device security and software posture tables so multiple instances of the same connector coexist cleanly without overwriting or marking each other stale.

### Changed

- Preserved short asset links (`/a/{tag}` and owner confirmation) in standalone routes after retiring QR label printing and active stock-takes.
- Hardened multi-connector aggregation across device security summaries, software posture links, asset merges, governance signals, and per-connection missing-device lists.

### Security

- Enforced strict company, access-scope, role, and CSRF checks on historical stock-take views, missing-mark clearing, organisation renaming, and Microsoft 365 tenant management, with GUID validation and output escaping on `/admin/sso/consented`.

### Removed

- Retired active stock-takes, stockrooms (`/stock`, `/stock-takes*`), QR label printing (`/labels*`), and Lenovo warranty lookup (`/admin/warranty*`, `warranty-lookup` CLI).
- Dropped the Core support and telemetry database tables retired in `4.10.0` (`problem_report_replies`, `feature_request_supporters`, `problem_reports`, `support_operators`, `telemetry_warnings`, `telemetry_daily`, `telemetry_errors`, `telemetry_events`).

## 4.10.0 (30 December 2026)

Upgrade from 4.9.0 at 0007. No new Core schema migration or connector permission is required (retired tables remain unread until `4.11.0`). Optional settings `SUPPORT_URL` (HTTPS only) and `SUPPORT_EMAIL` configure private support links under **Help and guidance** and failed-job alert emails.

### New

- Added a **Support and feedback** section on the Help index (`/help#part-support`) linking to public GitHub Issues bug and feature forms plus optional operator-configured private support links (`SUPPORT_URL` and `SUPPORT_EMAIL`).

### Changed

- Simplified **Settings, Backups** (`/admin/backups`) and renamed the administrator backup guide to `/help/backups`.
- Routed scheduled job failure notifications to validated `SUPPORT_EMAIL` when mail is configured, and added stale rate-limit pruning to `notifications-housekeeping`.

### Security

- Enforced strict `https://` URL validation (rejecting non-HTTPS schemes, credentials, control characters, whitespace, and invalid ports) and strict plain-email validation (rejecting `mailto:` query or header injection characters) on external support links.

### Removed

- Removed the in-app support console, problem-report and feature-request forms (`/support*`, `/report`, `/my-reports`, `/feature-requests`, `/admin/problem-reports`), and related CLI commands (`support-operator`, `problem-reports-send`).
- Removed all in-app usage telemetry, request telemetry middleware, the feature catalogue, early-warning rules, `/admin/telemetry*`, and `telemetry-*` CLI commands.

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
