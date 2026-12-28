"""Exercise one scoped set with a shared supplier, two tenants and two independent tools."""

from dataclasses import replace

import pytest

from app.connectors.services.saas_evidence import Decision, EvidenceSet, Page, SourceLink
from app.connectors.services.saas_identity import DirectoryLink
from app.connectors.services.saas_import import parse_batch
from app.models import SourceRecord
from tests.helpers_collector_foundation import _company, _connection  # noqa: F401
from tests.test_saas_identity import CLIENT, OTHER, TENANT, directory  # noqa: F401
from tests.test_saas_import import FIXTURE, SAMPLE, page  # noqa: F401


@pytest.fixture
def scenario(db, directory):
    scope, service, apps, tag = directory
    a, b = _connection(db, "defender"), _connection(db, "snow")
    for connection, app in zip((a, b), apps):
        db.add(SourceRecord(integration_id=connection.id, source=connection.kind, external_id="pc-a",
                            asset_id=app.asset_id))
    db.flush()
    records = parse_batch(FIXTURE.read_bytes())
    other = replace(service, tenant_id=OTHER)
    links = (SourceLink(a.id, "studio", service), SourceLink(b.id, "studio", service),
             SourceLink(b.id, "studio", other))
    pages = (Page(scope.company, a.id, records), Page(scope.company, b.id, (
        records[0], *parse_batch(page(dict(SAMPLE, record_id="tenant-two", tenant_id=OTHER, device_ref="pc-a"))))))
    evidence = EvidenceSet(
        directory_links=(DirectoryLink(service, CLIENT), DirectoryLink(other, CLIENT)),
        source_links=links, pages=pages,
        decisions=(Decision(scope.company, service.product, "internal", "approved"),
                   Decision(scope.company, service.product, "customer", "denied"),
                   Decision(scope.company + 1, other.product, "internal", "approved")))
    return evidence, replace(scope, reconcile=True), service, apps, tag


def test_operator_identity_does_not_transfer_approval(db, scenario):
    evidence, scope, service, apps, tag = scenario
    rows = list(evidence.operator_evidence(db, scope, supplier_id=service.operator_id, tenant_id=TENANT))
    assert {r.product for r in rows} == {service.product}
    assert {r.kind for r in rows} == {"configuration", "assignment", "network", "activity"}
    assert {r.decision for r in rows if r.purpose == "unknown"} == {"review"}
    network, = (r for r in rows if r.kind == "network")
    assert network.decision == "denied" and network.ownership == "customer"
    measured = [r for r in rows if r.measured]
    assert len(measured) == 3 and len({r.source for r in measured}) == 2
    assert all(r.asset_id is None and r.decision == "approved" and r.ownership == "customer" for r in measured)
    assert all(r.sanction == "unsanctioned" and r.ai == "feature" for r in measured)
    second = list(evidence.operator_evidence(db, scope, supplier_id=service.operator_id, tenant_id=OTHER))
    assert len(second) == 3 and all(r.decision == "review" and r.product != service.product for r in second)
    assert not list(evidence.operator_evidence(db, scope, supplier_id=service.operator_id, workspace_id="wrong"))
    assert not list(evidence.operator_evidence(db, scope, supplier_id=service.operator_id, product="desktop"))
    for supplier in (18, 19, None, True):  # Subscriber and reseller have no reviewed operator link.
        assert not list(evidence.operator_evidence(db, scope, supplier_id=supplier))
    apps[0].assigned_users = 0
    db.flush()
    after = list(evidence.operator_evidence(db, scope, supplier_id=service.operator_id, product=service.product))
    assert not any(r.kind == "assignment" for r in after)
    assert [r for r in after if r.measured] == measured


def test_projection_masks_unmatched_and_inaccessible_sources(db, scenario):
    evidence, scope, service, apps, tag = scenario
    assert all(r.asset_id for r in evidence.evidence(db, replace(scope, reconcile=False)))
    for identity in ("person", "service"):
        limited = replace(scope, identity=identity, unrestricted=False, tags=frozenset({tag}), reconcile=False)
        rows = list(evidence.evidence(db, limited))
        assert {r.asset_id for r in rows} == {apps[0].asset_id}
        assert {r.kind for r in rows} == {"configuration", "assignment", "network"}
        assert not list(evidence.evidence(db, replace(limited, tags=frozenset())))
        assert not list(evidence.evidence(db, replace(limited, read=False)))
    assert not list(evidence.evidence(db, replace(scope, company=_company(db, "Other").id)))
    unlinked = replace(evidence, source_links=(), directory_links=())
    assert all(r.product is None and r.decision == "review" for r in unlinked.evidence(db, scope))
    assert not list(unlinked.evidence(db, replace(scope, reconcile=False)))
    assert not list(unlinked.operator_evidence(db, scope, supplier_id=service.operator_id))


def test_page_replay_and_wrong_company(db, scenario):
    evidence, scope, service, apps, tag = scenario
    first = evidence.pages[0]
    assert replace(evidence, pages=evidence.pages + (first,)) == evidence
    conflict = replace(first, records=parse_batch(page(dict(SAMPLE, value=35))))
    with pytest.raises(ValueError, match="Conflicting"):
        replace(evidence, pages=(first, conflict))
    stale = replace(evidence, pages=(replace(first, company_id=scope.company + 1),), directory_links=())
    remaining = list(stale.evidence(db, scope))
    assert {r.source for r in remaining} == {"Entra"}
    assert all(r.integration_id is None and r.product is None for r in remaining)
    bad = replace(evidence, decisions=evidence.decisions + (Decision(scope.company, service.product,
                                                                   "internal", "denied"),))
    assert all(r.decision == "review" for r in bad.evidence(db, scope) if r.purpose == "internal")
