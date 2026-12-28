from dataclasses import replace

from app.connectors.services import saas_store, software_catalogue
from app.reporting.services.software_insights import candidates
from tests.helpers_collector_foundation import _connection  # noqa: F401
from tests.test_saas_import import SAMPLE, page  # noqa: F401
from tests.test_software_inventory import feed, grant, product  # noqa: F401


def test_unknown_zero_and_contrary_activity(db, admin_client):
    source = _connection(db, "snow")
    scope = grant(source)
    feed(db, source, [product("snow")])
    key = software_catalogue.product_key("Microsoft", "Example")
    path = "/software/reports/usage"
    assert "Usage unknown" in admin_client.get(path).text
    assert not candidates(db, scope)
    saas_store.link(db, scope, key, actor="reviewer", delivery="installed", integration_id=source.id,
                    product_ref="client")
    event = dict(SAMPLE, product_ref="client", delivery="installed", tenant_id=None, workspace_id=None,
                 ownership="unknown", device_ref="pc", metric="launches", unit="launches", value=0, last_activity=None)
    saas_store.ingest(db, scope, source.id, page(event), actor="reviewer")
    db.commit()
    row, = candidates(db, scope)
    assert row.product == key and row.window_start < row.window_end
    assert not candidates(db, replace(scope, unrestricted=False, tags=frozenset()))
    assert "Zero reported" in admin_client.get(path).text
    assert "Zero reported" in admin_client.get(path + ".csv").text
    assert admin_client.get(path + "?source=other").status_code == 400
    positive = dict(event, record_id="another", value=2)
    saas_store.ingest(db, scope, source.id, page(event, positive), actor="reviewer")
    db.commit()
    assert not candidates(db, scope)
    assert "Measured usage" in admin_client.get(path).text
