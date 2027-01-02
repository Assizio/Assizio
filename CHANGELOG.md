# Assizio Core Changelog

All notable changes to **Assizio Core** are listed below, newest first. Upgrading is automatic: back up your database, then use the opt-in host upgrade tool or update your container image tag with Docker Compose.

## 5.1.0 (2 January 2027)

Assizio Core now ships as pre-built, Cosign-signed container images with standalone release files, corporate proxy support, and an administrator-only Updates page with optional one-click upgrades.

### New

- **Pre-built signed images and no-clone setup.** Pull Cosign-signed `linux/amd64` Assizio Core images from GitHub Container Registry alongside standalone signed release files (`compose.yaml`, `env.example`, `assizio-upgrade`, and `CHECKSUMS.txt`), and generate a hardened `.env` file directly from the container without cloning the repository.
- **Administrator-only Updates page and opt-in host upgrade tool.** Built-in administrators can review available versions and plain-English release summaries under **Settings → System → Updates**, opt in to daily static release checks (off by default with zero outbound traffic), and optionally install the host-side `assizio-upgrade` agent to trigger verified one-click upgrades with automatic backups.
- **Corporate proxy and custom certificate support.** Forward `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, and `SSL_CERT_FILE` cleanly into the application and worker containers without affecting internal health checks or clearing the default certificate store when unset.

### Changed

- **Unified commercial comparison and cleaner Core navigation.** **Editions** now compares Assizio Core against the single unified Assizio Intelligence edition, pure-Core navigation uses the plain **Reports** label, and the First-Discovery Report measures all five Core readiness metrics cleanly without commercial protection-gap warnings.

### Security

- Update indicators and controls are strictly limited to unrestricted built-in administrators and hidden from all other roles and tag-limited accounts.
- The optional host-side upgrade tool runs strictly on the Docker host (never mounting the Docker socket inside application containers), enforces monotonic version upgrades, verifies Cosign digest signatures against host-pinned release identities, and takes a verified PostgreSQL backup before changing configuration or restarting containers.

## 5.0.0 (1 January 2027)

When two names refer to the same installed software, you can now bring them together and keep the original evidence. You can also follow a request through to closure and record a failed ticket update.

### New

- **See the impact before you save.** With unrestricted permission to edit assets and suppliers, you can preview how many devices a correction affects, then group duplicate titles or publishers for installed software.
- **Keep the original evidence.** Review affected approvals again, or undo a correction if two records turn out to describe different products.

### Changed

- Senders can receive a notice once a request has been sent to everyone on the list and again when a colleague closes it.
- Record why a ticket update failed while keeping the last working ticket link and reference.

### Fixed

- An incomplete Intune app import preserves earlier software links.
- Personal data exports and erasure distinguish similar email addresses and preserve another reviewer’s history.

### Security

- Rebuild the application and worker to include [two Pango security fixes](https://github.com/Assizio/Assizio/blob/v5.0.0/THIRD-PARTY-NOTICES.md#pango). Restarting an old image leaves its libraries unchanged.
- Notification preferences and delivery follow the recipient’s access to each area of the register.

Back up your database and rebuild the application and workers together. Existing API write permissions remain limited to assets. Help explains the available settings and links to related tasks.

## 4.24.0 (31 December 2026)

Core now checks access when showing and sending application alerts. This update also prepares the register to explain how a risk score was calculated.

### New

- The register can combine risk factors into a score from 0 to 100 and show how much each factor contributed.
- The risk breakdown supports light and dark themes, compact layouts and phones. The details are available with JavaScript turned off.

### Security

- Application alerts respect the areas and records each recipient can see.
- An incomplete import can no longer clear a finding about an application in the Governance Inbox.

## 4.23.0 (31 December 2026)

A stronger, more reliable REST API for connecting Assizio Core with your scripts, reporting tools, and external workflows.

### New

- **Signed cursor pagination:** Step reliably through large lists of assets, contracts, people, and Governance Inbox findings without skipped or duplicated records when items change mid-sync.
- **People API:** Read directory people and individual person records programmatically with department, active status, and leaver filters, respecting your role permissions.
- **Governance Inbox API:** Query open and resolved findings programmatically with severity, status, and rule filters while respecting access tags and role limits.

### Security

- Bound pagination cursors cryptographically to the signed-in caller, organisation, endpoint, and filter set so replayed or tampered cursors are rejected cleanly.
- Enforced strict single-value parameter checks across API endpoints to prevent ambiguous or conflicting filter queries.

## 4.22.0 (31 December 2026)

Stronger post-sync verification hooks, clearer offboarding notifications, and cleaner styling across Core's register and Action Hub.

### Changed

- Extended routine connector sync hooks so optional identity and offboarding checks can verify access revocation immediately after clean Microsoft Intune and Microsoft 365 licence syncs complete.
- Added dedicated notification descriptions for offboarding handover declines and ticket-vs-sync discrepancies.
- Added print-friendly audit layout and risk-banner styles for accessible light, dark, and printed views.

### Security

- Added signed-in access rules for personal offboarding handover confirmations in **My items** and tightened multi-organisation audit log scoping.

## 4.21.1 (31 December 2026)

A documentation and release-notes refresh to keep Assizio Core easy to evaluate, adopt, and upgrade.

### Changed

- Rewrote the public changelog in plain, readable language focused on user-facing features, fixes, and security improvements.
- Updated the public README feature overviews to highlight Guided Setup Mode, the First-Discovery Report, the Reconciliation workspace, the CSV import wizard, Personal Views, the unified Governance Inbox, and pre-installation Software Catalogue decisions.
- Updated GitHub Release notes to automatically include every unreleased Core version since the previous published release so upgraders always see the full picture in one place.

## 4.21.0 (31 December 2026)

Onboard your estate with confidence: walk through a guided seven-stage rollout, triage Day-1 findings selectively, preview who will be emailed before going live, and measure progress with the new First-Discovery Report.

### New

- **Guided Setup Mode:** A seven-stage, skippable onboarding checklist under **Settings → Register set-up → Setup mode** covering connecting sources, reviewing initial discovery, comparing coverage, reconciling duplicates, assigning owners, triaging Day-1 findings, and going live — complete with live readiness counts and a one-click initial confirmation grace action.
- **Selective Day-1 finding triage:** Review initial findings grouped by rule instead of dismissing everything at once. Critical and high findings stay highlighted by default, and every group can be flagged for investigation, assigned to an authorised team, deferred to a future date, or accepted with a recorded justification.
- **Go-Live notification preview:** See the exact notification channels and recipients that will activate before you leave Setup Mode, preventing surprise emails on Day 1.
- **First-Discovery Report:** Get an instant executive summary of unique devices, protection gaps, suspected duplicates, missing owners, leaver-owned applications, and expiring credentials — clearly distinguishing confirmed zeroes from incomplete collection, with baseline snapshots to track improvement since onboarding.

### Changed

- Entering and exiting Setup Mode automatically captures onboarding and go-live First-Discovery snapshots for before-and-after reporting.
- Snoozed findings with a future review date are excluded from open Day-1 finding counts so deferred work stays out of the way until it is due.

### Security

- Enforced administrator-only access and request verification on Setup Mode triage and baseline snapshot actions, respected tag-based access limits on the First-Discovery Report, and included setup and triage records in built-in GDPR personal data export and erasure.

## 4.20.0 (31 December 2026)

Polished **My items** for richer approval workflows and broadened read-only catalogue access for service accounts.

### Changed

- Enhanced **My items** action cards with structured before-and-after comparison pills, status badges, inline stale-record warnings, and clearly styled destructive actions.
- Allowed organisation-assigned service accounts with read permission to query software catalogue summaries.
- Updated built-in help documentation to reflect current assistant capabilities.

### Security

- Hardened access control on personal action-proposal routes for signed-in users.

## 4.19.0 (31 December 2026)

Sharper accessibility styling and tighter permission boundaries across governance and administration.

### Changed

- Refined Governance Inbox finding visibility so access rules apply consistently across every type of finding.
- Added high-contrast radio-card and summary-heading styles meeting WCAG 2.2 AA accessibility standards.

### Security

- Tightened built-in administrator access checks on connector and worker management pages.

## 4.18.0 (31 December 2026)

Save and manage your own custom list views, and enjoy faster, more consistent filtering across your entire register.

### New

- **Personal Views management:** Create, rename, customise columns and filters, set or clear your default view, reset columns, and delete views from a calm Views menu, an in-place Manage Views sheet, or a full no-JavaScript management page. Personal Saved Filters on the asset list can now also be renamed.
- **Unified register query engine:** Faster, consistent querying across assets, business applications, suppliers, contracts, people, locations, teams, licences, and all custom field types.

### Changed

- Unified blank and empty-value filtering across asset lists, exports, and queries so empty values, blank whitespace, and unticked checkboxes behave consistently everywhere.

### Fixed

- Fixed unticked custom checkbox filters missing assets where the field had never been set, and fixed empty/non-empty and merged-person filters on the asset list.
- Improved query timeout handling so long-running lookups stay reliable.

### Security

- Enforced role permissions, field-level visibility, and tag-based access limits consistently across the unified query engine.

## 4.17.0 (31 December 2026)

One unified **Governance Inbox** for every operational and risk finding, with a new split-pane triage layout, authorised owner assignment, and on-demand rechecks.

### New

- **Unified Governance Inbox:** Leaver alerts, expiring warranties, unseen devices, end-of-support software, lifecycle reminders, and compound risks now live together as trackable cases with ownership, case history, snooze, dismiss, reopen, and resolution.
- **Compact triage & Detailed list layouts:** Switch between a full-width list and a fast queue-and-inspector layout in the Governance Inbox — working smoothly with or without JavaScript.
- **Authorised Owner Picker:** Assign any finding to yourself or another active user who has permission to view and act on that record, or unassign it cleanly.
- **On-demand Recheck now & daily evaluation:** Recheck individual findings inline after fixing an issue, refresh all findings on demand, or let the daily background schedule keep cases up to date — with built-in safeguards when a connector sync is incomplete or stale.

### Changed

- Unified Home, Asset Detail, and the Asset List Health column so every screen reflects the same live Governance Inbox cases.
- Aligned Setup Mode readiness counts with the unified Governance Inbox.

### Fixed

- Fixed duplicate revision counting during Setup Mode baselining.
- Removed the obsolete company filter picker from the Governance Inbox.

### Security

- Enforced person-privacy restrictions on case owner display and assignment, withheld out-of-scope related records for tag-limited users across Home and Asset Detail, and restricted whole-register finding refreshes to unrestricted editors.

### Removed

- Retired the legacy standalone suggestion dismissal controls in favour of unified Governance Inbox case actions.

## 4.16.0 (31 December 2026)

More accurate multi-tool security signals and cleaner governance guidance.

### Changed

- Unified governance signals, inbox drift checks, expected-only sightings, and asset-list gap filters so every view evaluates protection coverage consistently.
- Updated connector help pages and role descriptions to remove references to retired alert lists.

### Fixed

- Fixed multi-tool security evaluation so exempting one security tool never hides an unexempted gap on another active tool.
- Improved asset-list gap filtering accuracy for retired devices and historical dates.

## 4.15.0 (31 December 2026)

Approve or deny software before it is ever installed, with a complete decision audit trail directly inside the **Software Catalogue**.

### New

- **Pre-installation Software Catalogue decisions:** Approve or deny software ahead of deployment with conditions, next review dates, personal data and AI assessments, reference links, suppliers, and linked business applications — backed by an immutable **Decision and review history** on every product page.
- **Automatic convergence:** Pre-installation decisions automatically link up with discovered installations as soon as connectors detect the software on your estate.
- **Cleaner software discovery:** Consolidated connector software discovery onto dedicated software sightings and device rollups so manual ISO 27002 software records stay separate and uncluttered.

### Security

- Enforced whole-register edit permissions, HTTPS-only reference links, active-owner checks, and full GDPR personal data export and erasure across software decisions and review history.

### Removed

- Retired the separate **Software requests** section in favour of the unified **Software Catalogue**; all existing requests and review histories carry over automatically on upgrade.

## 4.14.0 (31 December 2026)

Edit asset notes and business details freely without ever accidentally locking technical fields against future connector updates.

### New

- **Smart untouched-field tracking:** Editing unrelated asset details (such as notes or cost) no longer prevents connectors from updating technical fields like OS version, IP addresses, serial number, hostname, manufacturer, model, or assigned user.
- **Release manual override:** Explicitly hand any manually pinned technical field back to connected tools with a single audited action on the asset page.
- **Field conflict review:** Filter and inspect field conflicts directly inside the **Reconciliation** workspace.

### Fixed

- Protected manually entered values and intentionally cleared fields on manual assets from being silently overwritten during connector syncs until explicitly released.

## 4.13.0 (31 December 2026)

Keep your register duplicate-free as machines are renamed, rebuilt, or synced across multiple tools with the new **Reconciliation** workspace.

### New

- **Stronger cross-tool matching:** Expanded device matching using hardware, cloud, and security agent identifiers so renamed machines stay linked to one record while cloned machines stay cleanly separated.
- **Reconciliation workspace:** Triage ambiguous matches and identifier conflicts from spreadsheet imports and connectors in one dedicated workspace under **Governance**, merge duplicates cleanly, and review full decision history.
- **Do Not Merge protection:** Permanently mark distinct devices that share an identifier so neither automated syncs nor manual merges can combine them by mistake.
- **Reconciliation decision history:** Every merge, separation, deferral, and link fix is recorded in its own immutable audit trail separate from asset notes.

### Security

- Enforced whole-register edit permissions and request verification across the Reconciliation workspace, and included reconciliation decisions and Do Not Merge rules in GDPR personal data export and erasure with bystander-safe redaction.

## 4.12.0 (30 December 2026)

Import up to 100,000 spreadsheet rows cleanly without creating duplicates, and sync multiple connectors in parallel without waiting in line.

### New

- **Duplicate-free CSV asset import wizard:** Re-importing a spreadsheet or combining spreadsheets with live connectors now matches cleanly by asset tag, serial number, and hostname so records converge instead of duplicating.
- **Remembered column mapping & optional auto-create:** Map your spreadsheet columns interactively once (Assizio remembers each header layout) and optionally auto-create missing Suppliers and Locations with full audit logging.
- **Possible-duplicate queueing:** Uncertain matches and hostname-vs-serial conflicts are queued safely for human review rather than silently creating duplicates.
- **Background imports up to 100,000 rows:** Large CSV uploads (up to 50 MB / 100,000 rows) run in the background with a live progress view and automatic upload cleanup once finished or expired.
- **Faster syncs and imports:** Eliminated full-register preloads during connector syncs and spreadsheet imports for much faster performance on large estates.

### Changed

- Multiple connectors now sync concurrently without blocking each other.
- Added automatic cleanup of expired and orphaned CSV import uploads to routine housekeeping.

### Security

- Re-verified caller permissions, active account status, and tag-based access limits inside background import jobs, enforced file size and decompression safety limits, and added GDPR export and erasure coverage for import and reconciliation records.

## 4.11.0 (30 December 2026)

Connect multiple Microsoft 365 tenants to one Assizio instance, run multiple instances of the same connector side by side, and view historical stock-take records cleanly.

### New

- **Multi-tenant Microsoft 365 sign-in & organisation settings:** Rename your organisation and connect multiple Microsoft 365 tenants directly under **Settings → People and access → Sign-in**.
- **Historical stock-take counts:** Review past stock-take audit records in a clean read-only report and clear missing marks directly on affected assets.
- **Side-by-side multi-connector support:** Run multiple instances of the same connector cleanly without one instance overwriting or marking another instance stale.

### Changed

- Preserved short asset links and owner confirmation links after retiring active stock-takes and QR label printing.
- Improved accuracy when aggregating security summaries, software posture, and missing-device lists across multiple connections.

### Security

- Tightened role, access-scope, and input validation checks on historical stock-take views, organisation renaming, and Microsoft 365 tenant consent callbacks.

### Removed

- Retired active stock-takes, stockrooms, QR label printing, and Lenovo warranty lookup to keep Assizio focused on live, automated asset intelligence.

## 4.10.0 (30 December 2026)

Zero in-app telemetry, cleaner backups, and straightforward support links pointing where your team actually works.

Optional settings `SUPPORT_URL` (HTTPS only) and `SUPPORT_EMAIL` configure private support links under **Help and guidance** and receive scheduled-job failure alerts.

### New

- **Support and feedback links:** Added a **Support and feedback** section on the Help page linking to GitHub Issues for public bug reports and feature ideas, plus optional links to your own internal support portal or email.

### Changed

- Simplified **Settings → Backups** and improved the administrator backup guide.
- Routed scheduled-job failure alerts to your configured `SUPPORT_EMAIL` when email is enabled, and added routine cleanup for expired sign-in rate-limit records.

### Security

- Enforced strict HTTPS-only URL validation and plain email address validation on configured support links.

### Removed

- Removed all in-app usage telemetry so Assizio Core collects zero usage analytics.
- Removed the built-in support ticket console, problem-report forms, and feature-request tracker in favour of GitHub Issues and your own support desk.

## 4.9.0 (30 December 2026)

A redesigned **My items** Action Hub puts every personal task — confirmations, deliveries, loans, and recent activity — in one calm place.

### New

- **My items Action Hub:** Evolved **My items** into a tabbed workspace (**All**, **Needs action**, **My assets & loans**, and **Recent activity**) showing pending owner confirmations, in-transit deliveries, active loans, and recent history — working fully without JavaScript.

### Changed

- Added an **Open asset record** shortcut to the asset list context menu.

### Fixed

- Improved clean rollback behaviour during administrative resets and maintenance.

### Security

- Scoped **Recent activity** strictly to the signed-in user's own confirmations, received deliveries, and permitted assets, and hardened internal action links against unsafe redirects.

## 4.8.0 (30 December 2026)

Richer Microsoft Entra ID discovery with automatic graceful fallback for any Microsoft 365 licensing tier.

### Changed

- Expanded the Microsoft Entra ID connector to optionally read app registrations, service principal sign-in activity, privileged role eligibility, and role-assignable security groups — degrading gracefully on lower licence tiers and stripping credential secrets at the connector boundary.
- Improved dynamic startup loading so Assizio Core stays clean and self-contained.

## 4.7.0 (30 December 2026)

Recover easily from mistaken in-transit asset moves, enjoy stronger single-sign-on safety, and manage forms smoothly even without JavaScript.

### New

- **In-transit asset move recovery:** Cancel an in-transit move (restoring the asset's previous lifecycle stage with an audit entry) or adjust the receiving location or person when confirming delivery — including without JavaScript.
- **No-JS category field loading:** Load category-specific fields, custom fields, and subtype suggestions on asset forms without requiring JavaScript.

### Changed

- Documented Assizio's single-organisation deployment model (supporting multiple Microsoft 365 tenants per organisation; run separate instances for separate organisations).
- Added clear PostgreSQL 17 to 18 upgrade guidance to the Deployment Guide.

### Fixed

- Fixed dashboard editing failing when a dashboard included a pinned saved-view tile.
- Preserved manually assigned asset owners across subsequent connector syncs.
- Fixed currency parsing so malformed comma-decimal inputs are rejected instead of misread.
- Improved keyboard focus contrast and mobile scroll spacing when the floating bulk-action bar is open.

### Security

- Hardened single-sign-on email linking to fail closed when multiple Microsoft Entra tenants are configured or tenant identity conflicts with an existing user link.
- Stopped logging unrecognised email addresses typed during failed sign-in attempts.
- Strengthened tamper-evident audit log verification across GDPR erasure events and prevented editing or linking erased people.

## 4.6.0 (30 December 2026)

Cleaner filtered bulk actions and clearer messaging when working with filtered asset lists.

### Changed

- Improved the asset list query popover and empty-state messaging when viewing filtered asset lists.

### Fixed

- Hardened **Select all matching** bulk actions so filtered list views only act on records matching the active filter.

## 4.5.0 (29 December 2026)

Launch calmly with **Setup Mode**, a configurable Day-1 confirmation grace period, and honest **Three-Valued Evidence States** that never mistake a missed scan for a clean bill of health.

### New

- **Setup Mode:** Pause weekly suggestion emails and digests while you connect data sources, assign owners, and build your baseline — with a calm status banner for administrators and a Go-Live readiness checklist.
- **Initial confirmation grace window:** Configure a grace window (default 30 days, adjustable from 0 to 365 days under **Settings → Owner confirmation**) so newly owned assets do not immediately show as overdue on Day 1.
- **Three-Valued Evidence States:** Clearly distinguish **Measured**, **Confirmed zero**, and **Incomplete / stale / missing** security observations with last-measured timestamps, and protect open findings from closing automatically when a sync fails or a device is missing from a partial export.

### Changed

- Preserved prior dated security measurements whenever a device is absent from a sparse export or a security sync fails.
- Tracked each connector's first completed sync so brand-new connections are never flagged before their initial import finishes.

### Fixed

- Stopped missing devices or incomplete security syncs from overwriting previous measurements with zeroes or marking devices as healthy.

## 4.4.0 (29 December 2026)

Richer Microsoft Intune device posture details and cleaner badge alignment.

### Changed

- Enriched Microsoft Intune device imports with directory join type, jailbroken status, enrolment type, and operating system edition details.

### Fixed

- Fixed icon alignment, spacing, and typography inside inline tooltip badges on directory and posture views.

## 4.3.0 (29 December 2026)

A visual product tour, clearer edition transparency, and live-verified Microsoft 365 connector guidance.

### New

- **Editions and add-ons overview:** Added a calm overview page under Settings and Help explaining what is included free in Assizio Core alongside optional commercial modules.

### Changed

- Overhauled the public README with a visual product tour, architecture diagram, and clearer Core vs Intelligence vs Identity overview.
- Standardised public release notes under canonical **New**, **Changed**, **Fixed**, **Security**, and **Removed** sections.
- Updated the Deployment and Connectors guides with PostgreSQL 18 guidance and live Microsoft 365 Business Premium verification notes.

## 4.2.1 (29 December 2026)

A quick polish release improving the built-in Harbourside demo dataset.

### Fixed

- Linked the fictional Harbourside demo leaver to their demo Microsoft Entra identity so leaver detection works out of the box in `--demo` mode.

## 4.2.0 (29 December 2026)

Faster search and filtering, smarter automatic owner confirmations, and a hardened read-only Docker Compose footprint.

### Changed

- Upgraded flexible asset and register storage for noticeably faster search and filtering across custom fields and attributes.

### Fixed

- Automatic owner confirmations now require both a recent connector sync and recent device activity, and skip assets in repair, pending disposal, or inactive stages.
- Named person owners consistently take precedence over team owners across confirmations, **My items**, search, and notifications.
- Updating an owner confirmation frequency now recalculates review dates only for assets inheriting the schedule, preserving manual overrides.
- Newly created assets with a last-reviewed date now automatically calculate their next review date.
- Hardened CSV people imports against duplicate email collisions and restricted Microsoft Entra leaver alerts strictly to linked identities.
- Stripped accidental leading or trailing whitespace from pasted API keys, tokens, client secrets, and URLs without altering user passwords.
- Placed blank values cleanly at the end of list sorts in both ascending and descending order.

### Security

- Hardened the default Docker Compose deployment with a read-only container root filesystem and isolated temporary storage.
- Added hash-verified dependency locks for development and testing.

## 4.1.1 (27 December 2026)

Initial public release of **Assizio Core** under the Apache 2.0 licence.

### New

- Try Assizio Core in minutes with the fictional Harbourside demo company, or connect your own Microsoft Entra ID people and Microsoft Intune devices right away.
- Manage hardware, software, cloud services, suppliers, contracts, tags, basic Access Reviews, and a tamper-evident hash-chained audit log — free forever under Apache 2.0.

### Fixed

- Docker Compose now tags locally built images with the running release version.
- Pressing Escape dismisses hover tooltips cleanly and keeps them closed while the pointer stays over the label.
