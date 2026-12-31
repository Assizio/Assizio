"""Business applications and endpoint software posture (3.10.0, issue #520 Slice 1C).

Migration 0057; the business application register (app/register/models.py BusinessApplication,
app/register/services/business_apps.py, app/register/routes/business_apps.py); the per-device software rollup
(app/connectors/models.py DeviceSoftwarePosture, app/connectors/services/software_posture.py, the Defender rollup in
app/connectors/defender.py, reconcile); the asset page's Endpoint software and posture card; and Scalability Contract
#1: every device connector declares ``provides`` and ``coverage_role``, and coverage gaps and the rollup read only that.

Core's tests. Those that need ee/ are in ee/tests/test_business_apps_software_posture.py.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from lxml.html import document_fromstring
from sqlalchemy.exc import IntegrityError

from app.connectors.base import ConnectorError, DiscoveredDevice, SoftwarePosture
from app.connectors.reconcile import execute_sync
from app.connectors.services import software_catalogue, software_posture as sp
from app.models import (
    AuditEvent, BusinessApplication, BusinessApplicationAsset, BusinessApplicationContract, ClassificationLevel,
    Company, DeviceSoftwarePosture, Integration, SoftwareDecision, Supplier, User, today_utc,
)
from app.platform.services import nav
from app.register.services import business_apps as rules
from tests.html_query import one, text as node_text  # noqa: F401


def _second_company(db) -> Company:
    other = Company(name="Second Ltd", name_key="second ltd")
    db.add(other)
    db.commit()
    return other


def _first_company(db) -> Company:
    return db.query(Company).order_by(Company.id).first()


# ------------------------------------------------------------------ business applications: model and service
def test_name_is_unique_per_company_and_entra_id_too(db):
    other = _second_company(db)
    first = _first_company(db)
    db.add_all([BusinessApplication(name=" Payroll ", company_id=first.id, entra_app_id="abc"),
                BusinessApplication(name="payroll", company_id=other.id, entra_app_id="abc")])
    db.commit()  # the same name and Entra app in two companies never collide
    assert {a.name for a in db.query(BusinessApplication)} == {"Payroll", "payroll"}
    db.add(BusinessApplication(name="PAYROLL", company_id=first.id))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(BusinessApplication(name="Other", company_id=first.id, entra_app_id="abc"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_new_application_gets_the_first_company(db):
    app = BusinessApplication(name="CRM")
    db.add(app)
    db.commit()
    assert app.company_id == _first_company(db).id


def test_links_never_cross_companies(db, make_asset, make_contract):
    other = _second_company(db)
    app = BusinessApplication(name="CRM")
    db.add(app)
    db.commit()
    mine, theirs = make_contract(name="Mine"), make_contract(name="Theirs", company_id=other.id)
    server, foreign = make_asset(name="srv"), make_asset(name="their-srv", company_id=other.id)
    assert rules.link_contract(db, app, mine) is True
    assert rules.link_contract(db, app, mine) is False  # already linked
    assert rules.link_asset(db, app, server) is True
    with pytest.raises(rules.CompanyMismatch):
        rules.link_contract(db, app, theirs)
    with pytest.raises(rules.CompanyMismatch):
        rules.link_asset(db, app, foreign)
    db.commit()
    assert db.query(BusinessApplicationContract).count() == 1
    assert db.query(BusinessApplicationAsset).count() == 1


def test_governance_flags(db, make_contract):
    today = today_utc()
    no_dpa = Supplier(name="Cheap SaaS", dpa_in_place=False)
    dpa = Supplier(name="Good SaaS", dpa_in_place=True)
    db.add_all([no_dpa, dpa])
    db.commit()
    owner = db.query(User).filter_by(email="admin@example.test").one()
    level = db.query(ClassificationLevel).order_by(ClassificationLevel.rank).first()
    bare = BusinessApplication(name="Bare")
    risky = BusinessApplication(name="Risky", processes_pii=True, supplier_id=no_dpa.id, owner_id=owner.id,
                                data_classification=level.name)
    fine = BusinessApplication(name="Fine", processes_pii=True, supplier_id=dpa.id, owner_id=owner.id,
                               data_classification=level.name)
    db.add_all([bare, risky, fine])
    db.commit()
    rules.link_contract(db, fine, make_contract(name="Ending", end_date=today + timedelta(days=30)))
    rules.link_contract(db, risky, make_contract(name="Renewed", end_date=today + timedelta(days=10),
                                                 status="renewed"))  # closed: not expiring
    rules.link_contract(db, risky, make_contract(name="Far", end_date=today + timedelta(days=400)))
    db.commit()
    expiring = rules.expiring_ids(db, [bare.id, risky.id, fine.id], today)
    assert rules.flags_for(bare, expiring) == ["unowned", "unclassified"]
    assert rules.flags_for(risky, expiring) == ["pii_no_dpa"]
    assert rules.flags_for(fine, expiring) == ["expiring"]
    assert rules.flag_counts(db, today) == {"unowned": 1, "unclassified": 1, "pii_no_dpa": 1, "expiring": 1}
    for flag, name in (("unowned", "Bare"), ("pii_no_dpa", "Risky"), ("expiring", "Fine")):
        query = rules.apply_filters(db.query(BusinessApplication), rules.Filters(flag=flag), today)
        assert [a.name for a in query] == [name]


def test_form_validation(db):
    app = BusinessApplication()
    errors = rules.apply_form(db, app, {"name": "", "status": "zombie", "hosting_type": "mars", "criticality": "9",
                                        "owner_id": "999999", "data_classification": "Nope",
                                        "entra_app_id": "x" * 65})
    fields = {e.field for e in errors}
    assert fields == {"name", "status", "hosting_type", "criticality", "owner_id", "data_classification",
                      "entra_app_id"}


# ------------------------------------------------------------------ business applications: pages
def test_create_link_and_read_a_business_application(admin_client, db, make_asset, make_contract):
    supplier = Supplier(name="HR Cloud", dpa_in_place=False)
    db.add(supplier)
    db.commit()
    owner = db.query(User).filter_by(email="admin@example.test").one()
    level = db.query(ClassificationLevel).order_by(ClassificationLevel.rank).first()
    page = admin_client.get("/business-apps/new")
    assert page.status_code == 200 and "New business application" in page.text
    resp = admin_client.post("/business-apps/new", data={
        "csrf_token": admin_client.csrf_token, "name": "HR system", "status": "active", "hosting_type": "saas",
        "owner_id": str(owner.id), "supplier_id": str(supplier.id), "criticality": "3", "confidentiality": "4",
        "integrity": "3", "availability": "2", "data_classification": level.name, "processes_pii": "on",
        "entra_app_id": "ABC-123"})
    assert resp.status_code == 303
    app = db.query(BusinessApplication).filter_by(name="HR system").one()
    assert (app.hosting_type, app.criticality, app.confidentiality, app.processes_pii, app.entra_app_id) == \
        ("saas", 3, 4, True, "abc-123")
    assert db.query(AuditEvent).filter_by(entity_type="business_application", action="create").count() == 1

    contract = make_contract(name="HR licence", end_date=today_utc() + timedelta(days=20))
    server = make_asset(name="hr-db", category="hardware")
    assert admin_client.post(f"/business-apps/{app.id}/contracts", data={
        "csrf_token": admin_client.csrf_token, "contract_id": str(contract.id)}).status_code == 303
    assert admin_client.post(f"/business-apps/{app.id}/assets", data={
        "csrf_token": admin_client.csrf_token, "asset_id": str(server.id)}).status_code == 303
    detail = admin_client.get(f"/business-apps/{app.id}").text
    assert "HR licence" in detail and server.asset_tag in detail
    assert "PII, supplier missing DPA" in detail and "Expiring contract" in detail and "No DPA on record" in detail

    assert admin_client.post(f"/business-apps/{app.id}/confirm-owner",
                             data={"csrf_token": admin_client.csrf_token}).status_code == 303
    db.expire_all()
    assert db.get(BusinessApplication, app.id).last_owner_confirmed_at is not None

    listing = admin_client.get("/business-apps?flag=pii_no_dpa").text
    assert "HR system" in listing
    assert "HR system" not in admin_client.get("/business-apps?flag=unowned").text
    assert "HR system" in admin_client.get("/business-apps?q=hr&status=active&hosting=saas").text
    assert "HR system" not in admin_client.get("/business-apps?hosting=on_prem").text

    edit = admin_client.post(f"/business-apps/{app.id}/edit", data={
        "csrf_token": admin_client.csrf_token, "name": "HR system", "status": "retiring", "owner_id": "",
        "data_classification": ""})
    assert edit.status_code == 303
    db.expire_all()
    app = db.get(BusinessApplication, app.id)
    assert app.status == "retiring" and app.is_unowned and app.is_unclassified

    link = db.query(BusinessApplicationContract).one()
    assert admin_client.post(f"/business-apps/{app.id}/contracts/{link.id}/delete",
                             data={"csrf_token": admin_client.csrf_token}).status_code == 303
    assert admin_client.post(f"/business-apps/{app.id}/delete",
                             data={"csrf_token": admin_client.csrf_token}).status_code == 303
    assert db.query(BusinessApplication).count() == 0
    assert db.query(BusinessApplicationAsset).count() == 0  # links go with it; the asset stays
    assert db.get(type(server), server.id) is not None


def test_a_link_to_another_company_is_refused_on_the_page(admin_client, db, make_asset):
    other = _second_company(db)
    app = BusinessApplication(name="CRM")
    db.add(app)
    db.commit()
    foreign = make_asset(name="their-srv", company_id=other.id)
    resp = admin_client.post(f"/business-apps/{app.id}/assets", data={
        "csrf_token": admin_client.csrf_token, "asset_id": str(foreign.id)})
    assert resp.status_code == 400 and "another company" in resp.text
    assert db.query(BusinessApplicationAsset).count() == 0


def test_an_invalid_form_is_shown_again(admin_client):
    resp = admin_client.post("/business-apps/new", data={"csrf_token": admin_client.csrf_token, "name": ""})
    assert resp.status_code == 400 and "Name is required." in resp.text


def test_empty_list_page(admin_client):
    page = admin_client.get("/business-apps")
    assert page.status_code == 200 and "No business applications yet" in page.text


# ------------------------------------------------------------------ navigation
def _inventory_labels() -> list[str]:
    group = next(g for g in nav.GROUPS if g.key == "inventory")
    return [item.label for item in group.items]


def test_business_apps_sit_in_the_inventory_pillar_apart_from_software():
    labels = _inventory_labels()
    assert "Business apps" in labels
    item = next(i for g in nav.GROUPS for i in g.items if i.label == "Business apps")
    assert item.href == "/business-apps" and item.keys == ("business_apps",) and item.nest == 0
    # Installed software stays an asset area under All assets, a separate line.
    assert labels.index("All assets") < labels.index("Software") < labels.index("Business apps") < labels.index("People")


def test_the_inventory_panel_shows_business_apps(admin_client):
    page = admin_client.get("/business-apps").text
    panel = one(document_fromstring(page).xpath("//nav[@id='panel-nav']"), "inventory panel")
    link = one(panel.xpath(".//a[@href='/business-apps']"), "business apps link")
    assert node_text(link) == "Business apps" and link.get("aria-current") == "page"


def test_unapproved_titles_come_from_denied_requests(db):
    first = _first_company(db)
    db.add_all([
        SoftwareDecision(company_id=first.id, product=software_catalogue.product_key("", "Torrent Client"),
                         title=" Torrent  Client ", publisher="", decision="denied", needs_review=False,
                         pre_install=True),
        SoftwareDecision(company_id=first.id, product=software_catalogue.product_key("Old Vendor", "Zoom"),
                         title="Zoom", publisher="Old Vendor", decision="denied", needs_review=False,
                         pre_install=True),
        SoftwareDecision(company_id=first.id, product=software_catalogue.product_key("Zoom Video", "zoom"),
                         title="zoom", publisher="Zoom Video", decision="approved", needs_review=False,
                         pre_install=True),
    ])
    db.commit()
    assert sp.unapproved_titles(db) == frozenset({"torrent client"})


# ------------------------------------------------------------------ reconcile
class _FakeDefender:
    provides_software = True
    inventory_complete = True

    def __init__(self, devices, software, posture=None, error=None):
        self.devices, self.software, self.posture, self.error = devices, software, posture, error
        self.secrets = {"client_secret": "very-secret"}
        self.unapproved_titles = frozenset()

    def fetch_devices(self):
        return iter(self.devices)

    def fetch_software(self):
        return iter(self.software)

    def fetch_security_counts(self):
        return None

    def fetch_software_posture(self):
        if self.error:
            raise ConnectorError(self.error)
        return self.posture


def test_a_tool_without_the_capability_stores_no_rollup(db):
    integration = Integration(kind="intune", enabled=True, settings={})
    db.add(integration)
    db.commit()
    dev = DiscoveredDevice(source="intune", external_id="i-1", hostname="pc2", serial_number="S2")
    fake = _FakeDefender([dev], [], {"i-1": SoftwarePosture(9, 9, 9, [], None)})
    fake.provides_software = False
    assert execute_sync(db, integration, fake, "test").status == "ok"
    assert db.query(DeviceSoftwarePosture).count() == 0


def test_asset_page_without_posture_tools_has_no_card(admin_client, make_asset):
    a = make_asset(name="plain")
    assert "Endpoint software and posture" not in admin_client.get(f"/assets/{a.id}").text
