"""Deterministic estate for the opt-in PostgreSQL benchmark and its small acceptance tests."""
from dataclasses import dataclass
from datetime import timedelta
from itertools import batched

from sqlalchemy import insert, select

from app.connectors.services.software_inventory import digest
from app.models import (
    Asset, AssetTag, BusinessService, Company, Contract, EntityLink, Integration, IntegrationRun,
    SoftwareObservation, SoftwareSnapshot, SourceRecord, Suggestion, Supplier, Tag, User, utcnow,
)

PUBLISHER = "Estate Tools"


@dataclass(frozen=True)
class Estate:
    company: int
    supplier: int
    connection: int
    tag: int
    devices: tuple[int, ...]


def _insert(db, model, rows):
    for batch in batched(rows, 500):
        db.execute(insert(model.__table__), list(batch))


def seed(db, size):
    """Use only a fresh pytest database. Dates are relative to the same UTC day."""
    if size < 10 or db.scalar(select(Asset.id).limit(1)) is not None:
        raise ValueError("An empty test estate and at least ten devices are required.")
    now = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    today = now.date()
    company = db.scalar(select(Company.id).order_by(Company.id))
    supplier = Supplier(name=PUBLISHER)
    tag = Tag(name="North", name_key="north")
    connection = Integration(name="Estate inventory", kind="defender", company_id=company, enabled=True,
                             settings={"retire_missing": "no"}, last_status="ok", last_run_at=now)
    leaver = User(email="departed@example.test", display_name="Departed owner", is_active=False,
                  entra_account_state="disabled", entra_state_since=now - timedelta(days=12))
    services = [BusinessService(company_id=company, name=f"Service {i}", name_key=f"service {i}",
                                criticality=1 + i % 4) for i in range(10)]
    db.add_all([supplier, tag, connection, leaver, *services])
    db.flush()

    def seen(i):
        return now - timedelta(days=45 if i % 3 == 0 else 1)

    _insert(db, Asset, (
        dict(company_id=company, asset_tag=f"HW-{i:06}", name=f"Estate laptop {i:06}", hostname=f"pc-{i}",
             category="hardware", subtype="Laptop", classification="Internal", serial_number=f"SN-{i}",
             supplier_id=supplier.id, source="defender", last_seen=seen(i),
             owner_id=leaver.id if i % 50 == 0 else None,
             next_review=today - timedelta(days=i % 60), warranty_end=today + timedelta(days=i % 180 - 30),
             support_end=today + timedelta(days=i % 365 - 60) if i % 4 else None,
             end_of_life=today + timedelta(days=i % 240 - 15)) for i in range(size)))
    ids = tuple(db.scalars(select(Asset.id).order_by(Asset.asset_tag)))
    _insert(db, AssetTag, (dict(asset_id=aid, tag_id=tag.id) for aid in ids[::2]))
    _insert(db, Suggestion, (
        dict(company_id=company, tier="deterministic", rule_key="warranty", fingerprint=f"warranty:asset:{aid}",
             severity="low", entity_type="asset", entity_id=aid, title="Warranty ending",
             rationale="Warranty ends soon.", status="snoozed", snoozed_until=today + timedelta(days=7),
             evidence_json={"signal_keys": []}, created_at=now, updated_at=now)
        for aid in ids[::25]))
    _insert(db, Contract, (
        dict(company_id=company, name=f"Contract {i}", kind="subscription", supplier_id=supplier.id,
             end_date=today - timedelta(days=i % 15)) for i in range(max(1, size // 10))))

    def links():
        for i, aid in enumerate(ids):
            for kind, target, relationship in (
                ("supplier", supplier.id, "supplied_by"),
                ("business_service", services[i % len(services)].id, "supports"),
                ("asset", ids[(i + 1) % size], "depends_on"),
                ("asset", ids[(i + 7) % size], "depends_on"),
            ):
                yield dict(company_id=company, source_type="asset", source_id=aid, target_type=kind,
                           target_id=target, relationship_type=relationship)

    _insert(db, EntityLink, links())
    _insert(db, SourceRecord, (
        dict(integration_id=connection.id, source=connection.kind, asset_id=aid, external_id=f"pc-{i}",
             synced_at=now, last_seen=seen(i), first_listed_at=now - timedelta(days=60))
        for i, aid in enumerate(ids)))

    # Current installations, a closed interval and one unmatched device for reconciliation only.
    for age in (60, 0):
        imported = now - timedelta(days=age)
        run = IntegrationRun(integration_id=connection.id, status="ok", fetched=size,
                             started_at=imported, finished_at=imported)
        db.add(run)
        db.flush()
        snapshot = SoftwareSnapshot(company_id=company, integration_id=connection.id, run_id=run.id,
                                    imported_at=imported, complete=True)
        db.add(snapshot)
        db.flush()
        _insert(db, SoftwareObservation, _observations(size, snapshot, imported, now if age else None))
    estate = Estate(company, supplier.id, connection.id, tag.id, ids)
    db.commit()
    return estate


def current_version(index):
    """Keep one version above 2,000 devices even in the smaller tagged half."""
    return {18: "3", 19: "4"}.get(index % 20, "2")


def _observations(size, snapshot, imported, closed):
    for i in range(size + 1):
        device = f"pc-{i}"
        for product in (0, 1 + i % 20):
            title = f"Estate suite {product}"
            version = "1" if closed else current_version(i)
            yield dict(company_id=snapshot.company_id, integration_id=snapshot.integration_id,
                       snapshot_id=snapshot.id, device=device, application_id=str(product),
                       publisher=PUBLISHER, title=title, version=version, imported_at=imported,
                       fingerprint=digest(device, str(product), PUBLISHER, title, version, None, None),
                       opened_at=imported, observed_at=imported, closed_at=closed)
