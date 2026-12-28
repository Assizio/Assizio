"""Synthetic ownership detail for #572. No provider requests or changes to consent.

Core's tests. Those that need ee/ are in ee/tests/test_connection_reviews.py.
"""

import pytest
from fastapi import HTTPException

from app.models import Collector, Company, Integration, User, utcnow
from app.platform.services import access
from app.platform.services.access_reviews import Review
from app.platform.services.connection_reviews import integration_subject


@pytest.fixture
def admin(db):
    actor = db.query(User).filter_by(email="admin@example.test").one()
    access.install(db, actor)
    return actor


def test_connection_scope_legacy_gaps_and_last_run(db, admin):
    other = Company(name="Elsewhere", name_key="elsewhere")
    db.add(other)
    db.flush()
    row = Integration(kind="intune", name="Example", name_key="example", company_id=admin.company_id,
                      enabled=True, settings={"tenant_id": "private-settings"}, secrets_encrypted="private-secret")
    db.add(row)
    db.flush()
    item = integration_subject(db, admin, admin.company_id, row.id)
    assert item.active and "software_inventory" in item.permissions
    assert Review(item).flags(utcnow().date()) == ("Unassigned", "Purpose missing", "Date missing", "Never used")
    assert "private-" not in repr(item)
    row.enabled = False
    row.last_run_at = utcnow()
    db.flush()
    item = integration_subject(db, admin, admin.company_id, row.id)
    assert not item.active and not item.permissions and item.last_used_at == row.last_run_at
    assert "Inactive" in Review(item).flags(utcnow().date())
    row.company_id = other.id
    db.flush()
    with pytest.raises(HTTPException) as err:
        integration_subject(db, admin, admin.company_id, row.id)
    assert err.value.status_code == 404


def test_darktrace_requires_an_active_api_assignment_in_the_same_company(db, admin):
    collector = Collector(name="Collector", name_key="collector", company_id=admin.company_id, status="active")
    company = Company(name="Other", name_key="other")
    source = Integration(kind="darktrace", name="Metadata", name_key="metadata", enabled=False)
    db.add_all([collector, company, source])
    db.flush()

    def current():
        db.flush()
        return integration_subject(db, admin, admin.company_id, source.id)

    assert not current().active
    source.enabled = True
    assert not current().active
    source.collector_id = collector.id
    assert not current().active
    source.settings = {"transport": "darktrace-api-v1", "base_url": "https://appliance.example.test"}
    assert not current().active
    source.collector_secrets = "synthetic-presence-only"
    assert current().permissions == ("Read-only Darktrace API via the assigned collector",)
    assert "appliance.example.test" not in repr(current()) and "synthetic-presence-only" not in repr(current())
    collector.status = "revoked"
    assert not current().active
    collector.status = "active"
    collector.company_id = company.id
    assert not current().active
