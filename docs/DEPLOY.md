# Deploying Assizio Core

Core 5.1.0 ships as pre-built, Cosign-signed `linux/amd64` container images
on GitHub Container Registry (`ghcr.io/assizio/assizio-core:5.1.0`) alongside
standalone signed release assets (`compose.yaml`, `env.example`,
`assizio-upgrade`, `CHECKSUMS.txt`), and building from source with the
included [installer](../install.sh) and [Compose file](../compose.yaml)
remains supported. This guide uses one Linux host, the bundled PostgreSQL 18
database and a reverse proxy on the same machine. You can use Core without
connecting any other service.

## Prepare the host

- Install curl, [Docker Engine 28.0.0 or later](https://docs.docker.com/engine/install/)
  and the [Docker Compose plugin](https://docs.docker.com/compose/install/linux/)
  version 2.20.2 or later (plus `cosign` v3.1.6+ to verify signed release assets
  and image digests, and Git only if building from source).
  Earlier engines can expose loopback ports to other machines on the network.
  Use a trusted operating account with access to the Docker daemon.
- Allow outbound access to `ghcr.io` for pre-built images (or, when building
  from source, base images and [Pango 1.56.3](https://download.gnome.org/sources/pango/1.56/pango-1.56.3.tar.xz)
  from GNOME for PDF reports, which the Dockerfile verifies before compiling).
  Reserve local port 8000 and the Docker subnet `172.30.80.0/24`.
  Keep persistent storage for both Docker volumes and separate encrypted
  storage for backups.
- Point your DNS name at the host and obtain a certificate and private key
  for it. Allow users to reach the proxy on TCP 443 only. Replace
  `register.example.org` and the example admin address throughout.

Check the server version and download the standalone release files
(`compose.yaml`, `env.example`, `assizio-upgrade`, `CHECKSUMS.txt`, and their
`.sigstore.json` bundles) from the
[Core releases](https://github.com/assizio/assizio/releases) into a dedicated
directory such as `/opt/assizio`:

```bash
docker version --format '{{.Server.Version}}'
docker compose version
mkdir -p /opt/assizio && cd /opt/assizio
sha256sum -c CHECKSUMS.txt
```

If you prefer to build from a source checkout instead, clone `v5.1.0`:

```bash
git clone --branch v5.1.0 https://github.com/assizio/assizio.git assizio-5.1.0
cd assizio-5.1.0
```

## Install

For an external database, follow [Using your own PostgreSQL server](#using-your-own-postgresql-server)
instead of this step. For the bundled database with pre-built signed images
(no Git clone required), generate `.env` at mode 600 and start the stack in a
private terminal:

```bash
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" ghcr.io/assizio/assizio-core:5.1.0 \
  python -m app.cli init-env --output /work/.env --admin-email admin@example.org
docker compose up -d --wait
```

From a source checkout, run `./install.sh --admin-email admin@example.org`
instead, which creates `.env` with mode 600, builds `ghcr.io/assizio/assizio-core:5.1.0`,
starts the database, web app and background worker, and waits up to five minutes
for health checks. Store the generated first password and a copy of `.env` in
your vault. If startup fails, check the [logs](#health-checks-and-logs), correct
the cause and restart. Never regenerate a missing `.env` for an existing
database; restore the matching copy from your vault.

For a disposable, local-only trial, pass `--plain-http --demo` to `init-env`
(or `./install.sh --admin-email admin@example.org --plain-http --demo`).
Open `http://127.0.0.1:8000/` there. This turns off secure cookies and loads
sample records. Keep production on HTTPS with an empty register.

## Reverse proxy and TLS

Keep `APP_BIND=127.0.0.1`, `APP_PORT=8000` and `SESSION_HTTPS_ONLY=true`.
For example, install nginx on the host and add this server block inside
its HTTP configuration. Substitute your certificate chain and key paths.

```nginx
server {
    listen 443 ssl;
    server_name register.example.org;
    ssl_certificate /etc/nginx/tls/fullchain.pem;
    ssl_certificate_key /etc/nginx/tls/privkey.pem;
    client_max_body_size 10m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $server_name;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Test with `sudo nginx -t` and reload the running service with
`sudo systemctl reload nginx`. The proxy overwrites client-supplied headers.
Docker presents the host proxy through the trusted frontend gateway
`172.30.80.1`. If the subnet conflicts, set both `FRONTEND_SUBNET` and
`FRONTEND_GATEWAY` to an unused network and its gateway in `.env` before
retrying the installer. If moving the proxy off-host, restrict the app port
to the proxy at the firewall and set `FORWARDED_ALLOW_IPS` to the trusted
proxy address. Never trust arbitrary clients with the address used for
sign-in rate limits.

## Health checks and logs

```bash
docker compose ps
docker compose exec -T app python -m app.cli version
curl -fsS http://127.0.0.1:8000/readyz
curl -fsS https://register.example.org/readyz
```

The version command should print `app 5.1.0; database schema …; this build expects …`
with both revisions equal. Both requests should return HTTP 200 and `ok`.
Monitor `/readyz` through TLS. A 503 means the database, schema or stored
encryption check failed. If only the HTTPS request fails, check DNS, the
certificate and the proxy upstream. The container's `/healthz` checks only
the web process. Verify the worker separately in `docker compose ps`.

Inspect failures with `docker compose logs --tail 100 app worker db` (omit
`db` for an external server). Match the response's `X-Request-ID` to the
application log. Configure retention for your Docker logging driver. For
example, if forwarding to journald, `MaxRetentionSec=30day` sets a 30-day limit.

## First sign-in

1. Visit `https://register.example.org/` and sign in with the first admin
   credentials. By default admins must enrol an authenticator app. Scan
   the QR code, enter the current code and download the ten recovery codes.
   Save them in your vault before leaving the page.
2. Change the password under **Account**. Delete the `BOOTSTRAP_ADMIN_PASSWORD`
   line from `.env`, run `docker compose up -d --wait` to recreate both
   services and update the vault copy. Sign out and back in with the new password.
3. Check **All assets** and **Settings → Connectors**. Under **Settings → Email and
   notifications → Email**, set the register's HTTPS address, configure
   delivery and send a test before inviting users under
   **Settings, People and sign-in, Register users**. Accounts created
   automatically for people added under People start with Staff access.
   Review each user's role before granting wider access.

## Core connector permissions

Manual entry and CSV import need no vendor credentials. For Microsoft
imports use application permissions on Microsoft Graph with tenant admin
consent. Grant only the rows you use. Keep import credentials separate
from interactive Microsoft sign-in.

| Core import | Application permissions |
| --- | --- |
| People from Entra ID | `User.Read.All` |
| Basic Microsoft 365 licences and their holders | `LicenseAssignment.Read.All` and `User.Read.All` |
| Intune managed devices | `DeviceManagementManagedDevices.Read.All` with an Intune licence |

The licence import no longer needs `Organization.Read.All`. Check whether
other applications use that grant before removing it.

Record the tenant ID, application (client) ID and client secret **value**.
For Intune, enter them under **Settings → Connectors**, test the connection
and run a first sync. For Entra people and Microsoft 365 licences, enter them
under **Settings → People and sign-in → People import** and import from there
and **Licences**. Check the imported records before scheduling further runs.
See [connector details](CONNECTORS.md) for options and testing limitations.

### Paid connector permissions

Assizio Intelligence requires the commercial container image and a signed
licence. The public Core package lacks the commercial packages, and adding a
licence to Core does not install them. Do not grant the following permissions
for Core.

- For Microsoft Defender for Endpoint, grant the Defender application
  permissions `Machine.Read.All` and `Software.Read.All`. Only grant
  `Vulnerability.Read.All` for individual CVEs from Defender TVM. Observed
  server connections use the separate Microsoft Graph application permission
  `ThreatHunting.Read.All`. Each permission needs administrator consent on the
  relevant API.
- For directory, app and non-human identity governance, Assizio Intelligence
  uses `RoleManagement.Read.Directory` for directory roles,
  `AuditLog.Read.All` for last sign-ins, `Application.Read.All` for enterprise
  apps, `Directory.Read.All` for delegated grants and `AgentIdentity.Read.All`
  for agent identities.
- For SharePoint and Exchange Online, Assizio Intelligence uses
  `Sites.Read.All` for SharePoint sites, `GroupMember.Read.All` for group
  owners and members, and `Reports.Read.All` for mailbox usage.
- The optional SMS sign-in check needs the Microsoft Graph application
  permission `UserAuthenticationMethod.Read.All` with administrator consent on
  the directory app. Grant it only if you need that check. Assizio reads
  sign-in status and stores no phone numbers.

See [commercial connections](CONNECTORS.md#commercial-connections) for
the permissions and optional reads for AWS, Okta, Google Workspace, Jamf Pro,
FleetDM and CrowdStrike Falcon. Test the connection and check the full
sync before relying on a finding.

In Assizio Intelligence, editors and admins can review disabled or missing
Entra accounts and the assets still assigned to them under Inventory, Leavers.
A missing account needs investigation before you reassign assets.

## Settings

See [env.example](../env.example) for the available settings. Edit the
existing `.env`, keep it private and apply changes with
`docker compose up -d --wait`. Keep the project name stable so Compose
finds the same volumes.

Compose requires `ENCRYPTION_KEY` to protect connector credentials and
authenticator secrets. Without a key, the app cannot save those secrets
and the authenticator app requirement for admins is not applied. Restore
the original key if it goes missing.

| Variable | Purpose |
| --- | --- |
| `ASSIZIO_IMAGE` | Pre-built container image repository, default `ghcr.io/assizio/assizio-core` (set to `assizio.azurecr.io/assizio-intelligence` for commercial installs; legacy `ASSET_REGISTER_IMAGE` remains supported as a fallback) |
| `ASSIZIO_TAG` | Image tag to run, `5.1.0` by default (legacy `ASSET_REGISTER_TAG` remains supported as a fallback) |
| `HTTP_PROXY` / `HTTPS_PROXY` | Optional corporate outbound proxy URLs passed through to `app` and `worker` (local health checks bypass proxies automatically) |
| `NO_PROXY` | Optional comma-separated hosts bypassing the proxy (`localhost,127.0.0.1,db,app` are always appended automatically) |
| `SSL_CERT_FILE` | Optional path to a custom CA bundle mounted read-only inside containers (omitted when unset so OpenSSL's default trust store stays intact) |
| `UPDATE_CHECK` | Optional Core daily static update check override. Defaults to off (`false`, zero outbound traffic). Leave unset to toggle in Setup Mode or **Settings → System → Updates**, or set `false`/`true` in `.env` to lock |
| `ASSIZIO_LICENCE_KEY` / `ASSIZIO_LICENCE` | Optional commercial Assizio Intelligence online activation key (`asz_lic_...` for daily 14-day signed leases) or air-gapped offline signed token (`ASZLIC1.`), also manageable under **Settings → Modules and modes** |

### Web workers

Start with one web process. Each extra `WEB_WORKERS` process has its own
thread and connection pools. Budget `DB_POOL_SIZE + DB_MAX_OVERFLOW`
connections per process, plus room for the worker and administration.

### The worker

Keep the separate `worker` service running for scheduled jobs and imports.
It shares the app's database and keys. Check `docker compose logs --tail 100 worker`
if jobs stop progressing even when the web app is ready.

Run `docker compose exec -T app python -m app.cli jobs` to inspect jobs.
On older hosts, review `crontab -l` and use `crontab -e` to remove only
entries that duplicate the worker's schedules. Keep separate backup jobs.

| Core jobs | Commands to look for |
| --- | --- |
| Imports and inventory | `people-import`, `licence-import`, `sync` |
| Reminders and suggestions | `owner-confirmations`, `loan-reminders`, `suggestions-evaluate`, `suggestions-weekly` |
| Notifications | `notifications-digest`, `notifications-housekeeping` |
| Audit and updates | `audit-seal`, `update-check` |

When reviewing a previous commercial installation, keep these jobs out
of Core. They belong to Assizio Intelligence:

- `directory-import`, `sharepoint-import`, `mailboxes-import`,
  `identity-risk-evaluate`, `certifications-due`, `exposure-checks`,
  `ai-enrichment`, `ai-housekeeping`, `observed-connections`,
  `collector-check`, `coverage-alerts`, `daily-facts`, `email-alerts`,
  `licence-checkin`, `webhooks-deliver` and `webhooks-housekeeping`.

### Moving to a new encryption key

Take a [backup](#backups) first. Generate a new Fernet key in a private
terminal with `docker compose exec -T app python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`.
Move the previous key into `ENCRYPTION_OLD_KEYS`, retain any older keys
and put the new key in `ENCRYPTION_KEY`. Save the key ring securely.

```bash
docker compose up -d --wait
docker compose exec -T app python -m app.cli rotate-encryption-key
docker compose exec -T app python -m app.cli rotate-encryption-key --check
```

Only remove old keys from the live settings when the check confirms no
secrets still need them. Reapply settings and retain the matching keys
for every backup you keep.

## Using your own PostgreSQL server

Assizio supports **PostgreSQL 18** for Compose and fresh installations. Existing PostgreSQL 17 installations remain supported during transition; never point a PostgreSQL 18 server at a PostgreSQL 17 data directory, and move between major versions using a logical `pg_dump` / `pg_restore` in a maintenance window.

For a fresh install, prepare a reachable PostgreSQL 18 server, OpenSSL
and a `psql` client (15 or later). As a database administrator, run the supplied
[creation script](../deploy/postgres/create-app-database.sql) once. Replace
the example host and administrator name. Use a protected Bash shell with tracing off.

```bash
set -e
./install.sh --env-only --admin-email admin@example.org
export ASSET_REGISTER_DB_PASSWORD="$(openssl rand -hex 24)"
psql -h db.example.org -U postgres -d postgres -f deploy/postgres/create-app-database.sql
printf 'DATABASE_URL=postgresql://asset_register:%s@db.example.org:5432/asset_register?sslmode=require\n' "$ASSET_REGISTER_DB_PASSWORD" >> .env
unset ASSET_REGISTER_DB_PASSWORD
```

Stop on any error. Remove `COMPOSE_PROFILES=bundled-db`, `POSTGRES_PASSWORD`
and `APP_DB_PASSWORD` from `.env`. Save the generated admin password from
`.env` privately because `--env-only` suppresses the first password display.
Run `./install.sh`, then continue with [TLS](#reverse-proxy-and-tls).
The app and worker use your server. Arrange backups and restores with its
administrator in place of the bundled database commands below.

## Backups

Back up before upgrades and regularly between releases. Use an encrypted,
off-host backup destination mounted at `/mnt/backup` and keep the matching
`.env` separately in a vault. Record the release tag and any old keys.
For a consistent copy, close access at the proxy, let jobs finish and
stop writes. Run in Bash with the default bundled database names.

```bash
set -euo pipefail
umask 077
backup=$(mktemp -d /mnt/backup/assizio-XXXXXXXX)
echo "$backup"
docker compose exec -T app python -m app.cli version > "$backup/version"
docker compose stop worker app
docker compose exec -T db pg_dump -U postgres -Fc asset_register > "$backup/register.dump"
docker compose exec -T db pg_restore --list < "$backup/register.dump" > "$backup/contents"
docker compose run --rm -T --no-deps app tar -C /data -cf - branding > "$backup/branding.tar"
tar -tf "$backup/branding.tar"
```

Keep `-T` for binary streams. If any step fails, discard the incomplete
copy and investigate before upgrading. For a routine backup, restart with
`docker compose up -d --wait`, verify [readiness](#health-checks-and-logs)
and reopen access. Practise a restore before relying on a backup.

## Restore

Use an isolated, empty host with the matching source revision, fresh
volumes and the original `.env` restored at mode 600. Block outbound
integrations and email, keep users out and leave the worker stopped.
Build the app before restricting build downloads. Set the path to the
chosen backup. Never run this against a live database.

```bash
set -euo pipefail
backup=/mnt/backup/assizio-XXXXXXXX
cat "$backup/version"
docker compose pull app || docker compose build app
docker compose up -d --wait db
docker compose exec -T db pg_restore --exit-on-error -U postgres -d asset_register < "$backup/register.dump"
docker compose run --rm -T --no-deps app tar -C /data -xf - < "$backup/branding.tar"
docker compose up -d --wait app
curl -fsS http://127.0.0.1:8000/readyz
```

If a step fails, isolate the failed target and retry on fresh volumes.
Through an isolated TLS proxy, verify sign-in, asset counts, uploaded
logos and audit history. Reapply erasures made since the backup. For
recovery, retire the old instance before restoring network access and
starting `docker compose up -d --wait worker`. Check all services before
directing users to the recovered host. Keep rehearsal copies isolated.

## Upgrading

Read the target [release notes](../CHANGELOG.md), check prerequisites
and take a [backup](#backups). Keep the same project directory, project name,
volumes and `.env`.

> **PostgreSQL 17 to 18:** If your bundled database was created on PostgreSQL 17
> (releases before 4.3.0), never point the PostgreSQL 18 container at the existing
> PostgreSQL 17 data directory. Take a logical `pg_dump` backup first and restore
> it onto a fresh PostgreSQL 18 volume during a maintenance window (see
> [Using your own PostgreSQL server](#using-your-own-postgresql-server) and
> [Restore](#restore)).

### Option 1: One-click upgrades or single-command verified CLI (recommended)

Install the opt-in [host-side upgrade agent](../deploy/upgrade-agent/README.md)
once (`sudo ./assizio-upgrade install-agent --dir /opt/assizio`) to unlock
verified one-click upgrades from **Settings → System → Updates**
(`/admin/updates`) for both Assizio Core and self-hosted Assizio Intelligence
(zero `docker.sock` inside application containers).

Or run a single verified upgrade command directly on the host without a timer:

```bash
sudo ./assizio-upgrade --dir /opt/assizio --to 5.2.0
```

### Option 2: Manual pre-built signed image upgrade

After backing up PostgreSQL, verify the target digest with `cosign verify`,
update `ASSIZIO_TAG=<version>` in `.env`, and restart without rebuilding:

```bash
docker compose pull
docker compose up -d --no-build --wait --wait-timeout 300
docker compose exec -T app python -m app.cli version
```

### Option 3: Source-checkout upgrade

If you build locally from a Git checkout, keep `--build` so Compose rebuilds
the shared image and replaces both `app` and `worker`:

```bash
set -e
git fetch --tags origin
git checkout --detach "${release:?Set release to the target tag first}"
docker compose up -d --build --wait --wait-timeout 300
docker compose exec -T app python -m app.cli version
```

Startup applies database migrations. Check the new version and matching
schema revisions, [readiness](#health-checks-and-logs), worker health and
sign-in before reopening access. On failure, keep traffic off, inspect
the logs and apply a forward fix. Do not run older code against a migrated
database or delete the volumes. If recovery is unavoidable, [restore](#restore)
the complete pre-upgrade set separately and account for any later writes.
