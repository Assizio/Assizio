# Assizio Core changelog

## 4.2.1 (29 December 2026)

Upgrade from 4.1.1 at 0003 (Core migrates to 0005). Includes everything from 4.2.0 plus a Harbourside demo fix.

- Flexible asset, source record, and register columns now use PostgreSQL `JSONB` with GIN indexes for faster search and filtering.
- Hardened the default Compose setup with a read-only root filesystem and bounded `/tmp` tmpfs, and added a hash-verified `requirements-dev.lock` for development and test dependencies.
- Fixed owner confirmation rules (requiring recent connector activity for automatic confirmations, person-over-team precedence, preserving manual review dates on frequency changes, and computing blank next-review dates), CSV people import savepoints, linked-only Entra leaver states, consistent secret trimming, blank-date sorting, and the Harbourside demo leaver link.

## 4.2.0 (29 December 2026)

- Flexible asset, source record, and register columns now use PostgreSQL `JSONB` with GIN indexes for faster search and filtering.
- Hardened the default Compose setup with a read-only root filesystem and bounded `/tmp` tmpfs, and added a hash-verified `requirements-dev.lock` for development and test dependencies.
- Fixed owner confirmation rules (requiring recent connector activity for automatic confirmations, person-over-team precedence, preserving manual review dates on frequency changes, and computing blank next-review dates), CSV people import savepoints, consistent secret trimming, and blank-date sorting.

## 4.1.1 (27 December 2026)

Core is available as source under Apache 2.0. Build it locally with Docker Engine 28.0.0 or later and the Docker Compose plugin. A signed public Core Docker image is planned for a later release.

- Explore the register with the fictional Harbourside company, or import your own people from Microsoft Entra ID and devices from Intune.
- Manage tags, carry out basic Access Reviews and check the tamper-evident audit log in Core.
- Docker Compose labels locally built images with the release version.
- Pressing Escape dismisses label details and keeps them closed while the pointer stays over the label.

Intelligence and Identity are coming separately. For paid module enquiries, email `licensing@assizio.com`.
