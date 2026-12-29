![Assizio](docs/assets/readme-banner.jpg)

<h1 align="center">Assizio: asset and identity intelligence with an open source core</h1>

<p align="center">
  <a href="https://github.com/Assizio/Assizio/releases"><img alt="Latest release" src="https://img.shields.io/github/v/release/Assizio/Assizio?color=6A48B9&label=release"></a>
  <a href="LICENSE"><img alt="Core licence: Apache 2.0" src="https://img.shields.io/badge/core-Apache%202.0-6A48B9"></a>
  <a href="#try-it-in-a-few-minutes"><img alt="Runs on Docker" src="https://img.shields.io/badge/runs%20on-Docker-6A48B9"></a>
</p>

Assizio Core is a free, open source register for IT equipment, software and contracts. Find a laptop, see who has it and check when its warranty ends. Start with a spreadsheet or import people from Microsoft Entra ID and devices from Intune.

**Core 4.2.1 is a source-only release.** Docker Compose builds Core on your machine. A signed public Core Docker image is planned for a later release.

**Assizio Intelligence and Assizio Identity are coming as paid modules.** Core launches first. For availability and pricing, email `licensing@assizio.com`.

## Have a look round

Try the [Harbourside demo](docs/HARBOURSIDE.md) with fictional data. Open a laptop to see its asset tag, owner and location. The example below also shows a leaver warning from Identity. The Core demo leaves out paid features.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/laptop-dark.webp">
  <img alt="Laptop record with ownership details and a leaver warning" src="docs/assets/screenshots/laptop-light.webp">
</picture>

## Try it in a few minutes

You'll need Linux with Docker Engine 28.0.0 or later and the Docker Compose plugin.

```bash
git clone --branch v4.2.1 https://github.com/assizio/assizio.git
cd assizio
./install.sh --admin-email admin@example.org --plain-http --demo
```

The first run downloads and builds everything, so it's a good moment to put the kettle on. When it finishes, it prints your admin password once. Copy it, open `http://127.0.0.1:8000/` and sign in.

You'll be in the free Core edition with Harbourside's data loaded. Everything you see is something Core can do: the paid modules' data is left out.

> [!WARNING]
> `--plain-http` and `--demo` are for trying it out on your own machine. Don't use either one for real data.

## Use it for real

```bash
git clone --branch v4.2.1 https://github.com/assizio/assizio.git
cd assizio
./install.sh --admin-email you@yourcompany.com
```

Assizio will be listening on `127.0.0.1:8000`, ready for a reverse proxy such as Caddy, nginx or Traefik to handle HTTPS. Then:

1. Point your proxy at `http://127.0.0.1:8000`.
2. Sign in and change the admin password.
3. Delete the `BOOTSTRAP_ADMIN_PASSWORD` line from `.env` and run `docker compose up -d`.
4. Keep a safe copy of `.env`. It contains the database credentials and encryption key.

The [deployment guide](docs/DEPLOY.md) covers proxy headers, backups and using your own PostgreSQL server. If you'd rather write `.env` by hand, copy [env.example](env.example) to `.env`, set its permissions to `600`, replace the placeholders and run `docker compose up -d --build --wait`.

### Upgrading Assizio Core

[Back up your database](docs/DEPLOY.md#backups) first, then switch to the new release and rebuild:

```bash
cd assizio
git fetch --tags origin
git checkout v4.2.1   # use the release you want
docker compose up -d --build --wait
```

Your data and `.env` stay where they are, and any database changes run when it starts. New versions are listed under [Releases](https://github.com/assizio/assizio/releases).

## Questions people ask

### Can I use a paid module with this download?

This repository contains Core. Intelligence and Identity need separate software and a signed licence. A licence alone cannot add them to Core.

### Do I have to use Microsoft 365?

No. You can add assets by hand, import a spreadsheet or use the API, and people can sign in with a password and an authenticator app. You'll get more from it if you do use Microsoft 365, because several of the connectors read from it.

### Does it scan my network?

No. Connectors read records from the systems you choose. See [Connectors](docs/CONNECTORS.md) for permissions and testing status. Live tenant validation is still pending.

### What data leaves my server?

The register stores your records in your database. Outbound requests depend on the services you use.

- Microsoft sign-in and imports contact Microsoft. If you set up email, messages pass through your configured mail service.
- When you enable Lenovo warranty lookups, scheduled and manual lookups send eligible devices’ serial numbers to Lenovo using your client ID.
- In-app problem reports, feature requests and usage recording are off by default on self-hosted Core. Nothing leaves your server unless a server operator explicitly enables them and configures an intake address and key.

## What's free and what isn't

Core is free under Apache 2.0 and needs no licence key. Paid modules (**Assizio Intelligence** and **Assizio Identity**) build on top of Core and are coming separately.

### Included free in Assizio Core (Apache 2.0)

- **IT asset, software, supplier & contract register:** Hardware, software, cloud services, suppliers, contracts, locations, people and teams, with custom categories and custom fields.
- **Full asset lifecycle:** Owner confirmations, device check-outs and loans, asset moves and delivery receipts, repairs, physical stock-takes, disposal batches with WEEE evidence, and printable QR code labels.
- **Governance, compliance & privacy:** Basic Access Reviews, ISO/IEC 27002:2022 control mapping and report, tamper-evident hash-chained audit log, GDPR person data export and erasure, and basic tag management.
- **Sign-in & access control:** Local passwords with authenticator app MFA (TOTP + recovery codes), Microsoft Entra ID single sign-on, and Viewer, Editor, Admin and Staff (*My items*) roles.
- **Connectors, search & integrations:** Microsoft Entra ID people import, Microsoft Intune devices, basic Microsoft 365 licences, Lenovo warranty lookups, CSV import and export, REST API v1, saved views, global search, email notifications and service desk hand-off.

### Edition comparison

| Capability | Core (free) | Intelligence (paid) | Identity (paid) |
| --- | :---: | :---: | :---: |
| Assets, software, suppliers, contracts, locations, people & custom fields | ✓ | ✓ | ✓ |
| Sign-in with password + authenticator app (TOTP MFA), or Microsoft Entra ID SSO | ✓ | ✓ | ✓ |
| Viewer, Editor, Admin and Staff (*My items*) roles | ✓ | ✓ | ✓ |
| Owner confirmations, check-outs, moves, repairs, stock-takes, disposals & QR labels | ✓ | ✓ | ✓ |
| ISO/IEC 27002:2022 report, GDPR export/erasure, CSV import/export & REST API v1 | ✓ | ✓ | ✓ |
| Tamper-evident audit log, basic Access Reviews & basic tag management | ✓ | ✓ | ✓ |
| Entra ID people import, Microsoft Intune, basic M365 licences & Lenovo warranty lookups | ✓ | ✓ | ✓ |
| Defender, Tenable, vCenter, Configuration Manager, Azure, Snow, Freshservice & On-Site Collector | | ✓ | |
| Business services, interactive Explorer dependency map, observed connections & software sources | | ✓ | |
| Inventory differences, device activity, coverage & staleness alerts, report builder & trend graphs | | ✓ | |
| Multiple companies, custom roles, tag-based access restrictions, service accounts & AI/MCP Hub | | ✓ | |
| Entra ID directory, enterprise apps, non-human identities (NHIs) & AI agent governance | | | ✓ |
| Exchange Online mailbox delegation, SharePoint sites & automated leaver tracking | | | ✓ |
| Scheduled access and NHI certification campaigns | | | ✓ |

For paid module enquiries, email `licensing@assizio.com`.

## Guides

| Guide | What's in it |
| --- | --- |
| [Deployment](docs/DEPLOY.md) | Settings, HTTPS, your own PostgreSQL server, upgrades and backups |
| [Connectors](docs/CONNECTORS.md) | Set-up steps, permissions and testing status |
| [REST API](docs/API-v1.md) | Endpoints, paging and token scopes |
| [Microsoft Entra sign-in](docs/SSO.md) | Setting up single sign-on |
| [Authenticator apps](docs/LOCAL-MFA.md) | MFA and recovery codes |
| [Harbourside](docs/HARBOURSIDE.md) | A guided story using the demo company |
| [Changelog](CHANGELOG.md) | What's new in each release |
| [Contributing](CONTRIBUTING.md) | Reporting bugs, suggesting ideas and what happens to pull requests |
| [Code of Conduct](CODE_OF_CONDUCT.md) | Community standards |

## Under the bonnet

Core uses FastAPI, SQLAlchemy, Jinja2 and PostgreSQL. The repository includes automated tests for Core. Connector tests use simulated responses.

To run the checks, use a disposable PostgreSQL test server with permission to create databases. Adjust the example connection details for that server.

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes --no-deps -r requirements-dev.lock
export TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5433/postgres
.venv/bin/ruff check .
.venv/bin/mypy
.venv/bin/pytest -p no:warnings
```

## Found a bug? Got an idea?

Please [open an issue](https://github.com/Assizio/Assizio/issues). Hearing how it holds up in a real IT team is a huge help.

This repository is a copy of the main one, where changes are tested before they're published here. That means pull requests can't usually be merged directly, so an issue is the quickest way to get something fixed.

Think you've found a security problem? Please keep it out of public issues. [SECURITY.md](SECURITY.md) explains how to report it privately, or you can email `security@assizio.com`.

## Licences

Assizio Core is released under the [Apache License 2.0](LICENSE). Commercial editions (Assizio Intelligence and Assizio Identity) are licensed separately (`licensing@assizio.com`).
