<p align="center">
  <img alt="Assizio: open-core asset and identity intelligence" src="docs/assets/readme-banner.jpg">
</p>

<h1 align="center">Assizio</h1>

<p align="center">
  <strong>Asset and identity intelligence with an open-source core</strong><br>
  Find a device, follow its owner and see what needs attention. Bring hardware, software, people and contracts into a register you can run on your own server.
</p>

<p align="center">
  <a href="https://github.com/Assizio/Assizio/releases"><img alt="Latest release" src="https://img.shields.io/github/v/release/Assizio/Assizio?color=6A48B9&label=release&style=flat-square"></a>
  <a href="LICENSE"><img alt="Core licence: Apache 2.0" src="https://img.shields.io/badge/Core-Apache%202.0-6A48B9?style=flat-square"></a>
  <a href="#try-it-in-a-few-minutes"><img alt="Runs on Docker Engine 28.0.0+" src="https://img.shields.io/badge/Docker%20Engine-28.0.0%2B-2496ED?style=flat-square&logo=docker&logoColor=white"></a>
  <a href="#under-the-bonnet"><img alt="FastAPI and PostgreSQL 18" src="https://img.shields.io/badge/Stack-FastAPI%20%C2%B7%20PostgreSQL%2018-336791?style=flat-square"></a>
  <a href="#frequently-asked-questions"><img alt="Self-hosted and privacy-first" src="https://img.shields.io/badge/Self--Hosted-Zero%20Telemetry-0E8A16?style=flat-square"></a>
</p>

<p align="center">
  <a href="#why-asset-intelligence">Why Assizio</a> &middot;
  <a href="#how-assizio-works">How it works</a> &middot;
  <a href="#product-tour">Product tour</a> &middot;
  <a href="#what-you-get-in-assizio-core">Core features</a> &middot;
  <a href="#try-it-in-a-few-minutes">Quickstart</a> &middot;
  <a href="#core-vs-assizio-intelligence">Editions</a> &middot;
  <a href="#guides">Guides</a>
</p>

## Why asset intelligence?

A colleague leaves on Friday. On Monday, a laptop is still checked out to them, a software renewal is due and nobody is sure who owns the application. Where do you start?

In Assizio Core, open the person’s record, follow the laptop to its check-out history and check the owner of the software contract. Record the return and leave an audit trail for the next review.

| What you need | Where to start in Core |
| --- | --- |
| A reliable inventory | Reconcile Microsoft Intune devices, Entra ID people and spreadsheet imports with the assets you already track. |
| An answer from the owner | Owners confirm assets in **My items**. Track overdue responses in **Owner confirmations**. |
| Evidence for a review | Export asset details and review each asset’s lifecycle history. Prepare the ISO/IEC 27002 inventory and check the tamper-evident audit log. |

[Try a fictional company locally](#try-it-in-a-few-minutes) · [Follow a laptop through the register](docs/HARBOURSIDE.md) · [Compare editions](#core-vs-assizio-intelligence)

> [!NOTE]
> **Assizio Core 5.1.0** is free and open source under Apache 2.0. Pre-built, Cosign-signed `linux/amd64` Core images ship on GitHub Container Registry (`ghcr.io/assizio/assizio-core:5.1.0`) alongside standalone signed release assets (`compose.yaml`, `env.example`, `assizio-upgrade`, `CHECKSUMS.txt`), and building from source with Docker Compose remains supported. **Assizio Intelligence** is the unified commercial edition layered onto Core (delivered as signed container images on Azure Container Registry). For availability and pricing, email `licensing@assizio.com`.

## How Assizio works

```mermaid
flowchart LR
  subgraph Sources["Connected Systems & Imports"]
    C1["Core (Apache 2.0)<br/>Entra ID People · Intune Devices<br/>M365 Licences · CSV & REST API v1"]
    C2["Intelligence (Paid)<br/>Defender · Tenable · Falcon · Jamf · FleetDM<br/>AWS · Azure · Okta · Google Workspace<br/>Entra Directory · Mailboxes · SharePoint · AI agents"]
  end

  subgraph Engine["Assizio Reconciled Register"]
    R["Deduplication & Matching<br/>Lifecycle · Sightings · Custom Fields<br/>Relationship Graph · Audit Log"]
  end

  subgraph Outcomes["Operational & Security Outcomes"]
    O1["IT Operations (Core)<br/>Owner Confirmations · Check-outs<br/>Moves · Repairs · Disposals · Renewals"]
    O2["Asset & Identity Intelligence (Intelligence)<br/>Coverage Matrix · Blast Radius<br/>Exposures · Trends · Access Reviews"]
    O3["Governance & AI (Core + Intelligence)<br/>ISO 27002 inventory · Leavers<br/>REST API · MCP Hub"]
  end

  C1 --> R
  C2 --> R
  R --> O1
  R --> O2
  R --> O3
```

## Product tour

These screenshots show Assizio's built-in Harbourside demo dataset. Features marked *Intelligence* belong to the paid Assizio Intelligence edition. Assizio Core includes the complete register, lifecycle, compliance and Core connector workflows, free under Apache 2.0.

### 1. Home overview *(Core + module highlights)*

Home puts overdue warranties, reviews and renewals in one prioritised queue, next to category breakdowns and live connector health.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/home-dark.webp">
  <img alt="Assizio Home overview showing needs attention queue, renewals, category breakdown and live data sources" src="docs/assets/screenshots/home-light.webp">
</picture>

### 2. Asset record, lifecycle and sightings *(Core + Intelligence sightings and security)*

Open any laptop, server, software title or cloud resource to see its lifecycle timeline, ownership, custom fields, check-out history and any Entra leaver warning. Intelligence adds sightings from your other tools, vulnerability summaries and end-of-support software.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/laptop-dark.webp">
  <img alt="Laptop record showing lifecycle timeline, tool sightings, ownership details and a leaver warning" src="docs/assets/screenshots/laptop-light.webp">
</picture>

### 3. Inventory differences and coverage gaps *(Intelligence)*

Compare what Defender, Intune, Tenable, vCenter and Azure each see in a single heat-map matrix. Click any count to open the matching asset list, or export it to CSV.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/inventory-differences-dark.webp">
  <img alt="Inventory differences coverage matrix comparing Defender, Intune, Tenable, vCenter and Azure" src="docs/assets/screenshots/inventory-differences-light.webp">
</picture>

### 4. Explorer and blast-radius simulation *(Intelligence)*

Map upstream and downstream dependencies across servers, applications, teams, contracts and stores of personal data. **Simulate Blast Radius** on any record counts the critical apps, personal-data assets and teams affected, and the contract value at risk.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/blast-radius-dark.webp">
  <img alt="Interactive Explorer graph simulating blast radius for WMS-APP-01 showing impacted apps, PII assets, teams and contract value" src="docs/assets/screenshots/blast-radius-light.webp">
</picture>

### 5. Compound risk and governance suggestions *(Core governance + Intelligence signals)*

Suggestions groups related findings into cases you can act on. Examples include a personal-data server with critical vulnerabilities and end-of-support software, coverage drift, a certificate about to expire on a critical path, or a leaver who still has access.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/connected-risks-dark.webp">
  <img alt="Suggestions governance inbox highlighting compound risks and actionable cases" src="docs/assets/screenshots/connected-risks-light.webp">
</picture>

### 6. Identities, apps and AI agents *(Intelligence)*

Human accounts, enterprise apps, AI agents, service accounts and privileged directory roles share one filterable workspace, which shows what drives each risk, who owns the identity and whether it is dormant.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/identities-dark.webp">
  <img alt="Unified Microsoft 365 and Identity workspace showing KPI risk strip, human accounts, enterprise apps and AI agents" src="docs/assets/screenshots/identities-light.webp">
</picture>

## What you get in Assizio Core

Assizio Core is a self-hosted register of IT assets, applications and contracts under Apache 2.0. It needs no licence key, has no user limit and never expires.

| Area | Included free in Assizio Core |
| --- | --- |
| Register & discovery | Hardware, software, cloud services, suppliers, contracts, renewals, locations, people and teams, with custom categories, custom fields, classification levels, Personal Views, and basic tag management. |
| Guided onboarding & reconciliation | Seven-stage Guided Setup Mode, Go-Live notification preview, First-Discovery Report with baseline snapshots, Reconciliation workspace with Do Not Merge protection, and a duplicate-free CSV import wizard supporting up to 100,000 rows. |
| Asset lifecycle | **My items** Action Hub, owner confirmations, laptop check-outs and loan agreements, in-transit asset moves and recovery, repair tracking, and WEEE disposal batches with evidence. |
| Governance & compliance | Unified Governance Inbox (with Compact triage and Three-Valued Evidence States), pre-installation Software Catalogue decisions, ISO/IEC 27002:2022 control mapping and printable Annex A 5.9 register, tamper-evident hash-chained audit log, basic Access Reviews, and built-in GDPR personal data export and erasure. |
| Sign-in & access control | Local passwords with authenticator-app TOTP MFA and recovery codes, single or multi-tenant Microsoft Entra ID SSO, and Viewer, Editor, Admin and Staff (*My items*) roles. |
| Connectors & automation | Microsoft Entra ID people import, Microsoft Intune managed devices, basic Microsoft 365 licences, CSV import and export, REST API v1, global search (`Ctrl+K`), email notifications and service desk hand-off. |
| Hardened operations | Fast PostgreSQL 18 search and filtering, read-only container root filesystems, hash-verified dependency locks, zero telemetry, and automatic database migrations on startup. |

## Try it in a few minutes

You'll need Linux with Docker Engine 28.0.0 or later and the Docker Compose plugin. Download the standalone signed `compose.yaml` from the [v5.1.0 release](https://github.com/Assizio/Assizio/releases/tag/v5.1.0) into an empty folder, generate `.env` from the signed image, and start the stack (no Git clone or local build required):

```bash
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" ghcr.io/assizio/assizio-core:5.1.0 \
  python -m app.cli init-env --output /work/.env --admin-email admin@example.org --plain-http --demo
docker compose up -d --wait
```

When it finishes, open `http://127.0.0.1:8000/` and sign in with the generated admin password printed once to your terminal (or stored in `.env`).

Assizio Core opens with the fictional [Harbourside demo](docs/HARBOURSIDE.md) company already loaded, so you can try assets, lifecycle flows and ISO 27002 reporting straight away. Everything you see in `--demo` runs in free Core.

> [!WARNING]
> `--plain-http` and `--demo` are for local evaluation only. Do not use either flag with production data.

### Use it for real

From the standalone release folder (omit `--plain-http` and `--demo`):

```bash
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" ghcr.io/assizio/assizio-core:5.1.0 \
  python -m app.cli init-env --output /work/.env --admin-email you@yourcompany.com
docker compose up -d --wait
```

Prefer to build from source? Clone `v5.1.0` and run `./install.sh --admin-email you@yourcompany.com`.

Assizio listens on `127.0.0.1:8000`, ready for a reverse proxy (Caddy, nginx, or Traefik) to terminate HTTPS:

1. Point your reverse proxy at `http://127.0.0.1:8000`.
2. Sign in and change the bootstrap admin password.
3. Delete `BOOTSTRAP_ADMIN_PASSWORD` from `.env` and run `docker compose up -d`.
4. Back up `.env` securely. It holds your database credentials and encryption key.

The [Deployment Guide](docs/DEPLOY.md) covers reverse proxy headers, corporate `HTTPS_PROXY`/`SSL_CERT_FILE` settings, opt-in update checks (`UPDATE_CHECK`), backups and bringing your own PostgreSQL server.

### Upgrading Assizio Core

Choose the path that fits your server:

1. **One-click upgrades from `/admin/updates` (recommended):** Install the opt-in [host-side upgrade agent](deploy/upgrade-agent/README.md) once on your Docker host (`sudo ./assizio-upgrade install-agent --dir /opt/assizio`). Built-in administrators then trigger verified upgrades directly from **Settings → System → Updates** — the host agent verifies the Cosign signature, takes a PostgreSQL backup, updates `.env`, restarts containers and confirms `/readyz` without ever mounting `docker.sock` inside the app container.
2. **Single-command verified upgrade (no timer):** Run `sudo ./assizio-upgrade --dir /opt/assizio --to <version>` on your Docker host, or update `ASSIZIO_TAG=<version>` in `.env` after taking a backup and run `docker compose pull && docker compose up -d --no-build --wait`.
3. **Source checkout:** Back up your database, run `git fetch --tags origin && git checkout v5.1.0`, then `docker compose up -d --build --wait`.

Your data and `.env` stay as they are, and updates apply automatically on startup. Every version is listed under [Releases](https://github.com/Assizio/Assizio/releases).

## Core vs Assizio Intelligence

Core is free under Apache 2.0. **Assizio Intelligence** is the unified commercial edition layered onto the same register. Check your installed version and licence for availability.

| Capability | Core (Apache 2.0) | Intelligence (Paid) |
| --- | :---: | :---: |
| Hardware, software, cloud, suppliers, contracts, locations, people, custom fields & Personal Views | ✓ | ✓ |
| Guided Setup Mode, First-Discovery Report, Reconciliation workspace & 100k-row CSV import wizard | ✓ | ✓ |
| Unified Governance Inbox, Software Catalogue decisions & My items Action Hub | ✓ | ✓ |
| Password + TOTP MFA (authenticator app & recovery codes) and Microsoft Entra ID SSO (multi-tenant) | ✓ | ✓ |
| Viewer, Editor, Admin, and Staff (*My items*) roles | ✓ | ✓ |
| Owner confirmations, check-outs, moves & recovery, repairs & WEEE disposals | ✓ | ✓ |
| ISO/IEC 27002:2022 control mapping, printable Annex A 5.9 register, GDPR export/erasure, CSV & REST API v1 | ✓ | ✓ |
| Tamper-evident hash-chained audit log, basic Access Reviews & basic tag management | ✓ | ✓ |
| Entra ID people import, Microsoft Intune & basic M365 licences | ✓ | ✓ |
| Defender, Tenable, vCenter, ConfigMgr, Azure, Snow, Freshservice & On-Site Collector | | ✓ |
| AWS EC2 and optional IAM evidence, Okta, Google Workspace, Jamf Pro, FleetDM and CrowdStrike Falcon | | ✓ |
| Exposures, individual Tenable and optional Defender vulnerability findings, exceptions and follow-up | | ✓ |
| Business services, interactive Explorer blast-radius map, observed connections & software sources | | ✓ |
| Inventory differences matrix, ISO 27001 audit pack, coverage & staleness alerts, report builder & trends | | ✓ |
| Custom roles, tag-based access restrictions, service accounts & AI/MCP Hub | | ✓ |
| Entra ID directory, enterprise apps, service accounts & AI agent governance workspace | | ✓ |
| Recurring certification campaigns, reviewer decisions and follow-up verification | | ✓ |
| Exchange Online mailbox delegation, SharePoint sites & tracked Leavers offboarding | | ✓ |
| Per-person access blast-radius view, dormant admin, risky app & guest privilege checks | | ✓ |

[Compare source permissions and limits](docs/CONNECTORS.md). Read-only imports leave changes to the source system with its administrator.

For commercial licensing, evaluation, or roadmap enquiries, email `licensing@assizio.com`.

## Frequently asked questions

<details>
<summary><strong>Can I unlock Assizio Intelligence with this repository alone?</strong></summary>

No. This public repository contains Assizio Core (Apache 2.0). Assizio Intelligence ships as signed commercial container images (`assizio.azurecr.io/assizio-intelligence`) licensed with an online activation key (`asz_lic_...`) or an air-gapped offline signed token (`ASZLIC1.`). A licence key alone cannot enable commercial features in a Core-only checkout.
</details>

<details>
<summary><strong>Do I need Microsoft 365 to use Assizio?</strong></summary>

No. You can enter records by hand, import spreadsheets or use REST API v1, and sign in with local passwords and authenticator-app MFA. If you do run Microsoft 365, the built-in connectors import people, devices and licences for you.
</details>

<details>
<summary><strong>Does Assizio scan my network?</strong></summary>

No. Assizio connects read-only to the management and security systems you authorise. Core Microsoft 365 connectors (Intune, Entra ID people, M365 licences) are live-verified against Microsoft 365 Business Premium. See [Connectors](docs/CONNECTORS.md) for exact permissions and verification status per source.
</details>

<details>
<summary><strong>What data leaves my server?</strong></summary>

Your register stays in your own PostgreSQL database. Assizio Core defaults to **zero outbound traffic** (`UPDATE_CHECK=false`) and includes no in-app usage telemetry, problem-reporting backend, or vendor phone-home endpoint:
- Microsoft sign-in and imports contact Microsoft Graph only when you configure them. Email notifications use your configured mail service.
- Administrators may optionally enable daily Core update checks in Setup Mode, **Settings → System → Updates**, or via `UPDATE_CHECK=true`. When enabled, Core fetches only the static zero-identifier file `https://releases.assizio.com/core/latest.json` (no cookies, instance IDs, or counts).
</details>

## Guides

| Guide | What's in it |
| --- | --- |
| [Deployment](docs/DEPLOY.md) | Pre-built signed images, `init-env`, reverse proxy, HTTPS, proxies, external PostgreSQL, upgrades and backups |
| [Host-side upgrade agent](deploy/upgrade-agent/README.md) | One-click verified upgrades from `/admin/updates` and single-command host CLI upgrades |
| [Connectors](docs/CONNECTORS.md) | Setup steps, required permissions, and whether each connector was verified live or with synthetic data |
| [REST API v1](docs/API-v1.md) | Endpoints, pagination, filtering and scoped API tokens |
| [Microsoft Entra sign-in](docs/SSO.md) | Configuring Entra ID single sign-on |
| [Authenticator apps](docs/LOCAL-MFA.md) | Local TOTP MFA setup and recovery codes |
| [Harbourside demo](docs/HARBOURSIDE.md) | Guided walkthrough of the fictional demo estate |
| [Changelog](CHANGELOG.md) | Release notes for every Core version |
| [Contributing](CONTRIBUTING.md) | Reporting bugs, suggesting ideas and how contributions are handled |
| [Code of Conduct](CODE_OF_CONDUCT.md) | Community standards |

## Under the bonnet

Assizio Core is built with FastAPI, SQLAlchemy 2, server-rendered Jinja2 and PostgreSQL 18 (`JSONB` with GIN indexes). The front end uses plain JavaScript for progressive enhancement, with no SPA framework.

For local Core tests, use Python 3.13, Node.js and up-to-date WeasyPrint libraries with the [Pango security fixes](THIRD-PARTY-NOTICES.md#pango). The container build includes both fixes. Use a disposable PostgreSQL test server with a login that can create databases. Browser tests also need Playwright and Chromium.

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes --no-deps -r requirements-dev.lock
export TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5433/postgres
.venv/bin/ruff check .
.venv/bin/mypy
.venv/bin/pytest -p no:warnings
```

## Community, bugs and security

- **Bugs and ideas:** [Open an issue](https://github.com/Assizio/Assizio/issues). Feedback from people running IT and security day to day shapes the roadmap.
- **Pull requests:** This repository is a clean, leak-checked mirror of the main development repository, where the full Core and commercial checks run before publication. Opening an issue is usually the fastest way to get a fix in.
- **Security:** Please never report vulnerabilities in public issues. Follow [SECURITY.md](SECURITY.md) or email `security@assizio.com`.

## Licences

Assizio Core is licensed under the [Apache License 2.0](LICENSE). Assizio Intelligence is licensed separately as a single unified commercial edition. Email `licensing@assizio.com`.
