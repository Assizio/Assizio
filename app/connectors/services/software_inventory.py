"""Connection-local staging and atomic publication. The caller owns the transaction."""
from __future__ import annotations

import hashlib
import json
from itertools import batched

from sqlalchemy import text

from app.connectors.base import ConnectorError
from app.models import SoftwareSnapshot, utcnow

CAPABILITY = "software_inventory"


def digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def last_import(db, connection):
    """Return the last complete software snapshot and its display label."""
    from app.connectors.services import freshness

    complete, state = import_state(db, connection)
    return complete, freshness.LABELS[state]


def import_state(db, connection):
    """Use software's own success time even if a subsequent device sync succeeded."""
    from datetime import timedelta
    from app.connectors.base import seen_within_days
    from app.connectors.services import freshness

    snapshots = db.query(SoftwareSnapshot).filter_by(company_id=connection.company_id,
                                                     integration_id=connection.id)
    latest = snapshots.order_by(SoftwareSnapshot.id.desc()).first()
    complete = latest
    status = connection.last_status
    if latest and not latest.complete:
        complete = snapshots.filter_by(complete=True).order_by(SoftwareSnapshot.id.desc()).first()
        if status not in ("error", "running"):
            status = "partial"
    cutoff = utcnow() - timedelta(days=seen_within_days(connection.settings))
    state = freshness.import_state(status, complete.imported_at if complete else None, cutoff,
                                   has_history=latest is not None)
    return complete, state


def _rows(items, kind):
    for item in items:
        if item.source != kind or not item.device_external_id or not item.name.strip():
            raise ConnectorError("Software inventory: missing device, title or incorrect source.")
        identity = (item.device_external_id, item.application_id, item.vendor, item.name,
                    item.version, item.edition, item.platform)
        yield dict(fingerprint=digest(*identity), device=item.device_external_id,
                   application_id=item.application_id, publisher=item.vendor, title=item.name,
                   version=item.version, edition=item.edition, platform=item.platform,
                   first_seen=item.first_seen, observed_at=item.last_seen, eos=item.end_of_support == "past")


def stage(db, items, kind):
    # Private to this transaction. No lock on register rows while waiting for the source.
    db.execute(text("""CREATE TEMP TABLE inventory_stage (
        fingerprint text PRIMARY KEY, device text, application_id text, publisher text, title text,
        version text, edition text, platform text, first_seen timestamp, observed_at timestamp, eos boolean
    ) ON COMMIT DROP"""))
    insert = text("""INSERT INTO pg_temp.inventory_stage VALUES
        (:fingerprint, :device, :application_id, :publisher, :title, :version, :edition, :platform, :first_seen, :observed_at, :eos)
        ON CONFLICT (fingerprint) DO UPDATE SET first_seen = least(inventory_stage.first_seen, excluded.first_seen),
            observed_at = greatest(inventory_stage.observed_at, excluded.observed_at)""")
    for batch in batched(_rows(items, kind), 500):
        db.execute(insert, list(batch))


def completed_scope(db, connector, active):
    """Validate the adapter's end marker against the actual staged records before publication."""
    scope = getattr(connector, "inventory_scope", None)
    omissions = getattr(connector, "inventory_omissions", ())
    additive = getattr(connector, "inventory_additive", False)
    if scope is None:
        if omissions or additive:
            raise ConnectorError("Software inventory incomplete. Missing device scope.")
        return active
    if (not isinstance(scope, set) or not scope <= active or (additive and not omissions)
            or db.scalar(text("SELECT EXISTS (SELECT FROM pg_temp.inventory_stage "
                              "WHERE NOT (device = ANY(:ids)))"), {"ids": list(scope)})):
        raise ConnectorError("Software inventory incomplete. Invalid device scope.")
    return scope


def publish(db, integration, run_id, devices, *, complete=True):
    """Only devices explicitly covered by the completed listing can lose observations."""
    now = utcnow()
    snapshot = SoftwareSnapshot(company_id=integration.company_id, integration_id=integration.id,
                                imported_at=now, run_id=run_id, complete=complete)
    db.add(snapshot)
    db.flush()
    params = dict(company=integration.company_id, connection=integration.id, snapshot=snapshot.id, now=now)
    db.execute(text("""INSERT INTO software_observations
        (company_id, integration_id, snapshot_id, fingerprint, device, application_id, publisher,
         title, version, edition, platform, first_seen, observed_at, opened_at, imported_at)
        SELECT :company, :connection, :snapshot, fingerprint, device, application_id, publisher,
               title, version, edition, platform, first_seen, observed_at, :now, :now FROM pg_temp.inventory_stage
        ON CONFLICT (integration_id, fingerprint) WHERE closed_at IS NULL
        DO UPDATE SET snapshot_id = excluded.snapshot_id, imported_at = excluded.imported_at,
                      first_seen = excluded.first_seen, observed_at = excluded.observed_at
        WHERE software_observations.company_id = excluded.company_id"""), params)
    db.execute(text("""UPDATE software_observations SET closed_at = :now
        WHERE company_id = :company AND integration_id = :connection AND closed_at IS NULL
        AND snapshot_id <> :snapshot AND device = ANY(:devices)"""), dict(params, devices=list(devices)))
    count = db.scalar(text("SELECT count(*) FROM pg_temp.inventory_stage"))
    # Clear pre_install only when a staged observation on a linked asset in this company has an exact
    # product_key(publisher, title, edition, platform) match with non-empty publisher and title.
    pre_install_rows = db.execute(
        text("SELECT id, product FROM software_decisions WHERE company_id = :company AND pre_install IS TRUE"),
        {"company": integration.company_id},
    ).all()
    if pre_install_rows:
        from app.connectors.services.software_catalogue import product_key

        staged_pairs = db.execute(
            text(
                """
                SELECT DISTINCT s.publisher, s.title, s.edition, s.platform
                FROM pg_temp.inventory_stage s
                JOIN source_records sr
                  ON sr.integration_id = :connection AND sr.external_id = s.device
                JOIN assets a
                  ON a.id = sr.asset_id AND a.company_id = :company
                WHERE s.publisher IS NOT NULL AND btrim(s.publisher) <> ''
                  AND s.title IS NOT NULL AND btrim(s.title) <> ''
                """
            ),
            {"connection": integration.id, "company": integration.company_id},
        ).all()
        observed_keys = {product_key(pub, title, edition, platform) for pub, title, edition, platform in staged_pairs}
        matched_ids = [row_id for row_id, prod in pre_install_rows if prod in observed_keys]
        if matched_ids:
            db.execute(
                text("UPDATE software_decisions SET pre_install = FALSE WHERE id = ANY(:ids)"),
                {"ids": matched_ids},
            )
    db.execute(text("DROP TABLE pg_temp.inventory_stage"))
    return count
