# Assizio Host-Side Upgrade Agent (`assizio-upgrade`)

`assizio-upgrade` enables safe **one-click upgrades** from **Settings → System → Updates** (`/admin/updates`) for both **Assizio Core** and self-hosted **Assizio Intelligence** without mounting `/var/run/docker.sock` inside any application container.

## Why it runs on the host

- The `app` and `worker` containers remain `read_only: true`, non-root (`uid 10001`), with `cap_drop: [ALL]` and zero Docker daemon access.
- Every 60 seconds, a lightweight systemd timer on the Docker host runs `/usr/local/bin/assizio-upgrade poll --dir /opt/assizio --backup-dir /var/backups/assizio`, which invokes `docker compose exec -T app python -m app.cli update-agent poll` and `heartbeat`.
- The host agent **never trusts the web container** for image repository, registry URL, digest, or downgrade targets:
  1. Target image repository (`ASSIZIO_IMAGE` / `ASSET_REGISTER_IMAGE`) and Cosign OIDC identity come strictly from host-owned `.env` and `/etc/assizio/release-signer`.
  2. Strict monotonic semver validation rejects downgrades (`target <= current`).
  3. Pulls `<repo>:<version>` and verifies its immutable `@sha256:` digest with `cosign verify` before touching PostgreSQL or `.env`.
  4. Checks free disk space and takes a verified `pg_dump -Fc` backup before modifying `.env` or restarting containers.
  5. Updates `ASSIZIO_TAG` atomically at mode `0600` (refusing symlinks), runs `docker compose up -d --no-build`, confirms `/readyz` (`200 ok`) and `python -m app.cli version`, and reports the result back to `/admin/updates`.

## One-time setup (enables the in-app Upgrade button)

Download `assizio-upgrade` and its `.sigstore.json` bundle from the GitHub Release, verify it with Cosign, then install the timer once:

```bash
cosign verify-blob \
  --bundle assizio-upgrade.sigstore.json \
  --certificate-identity "https://github.com/Assizio/Assizio/.github/workflows/images.yml@refs/tags/v5.1.0" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  assizio-upgrade
chmod +x assizio-upgrade
sudo ./assizio-upgrade install-agent --dir /opt/assizio
```

Within 60 seconds, `/admin/updates` will display **Host agent connected** and enable the **Upgrade to X.Y.Z** button.

## Single-command manual upgrade (no timer required)

```bash
sudo ./assizio-upgrade --dir /opt/assizio --to 5.2.0
```
