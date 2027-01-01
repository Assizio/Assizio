"""Intune discovered apps. All Graph responses and device identifiers are synthetic.

Core's tests. Those that need ee/ are in ee/tests/test_intune_inventory.py.
"""

from dataclasses import replace

import pytest

from app.connectors import intune
from app.connectors.base import ConnectorError, DiscoveredSoftware
from app.connectors.reconcile import execute_sync
from app.connectors.services import software_catalogue as catalogue
from app.models import Asset, AssetTag, SoftwareObservation, SoftwareSnapshot, Tag
from tests.helpers_collector_foundation import _company, _connection  # noqa: F401
from tests.helpers_connectors_microsoft import CLIENT_ID, TENANT, add_token, intune_device, make_intune  # noqa: F401
from tests.test_software_inventory import feed, grant  # noqa: F401


APPS = intune.DETECTED_APPS_URL


DEVICES = intune.MANAGED_DEVICES_URL


LINKS = f"{APPS}/app-1/managedDevices"


APP = dict(id="app-1", displayName="Example", version="2.3", publisher="Lab", platform="windows", deviceCount=1)


ONE = intune_device()


TWO = dict(ONE, id="md-2", serialNumber="SN-002", deviceName="LT-02", azureADDeviceId=None,
           wiFiMacAddress=None, ethernetMacAddress=None)


def page(mock, url, rows, more=None):
    body = {"value": rows}
    if more is not None:
        body["@odata.nextLink"] = more
    mock.add_response(method="GET", url=url, json=body)


def enabled(mock):
    add_token(mock)
    return make_intune(dict(tenant_id=TENANT, client_id=CLIENT_ID, discovered_apps="yes"))


def devices(mock, *rows):
    connector = enabled(mock)
    page(mock, DEVICES, rows)
    assert [d.external_id for d in connector.fetch_devices()] == [row["id"] for row in rows]
    return connector


def test_device_only_by_default_and_no_implicit_scope(httpx_mock):
    connector = make_intune()
    assert not connector.provides_software
    assert list(connector.fetch_software()) == []
    assert not connector.inventory_complete
    connector = make_intune({"discovered_apps": "yes"})
    with pytest.raises(ConnectorError, match="managed devices"):
        list(connector.fetch_software())
    assert not connector.inventory_complete


def test_continuations_replay_and_missing_publisher(httpx_mock):
    connector = devices(httpx_mock, ONE, TWO)
    app = dict(APP, deviceCount=2)
    page(httpx_mock, APPS, [app], APPS + "?$skiptoken=opaque")
    page(httpx_mock, LINKS, [{"id": "md-1"}], LINKS + "?$skiptoken=next")
    page(httpx_mock, LINKS + "?$skiptoken=next", [{"id": "md-1"}, {"id": "md-2"}])
    page(httpx_mock, APPS + "?$skiptoken=opaque", [app, dict(APP, id="app/2", publisher="  ", version=None)])
    page(httpx_mock, APPS + "/app%2F2/managedDevices", [{"id": "md-1"}])
    stream = connector.fetch_software()
    first = next(stream)
    assert not connector.inventory_complete
    assert [first, *stream] == [
        DiscoveredSoftware("intune", "Lab", "Example", "2.3", key, application_id="app-1", platform="windows")
        for key in ("md-1", "md-2")
    ] + [DiscoveredSoftware("intune", None, "Example", None, "md-1", application_id="app/2", platform="windows")]
    assert connector.inventory_complete and not connector.inventory_omissions
    assert connector.inventory_scope == {"md-1", "md-2"} and not connector.inventory_additive


@pytest.mark.parametrize("os_name,platform,extra,limited", [
    ("Windows", "windows", {}, False),
    ("macOS", "macOS", {}, False),
    ("iOS", "ios", {}, False),
    ("iPadOS", "ios", {}, False),
    ("Android", "androidWorkProfile", {}, True),
    ("Android", "androidDedicatedAndFullyManaged", {}, True),
    ("Android", "androidDeviceAdministrator", {}, True),
    ("iOS", "ios", {"managedDeviceOwnerType": "personal"}, True),
    ("Windows", "windows", {"managementAgent": "configurationManagerClientMdm"}, True),
    ("Windows", "windows", {"deviceEnrollmentType": "windowsCoManagement"}, True),
])
def test_platform_and_enrolment_coverage(httpx_mock, os_name, platform, extra, limited):
    connector = devices(httpx_mock, dict(ONE, operatingSystem=os_name, **extra))
    page(httpx_mock, APPS, [dict(APP, platform=platform, publisher=None)])
    page(httpx_mock, LINKS, [{"id": "md-1"}])
    item, = connector.fetch_software()
    assert item.vendor is None and item.platform == platform
    assert item.first_seen is item.last_seen is None
    assert connector.inventory_complete and connector.inventory_scope == {"md-1"}
    assert bool(connector.inventory_omissions) is limited
    assert connector.inventory_additive is limited


def test_no_devices_zero_apps_and_unsupported_devices_are_distinct(httpx_mock):
    connector = devices(httpx_mock)
    assert list(connector.fetch_software()) == []
    assert connector.inventory_complete and connector.inventory_scope == set() and not connector.inventory_omissions
    page(httpx_mock, DEVICES, [dict(ONE, operatingSystem="Linux")])
    list(connector.fetch_devices())
    assert list(connector.fetch_software()) == []
    assert connector.inventory_scope == set() and connector.inventory_omissions
    page(httpx_mock, DEVICES, [TWO])
    list(connector.fetch_devices())
    page(httpx_mock, APPS, [])
    assert list(connector.fetch_software()) == []
    assert connector.inventory_complete and not connector.inventory_omissions
    assert connector.inventory_scope == {"md-2"} and not connector.inventory_additive


@pytest.mark.parametrize("link", [LINKS, APPS + "/other/managedDevices", "https://example.test/page", ""])
def test_incomplete_relationship_pages_keep_only_positive_evidence(httpx_mock, link):
    connector = devices(httpx_mock, ONE, TWO)
    page(httpx_mock, APPS, [dict(APP, deviceCount=2)])
    page(httpx_mock, LINKS, [{"id": "md-1"}], link)
    assert [item.device_external_id for item in connector.fetch_software()] == ["md-1"]
    assert connector.inventory_scope == {"md-1"} and connector.inventory_complete
    assert connector.inventory_additive and connector.inventory_omissions


@pytest.mark.parametrize("last", [None, {"id": "md-2", "isPartial": True}, "short listing"])
def test_short_relationship_listing_never_discards_a_verified_link(httpx_mock, last):
    connector = devices(httpx_mock, ONE, TWO)
    page(httpx_mock, APPS, [dict(APP, deviceCount=2)])
    rows = [{"id": "md-1"}]
    if last != "short listing":
        rows.append(last)
    httpx_mock.add_response(method="GET", url=LINKS, json={"value": rows, "@odata.count": 2})
    assert [item.device_external_id for item in connector.fetch_software()] == ["md-1"]
    assert connector.inventory_scope == {"md-1"} and connector.inventory_additive and connector.inventory_omissions


@pytest.mark.parametrize("rows", [[], [None], [{}], [{"id": "other"}], [{"id": ONE["azureADDeviceId"]}]])
def test_aggregate_or_unverified_relationship_does_not_prove_installation(httpx_mock, rows):
    connector = devices(httpx_mock, ONE)
    page(httpx_mock, APPS, [APP])
    page(httpx_mock, LINKS, rows)
    assert list(connector.fetch_software()) == []
    assert connector.inventory_complete and connector.inventory_scope == set()
    assert connector.inventory_omissions and connector.inventory_additive


@pytest.mark.parametrize("overrides", [{"platform": "unknownFutureValue"}, {"displayName": ""}, {"id": None},
                                       {"version": []}, {"publisher": 42}])
def test_bad_apps_do_not_hide_valid_links_or_prove_absence(httpx_mock, overrides):
    connector = devices(httpx_mock, ONE)
    page(httpx_mock, APPS, [dict({**APP, "id": "other"}, **overrides), APP])
    page(httpx_mock, LINKS, [{"id": "md-1"}])
    assert [item.application_id for item in connector.fetch_software()] == ["app-1"]
    assert connector.inventory_complete and connector.inventory_additive and connector.inventory_omissions


@pytest.mark.parametrize("failed", [APPS, LINKS])
def test_relationship_and_app_permission_are_independent(httpx_mock, failed):
    connector = devices(httpx_mock, ONE)
    if failed == LINKS:
        page(httpx_mock, APPS, [APP])
    httpx_mock.add_response(url=failed, status_code=403, json={"message": "private diagnostic"})
    assert list(connector.fetch_software()) == []
    assert connector.inventory_complete and connector.inventory_scope == set()
    reason, = connector.inventory_omissions
    assert "403" in reason and "private diagnostic" not in reason
    page(httpx_mock, APPS, [])
    assert list(connector.fetch_software()) == []
    assert connector.inventory_scope == {"md-1"} and not connector.inventory_omissions
    assert not connector.inventory_additive


def test_company_tags_and_distinct_assets_across_sources(db, httpx_mock):
    connection = _connection(db, "intune")
    other = _connection(db, "intune", company=_company(db, "Other"))
    defender = _connection(db, "defender")
    db.commit()
    feed(db, defender, [DiscoveredSoftware("defender", "Lab", "Example", "2.3", "pc", platform="Windows")],
         serial=ONE["serialNumber"])
    for target in (connection, connection, other):
        connector = enabled(httpx_mock)
        page(httpx_mock, DEVICES, [ONE, TWO])
        page(httpx_mock, APPS, [dict(APP, deviceCount=2)])
        page(httpx_mock, LINKS, [{"id": "md-1"}, {"id": "md-2"}])
        run = execute_sync(db, target, connector, "fixture")
        assert run.status == "ok", run.error
    assert db.query(SoftwareObservation).count() == 5
    assert db.query(SoftwareSnapshot).count() == 4
    assert db.query(Asset).count() == 4
    scope = grant(connection)
    key = catalogue.product_key("Lab", "Example", platform="Windows")
    totals = catalogue.counts(db, scope)[key]
    assert len(totals["devices"]) == 2 and totals["observations"] == 3
    assert totals["devices"].isdisjoint(catalogue.counts(db, grant(other))[key]["devices"])
    first = next(e.asset_id for e in catalogue.evidence(db, scope) if e.observation.device == "md-1")
    tag = Tag(name="Allowed", name_key="allowed")
    db.add(tag)
    db.flush()
    db.add(AssetTag(asset_id=first, tag_id=tag.id))
    db.commit()
    for identity in ("person", "service"):
        limited = replace(scope, identity=identity, unrestricted=False, tags=frozenset({tag.id}),
                          review=False, reconcile=False)
        if identity == "service":
            for invalid in (replace(limited, unrestricted=True, tags=frozenset()),
                            replace(limited, review=True), replace(limited, reconcile=True)):
                assert not catalogue.counts(db, invalid)
        assert catalogue.counts(db, limited)[key] == dict(devices={first}, observations=2, versions={"2.3"})
        assert not catalogue.counts(db, replace(limited, tags=frozenset()))
        assert not catalogue.counts(db, replace(limited, unrestricted=True))
        assert not catalogue.counts(db, replace(limited, read=False))
