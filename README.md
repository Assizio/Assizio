<p align="center">
  <img alt="Assizio — Open-Core Asset & Identity Intelligence" src="docs/assets/readme-banner.jpg">
</p>

<h1 align="center">Assizio</h1>

<p align="center">
  <strong>Asset &amp; Identity Intelligence with an Open-Source Core</strong><br>
  Reconcile every device, software title, cloud resource, contract, and identity into one live register — then trace dependencies, spot coverage gaps, and keep compliance evidence current.
</p>

<p align="center">
  <a href="https://github.com/Assizio/Assizio/releases"><img alt="Latest release" src="https://img.shields.io/github/v/release/Assizio/Assizio?color=6A48B9&label=release&style=flat-square"></a>
  <a href="LICENSE"><img alt="Core licence: Apache 2.0" src="https://img.shields.io/badge/Core-Apache%202.0-6A48B9?style=flat-square"></a>
  <a href="#try-it-in-a-few-minutes"><img alt="Runs on Docker Engine 28.0.0+" src="https://img.shields.io/badge/Docker%20Engine-28.0.0%2B-2496ED?style=flat-square&logo=docker&logoColor=white"></a>
  <a href="#under-the-bonnet"><img alt="FastAPI and PostgreSQL 18" src="https://img.shields.io/badge/Stack-FastAPI%20%C2%B7%20PostgreSQL%2018-336791?style=flat-square"></a>
  <a href="#frequently-asked-questions"><img alt="Self-hosted and privacy-first" src="https://img.shields.io/badge/Self--Hosted-Zero%20Telemetry%20by%20Default-0E8A16?style=flat-square"></a>
</p>

<p align="center">
  <a href="#why-asset-intelligence">Why Assizio</a> &middot;
  <a href="#how-assizio-works">How It Works</a> &middot;
  <a href="#product-tour">Product Tour</a> &middot;
  <a href="#what-you-get-in-assizio-core">Core Features</a> &middot;
  <a href="#try-it-in-a-few-minutes">Quickstart</a> &middot;
  <a href="#core-vs-intelligence-vs-identity">Editions</a> &middot;
  <a href="#guides">Guides</a>
</p>

---

## Why Asset Intelligence?

Modern IT and security teams don't suffer from a shortage of tools — they suffer from **fragmented truth**. Intune knows your managed laptops, Entra ID knows your accounts, Defender and Tenable know your risks, spreadsheets hold your warranties and contracts, and nobody can answer a simple question in ten seconds:

> *"Which devices are missing endpoint protection, who actually owns them, what business service breaks if this server goes down, and does a recent leaver still hold a laptop or admin role?"*

**Assizio** brings the **Asset Intelligence** discipline to every IT and security team without enterprise bloat or vendor lock-in:

- **One reconciled estate, not another silo.** Pull records automatically from Microsoft Entra ID, Microsoft Intune, and spreadsheets in **Assizio Core** — and expand across security, cloud, virtualisation, and directory tools with **Assizio Intelligence** and **Assizio Identity**.
- **Built for real governance & audit readiness.** Track full hardware and software lifecycles, owner confirmations, equipment loans, WEEE disposal batches, ISO/IEC 27002:2022 control evidence, GDPR person export/erasure, and a tamper-evident hash-chained audit log.
- **Fast, accessible, zero-clutter UX.** Server-rendered Aurora interface with Light & Dark themes, Comfortable & Compact densities, keyboard navigation (`Ctrl+K`), WCAG 2.2 AA accessibility, and strict Content Security Policy.
- **Self-hosted & privacy-first.** Runs on your own server in minutes via Docker Compose with a read-only container filesystem and zero outbound telemetry by default.

> [!NOTE]
> **Assizio Core 4.5.0** is free, open source under **Apache 2.0**, and builds locally from source via Docker Compose (a signed public Core Docker image is planned for a later release). Commercial modules — **Assizio Intelligence** and **Assizio Identity** — are delivered separately. For availability and pricing, email `licensing@assizio.com`.

---

## How Assizio Works

```mermaid
flowchart LR
  subgraph Sources["Connected Systems & Imports"]
    C1["Core (Apache 2.0)<br/>Entra ID People · Intune Devices<br/>M365 Licences · Lenovo Warranty<br/>CSV & REST API v1"]
    C2["Intelligence (Paid)<br/>Defender · Tenable · Azure<br/>vCenter · ConfigMgr · Snow<br/>Freshservice · On-Site Collector"]
    C3["Identity (Paid)<br/>Entra Directory & Apps<br/>Exchange Mailboxes · SharePoint"]
  end

  subgraph Engine["Assizio Reconciled Register"]
    R["Deduplication & Matching<br/>Lifecycle · Sightings · Custom Fields<br/>Relationship Graph · Audit Log"]
  end

  subgraph Outcomes["Operational & Security Outcomes"]
    O1["IT Operations (Core)<br/>Owner Confirmations · Check-outs<br/>Stock-takes · QR Labels · Renewals"]
    O2["Asset Intelligence (Intelligence)<br/>Coverage Matrix · Blast Radius<br/>Compound Risk Cases · Trends"]
    O3["Governance & AI (Core + Paid)<br/>ISO 27001 Register · Access Reviews<br/>Leavers · REST API · MCP Hub"]
  end

  C1 --> R
  C2 --> R
  C3 --> R
  R --> O1
  R --> O2
  R --> O3
```

---

## Product Tour

Every screenshot below comes directly from Assizio's built-in **Harbourside** demo dataset and automatically adapts to your GitHub light or dark theme. Features marked **Intelligence** or **Identity** are part of the paid modules; **Assizio Core** includes the complete register, lifecycle, compliance, and Core connector workflows free under Apache 2.0.

### 1. Command-Centre Home Overview *(Core + Module Highlights)*

Start each day with a calm, prioritised queue: overdue warranties, reviews, renewals, category breakdowns, and live connector health in one glance.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/home-dark.webp">
  <img alt="Assizio Home overview showing needs attention queue, renewals, category breakdown and live data sources" src="docs/assets/screenshots/home-light.webp">
</picture>

### 2. Unified Asset Record, Lifecycle & Sightings *(Core + Intelligence Sightings & Security)*

Open any laptop, server, software title, or cloud resource to inspect its lifecycle timeline, ownership, custom fields, check-out history, and inline Entra leaver warnings in **Core** — enriched with multi-tool sightings, vulnerability summaries, and end-of-support software posture from **Intelligence**.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/laptop-dark.webp">
  <img alt="Laptop record showing lifecycle timeline, tool sightings, ownership details and a leaver warning" src="docs/assets/screenshots/laptop-light.webp">
</picture>

### 3. Cross-Tool Inventory Differences & Coverage Gaps *(Intelligence)*

Compare what every connected tool sees — Defender vs Intune vs Tenable vs vCenter vs Azure — in a single heat-map matrix. Click any count to open the exact filtered asset list or export to CSV.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/inventory-differences-dark.webp">
  <img alt="Inventory differences coverage matrix comparing Defender, Intune, Tenable, vCenter and Azure" src="docs/assets/screenshots/inventory-differences-light.webp">
</picture>

### 4. Interactive Explorer & Blast-Radius Simulation *(Intelligence)*

Map upstream and downstream dependencies across servers, applications, teams, contracts, and PII stores. Trigger **Simulate Blast Radius** on any record to quantify affected critical apps, exposed PII assets, teams, and contract value at risk.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/blast-radius-dark.webp">
  <img alt="Interactive Explorer graph simulating blast radius for WMS-APP-01 showing impacted apps, PII assets, teams and contract value" src="docs/assets/screenshots/blast-radius-light.webp">
</picture>

### 5. Compound Risk & Governance Suggestions *(Core Governance + Intelligence & Identity Signals)*

Surface actionable cases rather than raw alert noise — spotting compound risks like personal-data servers with critical vulnerabilities and end-of-support software, coverage drift, expiring critical-path certificates, or leavers who still hold access.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/connected-risks-dark.webp">
  <img alt="Suggestions governance inbox highlighting compound risks and actionable cases" src="docs/assets/screenshots/connected-risks-light.webp">
</picture>

### 6. Unified Identity, App & AI Agent Workspace *(Identity)*

Bring human accounts, enterprise apps, AI agents, service accounts, and privileged directory roles into one filterable workspace with instant risk drivers, ownership status, and dormancy indicators.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/identities-dark.webp">
  <img alt="Unified Microsoft 365 and Identity workspace showing KPI risk strip, human accounts, enterprise apps and AI agents" src="docs/assets/screenshots/identities-light.webp">
</picture>

---

## What You Get in Assizio Core

**Assizio Core** is a complete, production-ready IT Asset, Application & Contract Register under **Apache 2.0** — no licence key, no user limits, and no trial expiry:

| Pillar | Included Free in Assizio Core |
| --- | --- |
| **Unified Register** | Hardware, software, cloud services, suppliers, contracts, renewals, locations, people, and teams — with custom categories, custom fields, classification levels, and basic tag management. |
| **Full Asset Lifecycle** | Owner confirmations (*My items*), laptop check-outs & loan agreements, asset moves & delivery receipts, repair tracking, physical stock-takes, WEEE disposal batches with evidence, and printable QR code labels. |
| **Governance & Compliance** | ISO/IEC 27002:2022 control mapping and printable Annex A 5.9 asset register, tamper-evident hash-chained audit log, basic Access Reviews, and built-in GDPR person data export & erasure. |
| **Sign-in & Access Control** | Local passwords with authenticator-app TOTP MFA & recovery codes, Microsoft Entra ID SSO, and Viewer, Editor, Admin, and Staff (*My items*) roles. |
| **Connectors & Automation** | Microsoft Entra ID people import, Microsoft Intune managed devices, basic Microsoft 365 licences, Lenovo warranty lookups, CSV import/export, REST API v1, saved views, global search (`Ctrl+K`), email notifications, and service desk hand-off. |
| **Hardened Operations** | PostgreSQL `JSONB` with GIN indexes, read-only container root filesystems, hash-verified Python dependency locks, and automated database migrations. |

---

## Try it in a few minutes

You'll need Linux with **Docker Engine 28.0.0 or later** and the Docker Compose plugin.

```bash
git clone --branch v4.5.0 https://github.com/assizio/assizio.git
cd assizio
./install.sh --admin-email admin@example.org --plain-http --demo
```

The first run downloads and builds the Core image — a great moment to put the kettle on. When it finishes, it prints your generated admin password once. Copy it, open `http://127.0.0.1:8000/`, and sign in.

You'll land in **Assizio Core** pre-loaded with the fictional [Harbourside demo](docs/HARBOURSIDE.md) company so you can explore assets, lifecycle flows, ISO 27002 reporting, and QR labels immediately. Everything you see in `--demo` runs natively in free Core.

> [!WARNING]
> `--plain-http` and `--demo` are strictly for local evaluation. Do not use either flag for production data.

### Use it for real

```bash
git clone --branch v4.5.0 https://github.com/assizio/assizio.git
cd assizio
./install.sh --admin-email you@yourcompany.com
```

Assizio listens on `127.0.0.1:8000`, ready for a reverse proxy (Caddy, nginx, or Traefik) to terminate HTTPS:

1. Point your reverse proxy at `http://127.0.0.1:8000`.
2. Sign in and change the bootstrap admin password.
3. Delete `BOOTSTRAP_ADMIN_PASSWORD` from `.env` and run `docker compose up -d`.
4. Back up `.env` securely — it holds your database credentials and encryption key.

The [Deployment Guide](docs/DEPLOY.md) covers proxy headers, backups, and bringing your own PostgreSQL server. To configure `.env` manually, copy [env.example](env.example) to `.env`, `chmod 600 .env`, fill in the placeholders, and run `docker compose up -d --build --wait`.

### Upgrading Assizio Core

[Back up your database](docs/DEPLOY.md#backups) first, then switch to the target release tag and rebuild:

```bash
cd assizio
git fetch --tags origin
git checkout v4.5.0   # use the release you want
docker compose up -d --build --wait
```

Your data and `.env` remain untouched, and automated database migrations run on startup. Browse all releases under [Releases](https://github.com/Assizio/Assizio/releases).

---

## Core vs Intelligence vs Identity

Assizio follows an honest open-core model: **Core** is free forever under Apache 2.0, while **Assizio Intelligence** and **Assizio Identity** layer deeper security telemetry, dependency intelligence, and identity governance on top of the exact same register.

| Capability | Core (Apache 2.0) | Intelligence (Paid) | Identity (Paid) |
| --- | :---: | :---: | :---: |
| Hardware, software, cloud, suppliers, contracts, locations, people & custom fields | ✓ | ✓ | ✓ |
| Password + TOTP MFA (authenticator app & recovery codes) and Microsoft Entra ID SSO | ✓ | ✓ | ✓ |
| Viewer, Editor, Admin, and Staff (*My items*) roles | ✓ | ✓ | ✓ |
| Owner confirmations, check-outs, moves, repairs, stock-takes, disposals & QR labels | ✓ | ✓ | ✓ |
| ISO/IEC 27002:2022 control mapping, printable Annex A 5.9 register, GDPR export/erasure, CSV & REST API v1 | ✓ | ✓ | ✓ |
| Tamper-evident hash-chained audit log, basic Access Reviews & basic tag management | ✓ | ✓ | ✓ |
| Entra ID people import, Microsoft Intune, basic M365 licences & Lenovo warranty lookups | ✓ | ✓ | ✓ |
| Defender, Tenable, vCenter, ConfigMgr, Azure, Snow, Freshservice & On-Site Collector | | ✓ | |
| Business services, interactive Explorer blast-radius map, observed connections & software sources | | ✓ | |
| Inventory differences matrix, ISO 27001 audit pack, coverage & staleness alerts, report builder & trends | | ✓ | |
| Multiple companies, custom roles, tag-based access restrictions, service accounts & AI/MCP Hub | | ✓ | |
| Entra ID directory, enterprise apps, service accounts & AI agent governance workspace | | | ✓ |
| Exchange Online mailbox delegation, SharePoint sites & Leavers report | | | ✓ |
| Per-person access blast-radius view, dormant admin, risky app & guest privilege checks | | | ✓ |

For commercial licensing, evaluation, or roadmap enquiries, email `licensing@assizio.com`.

---

## Frequently Asked Questions

<details>
<summary><strong>Can I unlock Intelligence or Identity with this repository alone?</strong></summary>

No. This public repository contains **Assizio Core** (Apache 2.0). Assizio Intelligence and Assizio Identity ship as separate commercial packages with a signed licence — a licence key alone cannot enable them inside a Core-only checkout.
</details>

<details>
<summary><strong>Do I need Microsoft 365 to use Assizio?</strong></summary>

No. You can manage your entire estate manually, import spreadsheets, or automate via REST API v1, and sign in with local passwords plus authenticator-app MFA. If you do run Microsoft 365, Entra ID and Intune connectors automate people, devices, and licences straight out of the box.
</details>

<details>
<summary><strong>Does Assizio scan my network?</strong></summary>

No. Assizio connects read-only to the management and security systems you authorise. Core Microsoft 365 connectors (Intune, Entra ID people, M365 licences) are live-verified against Microsoft 365 Business Premium; see [Connectors](docs/CONNECTORS.md) for exact permissions and verification status per source.
</details>

<details>
<summary><strong>What data leaves my server?</strong></summary>

Your register stays in your own PostgreSQL database. Outbound traffic occurs only for integrations you explicitly configure:
- Microsoft sign-in and imports contact Microsoft Graph; email notifications use your configured mail service.
- If enabled, Lenovo warranty lookups send eligible Lenovo serial numbers to Lenovo using your own client ID.
- In-app problem reports, feature requests, and usage recording are **off by default** on self-hosted Core — nothing leaves your server unless an operator explicitly enables and configures an intake endpoint.
</details>

---

## Guides

| Guide | What's in it |
| --- | --- |
| [Deployment](docs/DEPLOY.md) | Reverse proxy, HTTPS, external PostgreSQL, upgrades, and backups |
| [Connectors](docs/CONNECTORS.md) | Setup steps, required permissions, and live vs synthetic verification status |
| [REST API v1](docs/API-v1.md) | Endpoints, pagination, filtering, and scoped API tokens |
| [Microsoft Entra Sign-in](docs/SSO.md) | Configuring Entra ID single sign-on |
| [Authenticator Apps](docs/LOCAL-MFA.md) | Local TOTP MFA setup and recovery codes |
| [Harbourside Demo](docs/HARBOURSIDE.md) | Guided walkthrough of the fictional demo estate |
| [Changelog](CHANGELOG.md) | Structured release notes for every Core version |
| [Contributing](CONTRIBUTING.md) | Reporting bugs, suggesting ideas, and how contributions are handled |
| [Code of Conduct](CODE_OF_CONDUCT.md) | Community standards |

---

## Under the Bonnet

Assizio Core is built with **FastAPI**, **SQLAlchemy 2**, server-rendered **Jinja2**, and **PostgreSQL 18** (`JSONB` + GIN indexes), with progressive plain JavaScript and zero heavy SPA framework overhead.

To run the automated Core test suite locally against a disposable PostgreSQL test server with database-creation permissions:

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes --no-deps -r requirements-dev.lock
export TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5433/postgres
.venv/bin/ruff check .
.venv/bin/mypy
.venv/bin/pytest -p no:warnings
```

---

## Community, Bugs & Security

- **Found a bug or have an idea?** [Open an issue](https://github.com/Assizio/Assizio/issues) — real-world IT and security feedback directly shapes the roadmap.
- **Pull requests:** This repository is a clean, leak-checked mirror of the main development repository where full Core and commercial checks run before publication, so opening an issue is usually the fastest path to getting a fix landed.
- **Security disclosures:** Please never report security vulnerabilities in public issues. Follow [SECURITY.md](SECURITY.md) or email `security@assizio.com`.

## Licences

Assizio Core is licensed under the [Apache License 2.0](LICENSE). Commercial modules (**Assizio Intelligence** and **Assizio Identity**) are licensed separately (`licensing@assizio.com`).
