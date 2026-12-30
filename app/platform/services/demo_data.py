"""``python -m app.cli demo-data load``: fill an empty register with the demo organisation.

Harbourside Logistics Ltd (app/platform/services/demo_org.py): 60 people in nine teams, eight locations (including two
stockrooms and Azure UK South), 20 suppliers, 24 contracts, 12 business applications, eight business services, Azure
cloud resources (subscription, resource groups, VNet, private endpoint, App Services, SQL DB, Key Vault and storage),
about 310 assets, Intune/Defender/vCenter/Tenable/Azure connections, observed server connections (both accepted and
pending review), Microsoft 365 tenant data (accounts, licences, admin roles, enterprise apps, AI agents, mailboxes,
SharePoint sites), software decisions, supplier portfolios, software-to-application links, software requests, full
lifecycle workflows (check-outs, repairs, moves, disposal batches, stockrooms, stock-takes, warranty lookups), tags
and tag rules, custom fields, saved filters, coverage & email alerts, custom roles, service accounts, discussions
across all record types, owner confirmations, multi-month trend history, a rich multi-hop relationship graph, a sealed
audit chain and the governance inbox.

Rules:
- The register must be empty: no asset, contract, business application or connection, and no People import set up.
  A demo is loaded once into a fresh database; there is no "remove" (drop the database to start again).
- The people, Microsoft 365 data, connector records and Defender observed server connections come through the
  register's own imports and syncs, fed by app/platform/services/demo_backend.py, so every page reads them exactly as
  it reads a real tenant's. Only what no import writes (places, suppliers, contracts, applications, business services,
  the register's own asset records, lifecycle records, governance config, discussions, confirmations and back-dated
  history) is written here.
- The connections it makes carry ``demo_backend.DEMO_FLAG`` and the People import names the demo tenant, so "Sync now",
  "Import now" and the nightly jobs replay the demo instead of calling a vendor with invented credentials.
- One database transaction for the whole load (#1004). The imports and syncs save as they go, but only to savepoints
  inside it, so a load that fails or is stopped leaves the register as empty as it found it and can be run again.
- Only what the licence covers. Every record that belongs to a paid module is left out without it: Assizio Core gets
  the free register, Intune and licences, and Intune's discovered apps are its only evidence of installed software.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import delete, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app import constants
from app.models import (
    AlertList,
    AlertListPerson,
    Asset,
    AssetCheckout,
    AssetConfirmation,
    AssetDailyFact,
    AssetLink,
    AssetMove,
    AssetRepair,
    AssetStageChange,
    AssetTag,
    BusinessApplication,
    BusinessApplicationAsset,
    BusinessApplicationContract,
    BusinessService,
    CheckoutTerms,
    Comment,
    Company,
    Contract,
    ContractAsset,
    CoverageAlert,
    CoverageAlertExclusion,
    CoverageAlertPerson,
    CoverageAlertTeam,
    CoverageGap,
    CustomField,
    CustomRole,
    DeviceSecurity,
    DeviceSecurityHistory,
    DeviceSoftwarePosture,
    DeviceSoftwarePostureHistory,
    DisposalBatch,
    DisposalEvidence,
    EntityLink,
    Integration,
    IntegrationRun,
    LicenceProduct,
    Location,
    ObservedConnection,
    ServiceAccount,
    SignInAccount,
    SoftwareRequest,
    SoftwareReview,
    SourceRecord,
    StockLevel,
    StockTake,
    StockTakeItem,
    Supplier,
    Team,
    User,
    WarrantyLookup,
    today_utc,
    utcnow,
)
from app.platform.services import demo_backend, demo_org, lock_ids
from app.platform.services.demo_org import Org
from app.platform.services.entitlements import INTELLIGENCE, EntitlementState

log = logging.getLogger(__name__)
SETTING = demo_backend.SETTING
HISTORY_WEEKS = 52
DAILY_FACT_WEEKS = 13


class DemoError(Exception):
    """The demo could not be loaded; the message says why in words for the command line."""


class AlreadyLoaded(DemoError):
    """This register holds a finished demo, so there is nothing left to do."""


@dataclass
class Summary:
    counts: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def _check_empty(db: Session) -> None:
    from app.platform.services import app_settings
    from app.register.services import teams

    if app_settings.get(db, SETTING, None):
        raise AlreadyLoaded("The demo is already loaded.")
    busy = [label for label, model in (("assets", Asset), ("contracts", Contract),
                                       ("business applications", BusinessApplication), ("connections", Integration))
            if db.query(model.id).first() is not None]
    if teams.directory_config(db).tenant_id:
        busy.append("a People import connection")
    if busy:
        raise DemoError("The register is not empty (it has " + ", ".join(busy) + "). Load the demo into a fresh "
                        "database.")


def _at(day: date, hour: int = 9) -> datetime:
    return datetime.combine(day, time(hour, 0))


def _ok(result, what: str) -> str:
    if not getattr(result, "ok", False):
        raise DemoError(f"{what} failed: {getattr(result, 'message', '')}")
    return getattr(result, "message", "")


_DEPT_COST_CENTRE = {
    "Leadership": "CC-100 Leadership",
    "Finance": "CC-200 Finance",
    "Operations": "CC-300 Operations & Fleet",
    "Customer Service": "CC-300 Operations & Fleet",
    "Warehouse": "CC-400 Bristol Warehouse",
    "IT": "CC-500 IT & Infrastructure",
    "HR": "CC-100 Leadership",
    "Sales": "CC-600 Sales & Marketing",
    "Marketing": "CC-600 Sales & Marketing",
}


class _Loader:
    def __init__(self, app, sessions: Callable[[], Session], db: Session, org: Org, actor: str,
                 licence: EntitlementState):
        self.app, self.sessions, self.db, self.org, self.actor = app, sessions, db, org, actor
        self.licence = licence
        self.intelligence = licence.can_write(INTELLIGENCE)
        self.key = app.state.settings.encryption_key
        self.summary = Summary()
        self.ms = demo_backend.MicrosoftDemo(org)
        self.users: dict[str, User] = {}
        self.assets: dict[str, Asset] = {}
        self.suppliers: dict[str, Supplier] = {}
        self.locations: dict[str, Location] = {}
        self.teams: dict[str, Team] = {}
        self.contracts: dict[str, Contract] = {}
        self.apps: dict[str, BusinessApplication] = {}
        self.services: dict[str, BusinessService] = {}

    def _company_id(self) -> int:
        return int(self.db.query(Company.id).order_by(Company.id).scalar())

    def _user_id(self, email: str | None) -> int | None:
        user = self.users.get((email or "").lower())
        return user.id if user else None

    def _by_title(self, title: str) -> str:
        return next(p.email for p in self.org.people if not p.guest and p.title == title)

    # ------------------------------------------------------------------ stages
    def people(self) -> None:
        from app.register.services import teams

        company = self.db.query(Company).order_by(Company.id).first()
        company.name, company.name_key = demo_org.COMPANY, demo_org.COMPANY.lower()
        # The People import skips a switched-off account it has not met, so the leaver is in the register first, as
        # he would be after years of imports; the import then records his account as switched off.
        leaver = next(p for p in self.org.people if not p.enabled and not p.guest)
        self.db.add(User(email=leaver.email, display_name=leaver.name, department=leaver.department,
                         description=leaver.title, is_active=True,
                         entra_tenant_id=demo_org.TENANT_ID, entra_object_id=leaver.oid))
        self.db.flush()
        errors = teams.save_directory(self.db, self.key, {"tenant_id": demo_org.TENANT_ID,
                                                          "client_id": demo_org.CLIENT_ID,
                                                          "client_secret": demo_org.SECRET}, self.actor)
        if errors:
            raise DemoError(" ".join(errors))
        self.summary.notes.append("People import: " + _ok(teams.import_from_entra(
            self.db, self.key, self.actor, client_factory=self.ms.client), "The People import"))
        self.db.flush()
        self._load_people()
        titles = {p.email: p.title for p in self.org.people}
        for email, user in self.users.items():
            if email in titles and not user.description:
                user.description = titles[email]
        self.db.commit()

    def _load_people(self) -> None:
        self.users = {u.email.lower(): u for u in self.db.query(User)}
        self.teams = {t.name: t for t in self.db.query(Team)}

    def places(self) -> None:
        today = self.org.today
        for row in self.org.locations:
            self.locations[row["name"]] = Location(
                name=row["name"], kind=row["kind"], address=row["address"],
                is_stockroom=bool(row.get("is_stockroom")))
        for s in self.org.suppliers:
            self.suppliers[s["name"]] = Supplier(
                name=s["name"], website=s["website"], country=s["country"], criticality=s["criticality"],
                processes_personal_data=s["pii"], dpa_in_place=s["dpa"], certifications=s["certifications"],
                review_outcome=s["review"], last_review_date=today - timedelta(days=200),
                next_review_date=today + timedelta(days=165 if s["dpa"] else -10),
                privacy_url=s["website"] + "/privacy",
                trust_url=(s["website"] + "/trust") if s["certifications"] else None)
        for cf in self.org.governance.get("custom_fields", ()):
            if self.db.get(CustomField, cf["key"]) is None:
                self.db.add(CustomField(
                    key=cf["key"], label=cf["label"], type=cf["type"], categories=list(cf["categories"]),
                    required=False, help_text=cf["help_text"], choices=list(cf["choices"]),
                    rank=cf["rank"], is_active=True))
        self.db.add_all(list(self.locations.values()) + list(self.suppliers.values()))
        self.db.commit()

    def _custom_attrs(self, dept: str | None, category: str, crit: int, key: str) -> dict:
        custom: dict[str, object] = {}
        cc = _DEPT_COST_CENTRE.get(dept or "")
        if cc:
            custom["cost_centre"] = cc
        if category in ("hardware", "virtual", "cloud_service"):
            if category == "virtual" or key.startswith(("esxi:", "san:")):
                custom["backup_tier"] = "Tier 1 (Hourly)" if crit >= 4 else "Tier 2 (Nightly)"
            elif category == "cloud_service":
                custom["backup_tier"] = "Tier 2 (Nightly)"
            elif key.startswith(("fw:", "core:", "sw:")):
                custom["backup_tier"] = "Tier 3 (Weekly)"
        if crit >= 3 or key.startswith(("data:", "cert:", "svc:")):
            custom["iso_scope"] = "yes"
        return {"custom": custom} if custom else {}

    def register(self) -> None:
        from app.platform.services import modules
        from app.register.services.assets import next_asset_tag

        org, today = self.org, self.org.today
        company_id = self._company_id()
        for d in org.devices:
            person = self.users.get((d.assigned_to or "").lower())
            crit = d.criticality or 1
            dept = person.department if person else d.owner_group
            if d.classification == "__default__":
                cls: str | None = "Confidential" if d.contains_personal_data else "Internal"
            else:
                cls = d.classification
            if d.stage_changed_days_ago is not None:
                stage_at = _at(today - timedelta(days=d.stage_changed_days_ago))
            else:
                stage_at = _at(d.disposal_date or (d.purchase_date + timedelta(days=7)))
            attrs = dict(d.attributes or {})
            attrs.update(self._custom_attrs(dept, d.category, crit, d.key))
            asset = Asset(
                asset_tag=next_asset_tag(self.db, d.category), name=d.name, category=d.category, subtype=d.subtype,
                description=d.notes, owner_id=self._user_id(d.owner), custodian_id=self._user_id(d.custodian),
                assigned_user_id=person.id if person else None, owner_group=d.owner_group,
                department=dept, classification=cls, criticality=crit,
                confidentiality=min(4, crit + (1 if d.contains_personal_data else 0)), integrity=crit,
                availability=crit, contains_personal_data=d.contains_personal_data,
                lifecycle_stage=d.lifecycle_stage, location_id=self.locations[d.location].id,
                supplier_id=self.suppliers[d.supplier].id if d.supplier else None, purchase_date=d.purchase_date,
                purchase_cost=Decimal(str(d.purchase_cost)) if d.purchase_cost else None, currency="GBP",
                purchase_order=f"PO-{20000 + len(self.assets)}" if d.purchase_cost else None,
                deployed_date=d.purchase_date + timedelta(days=7) if d.lifecycle_stage not in ("planned", "ordered") else None,
                warranty_start=d.purchase_date if d.warranty_end else None, warranty_end=d.warranty_end,
                support_end=d.support_end, end_of_life=d.end_of_life, disposal_date=d.disposal_date,
                disposal_method=d.disposal_method,
                disposal_evidence=f"WEEE-{d.serial}" if d.disposal_date and d.key != "old:1" else None,
                serial_number=d.serial, hostname=d.hostname, entra_device_id=d.entra_device_id,
                manufacturer=d.manufacturer, model=d.model, os_name=d.os_name, os_version=d.os_version,
                ip_addresses=[d.ip] if d.ip else None,
                next_review=today + timedelta(days=(len(self.assets) * 7) % 200 - 20), notes=None,
                attributes=attrs, stage_changed_at=stage_at, created_at=_at(d.purchase_date), source="manual")
            self.assets[d.key] = asset
            self.db.add(asset)
        for row in org.other_assets:
            crit = row.get("criticality") or 2
            attrs = self._custom_attrs("IT", row["category"], crit, row["key"])
            asset = Asset(
                asset_tag=next_asset_tag(self.db, row["category"]), name=row["name"], category=row["category"],
                subtype=row.get("subtype"), description=row.get("notes"), owner_id=self._user_id(row.get("owner")),
                classification="Confidential" if row.get("contains_personal_data") else "Internal",
                criticality=crit, confidentiality=crit, integrity=crit, availability=crit,
                contains_personal_data=bool(row.get("contains_personal_data")), lifecycle_stage="in_use",
                location_id=self.locations[row["location"]].id if row.get("location") else None,
                supplier_id=self.suppliers[row["supplier"]].id if row.get("supplier") else None,
                hostname=row.get("hostname"), end_of_life=row.get("end_of_life"), attributes=attrs,
                stage_changed_at=_at(today - timedelta(days=500)),
                created_at=_at(today - timedelta(days=500)), source="manual")
            self.assets[row["key"]] = asset
            self.db.add(asset)
        self.db.flush()

        for c in org.contracts:
            # A contract mirrored from Freshservice, a paid connection, is an ordinary contract without it.
            src_sys = (self.intelligence and c.get("source_system")) or "manual"
            contract = Contract(
                name=c["name"], kind=c["kind"], reference=f"HSL-{c['key'].upper()}",
                supplier_id=self.suppliers[c["supplier"]].id if c["supplier"] else None,
                owner_id=self._user_id(c["owner"]), start_date=c["start"], end_date=c["end"],
                notice_days=c["notice"], auto_renew=c["auto"], annual_cost=Decimal(c["cost"]), currency="GBP",
                status="lapsed" if c["end"] < today else ("in_review" if (c["end"] - today).days <= 20 else
                                                         "upcoming"),
                source_system=src_sys, external_id=c.get("external_id") if src_sys != "manual" else None,
                external_url=c.get("external_url") if src_sys != "manual" else None,
                sync_status="active", last_synced_at=utcnow() if src_sys != "manual" else None,
                created_at=_at(c["start"]))
            self.contracts[c["key"]] = contract
            self.db.add(contract)
        self.db.flush()
        for c in org.contracts:
            for key, asset in self.assets.items():
                if c["covers"] and key.startswith(c["covers"]) and asset.lifecycle_stage in ("in_use", "in_repair"):
                    self.db.add(ContractAsset(contract_id=self.contracts[c["key"]].id, asset_id=asset.id))

        for a in org.apps:
            confirmed_days = a.get("confirmed_days_ago", 40)
            app_ = BusinessApplication(
                name=a["name"], description=a["description"], status="active", hosting_type=a["hosting"],
                owner_id=self._user_id(a["owner"]), owner_team_id=self.teams[a["team"]].id
                if a["team"] in self.teams else None, criticality=a["crit"], confidentiality=a["crit"],
                integrity=a["crit"], availability=a["crit"], processes_pii=a["pii"], data_classification=a["cls"],
                entra_app_id=a.get("entra"), supplier_id=self.suppliers[a["supplier"]].id if a["supplier"] else None,
                last_owner_confirmed_at=_at(today - timedelta(days=confirmed_days)))
            self.db.add(app_)
            self.db.flush()
            self.apps[a["key"]] = app_
            for key in a["contracts"]:
                self.db.add(BusinessApplicationContract(application_id=app_.id, contract_id=self.contracts[key].id))
            for key in a["assets"]:
                self.db.add(BusinessApplicationAsset(application_id=app_.id, asset_id=self.assets[key].id))

        # Business services & their supports edges (#186).
        now = _at(today - timedelta(days=30), 10)
        for s in org.services if self.intelligence else ():
            svc = BusinessService(
                company_id=company_id, name=s["name"], name_key=s["name"].strip().lower(),
                description=s["description"], status=s["status"],
                owner_id=self._user_id(s["owner"]),
                owner_team_id=self.teams[s["team"]].id if s["team"] in self.teams else None,
                criticality=s["criticality"], rto_minutes=s["rto"], rpo_minutes=s["rpo"], mtd_minutes=s["mtd"],
                bia_reviewed_on=s["bia_reviewed"], bia_next_review=s["bia_next"],
                last_recovery_test=s["last_test"], continuity_plan_url=s["plan_url"],
                last_owner_confirmed_at=_at(today - timedelta(days=45)) if s["status"] == "live" else None)
            self.db.add(svc)
            self.db.flush()
            self.services[s["key"]] = svc
            for sup_kind, sup_key in s["supporters"]:
                sup_id = self._resolve_ref(sup_kind, sup_key)
                if sup_id is not None:
                    self._add_edge(company_id, sup_kind, sup_id, "business_service", svc.id, "supports", now)

        self._write_dependencies()
        modules.save(self.db, {k: self.licence.can_write(m.entitlement) for k, m in modules.MODULES.items()}, self.actor)
        self.db.commit()
        self.summary.counts.update(
            register_assets=len(self.assets), contracts=len(self.contracts),
            business_apps=len(org.apps), business_services=len(self.services), suppliers=len(self.suppliers))

    def _resolve_ref(self, kind: str, key: str) -> int | None:
        if kind in ("asset", "certificate"):
            row = self.assets.get(key)
            return row.id if row is not None else None
        if kind == "business_app":
            row = self.apps.get(key)
            return row.id if row is not None else None
        if kind == "business_service":
            row = self.services.get(key)
            return row.id if row is not None else None
        if kind == "contract":
            row = self.contracts.get(key)
            return row.id if row is not None else None
        if kind == "team":
            row = self.teams.get(key)
            return row.id if row is not None else None
        if kind == "supplier":
            row = self.suppliers.get(key)
            return row.id if row is not None else None
        if kind == "location":
            row = self.locations.get(key)
            return row.id if row is not None else None
        if kind == "person":
            return self._user_id(key)
        return None

    def _add_edge(self, company_id: int, src_type: str, src_id: int, dst_type: str, dst_id: int,
                  rel: str, seen_at: datetime, *, origin: str = constants.EDGE_ORIGIN_MANUAL,
                  confidence: float = 1.0, metadata: dict | None = None) -> None:
        if not self.intelligence:
            return  # the relationship graph belongs to Assizio Intelligence
        self.db.execute(pg_insert(EntityLink).values(
            company_id=company_id, source_type=src_type, source_id=src_id,
            target_type=dst_type, target_id=dst_id, relationship_type=rel,
            origin=origin, confidence=confidence, metadata_json=metadata,
            first_seen_at=seen_at, last_seen_at=seen_at, status="active", miss_count=0,
        ).on_conflict_do_nothing(constraint="uq_entity_links_edge"))

    def _write_dependencies(self) -> None:
        if not self.org.dependencies:
            return
        company_id = self._company_id()
        now = _at(self.org.today - timedelta(days=30), 10)
        seen_asset_links: set[tuple[int, int, str]] = set()
        for src_kind, src_key, dst_kind, dst_key, rel in self.org.dependencies:
            src_id = self._resolve_ref(src_kind, src_key)
            dst_id = self._resolve_ref(dst_kind, dst_key)
            if src_id is None or dst_id is None or (src_kind == dst_kind and src_id == dst_id):
                continue
            self._add_edge(company_id, src_kind, src_id, dst_kind, dst_id, rel, now)
            if src_kind == "asset" and dst_kind == "asset" and rel == "depends_on":
                pair = (src_id, dst_id, "depends_on")
                if pair not in seen_asset_links:
                    seen_asset_links.add(pair)
                    self.db.add(AssetLink(from_asset_id=src_id, to_asset_id=dst_id, relation="depends_on"))

    def connectors(self) -> None:
        from app.connectors import registry
        from app.connectors.reconcile import execute_sync
        from app.platform.services import entitlements

        box = self.app.state.secret_box
        if box is None:
            raise DemoError("ENCRYPTION_KEY is not set, so the demo connections cannot be saved.")
        company_id = self._company_id()
        available = registry._all_classes()
        for kind in demo_backend.DEMO_KINDS:
            if kind not in available or not entitlements.connector_allowed(self.licence, kind, write=True):
                continue
            cls = registry.get_connector_class(kind)
            settings: dict = {demo_backend.DEMO_FLAG: True}
            secrets: dict = {}
            for spec in cls.fields:
                if spec.secret:
                    secrets[spec.key] = "demo-not-real"
                elif spec.choices:
                    settings[spec.key] = spec.choices[0]
                elif spec.required:
                    settings[spec.key] = {"tenant_id": demo_org.TENANT_ID, "client_id": demo_org.CLIENT_ID,
                                          "base_url": f"https://{demo_backend.VCENTER_HOST}",
                                          "username": "svc-assizio@vsphere.local"}.get(spec.key, "demo")
            if kind == "intune" and not self.intelligence:
                settings["discovered_apps"] = "yes"  # with Defender connected, its fuller inventory is used instead
            elif kind == "defender":
                settings["observe_connections"] = "yes"
            elif kind == "azure":
                settings["cloud_resources"] = "yes"
                settings["arc_servers"] = "no"
            label = registry.label(kind) if hasattr(registry, "label") else kind
            integration = Integration(kind=kind, name=label, name_key=label.lower(), company_id=company_id,
                                      enabled=True, settings=settings, secrets_encrypted=box.encrypt(secrets))
            self.db.add(integration)
            self.db.flush()
            # Two weeks of nightly runs before today's, so the connection pages and health show a history.
            for days in range(14, 0, -1):
                start = utcnow() - timedelta(days=days, hours=-2)
                self.db.add(IntegrationRun(integration_id=integration.id, started_at=start,
                                           finished_at=start + timedelta(minutes=2), status="ok", fetched=0))
            self.db.commit()
            connector = registry.build_connector(integration, box)
            with connector:
                run = execute_sync(self.db, integration, connector, actor=self.actor)
            if run is None or run.status != "ok":
                raise DemoError(f"The demo {kind} sync failed: {getattr(run, 'error', 'no run recorded')}")
            self.summary.notes.append(f"{kind}: fetched {run.fetched}, matched {run.updated}, created {run.created}")
            if kind == "azure":
                self._enrich_azure_resources(company_id)
            self.db.commit()
        if self.intelligence:
            self._load_observed_connections(company_id, box)
            self.db.commit()

    def _enrich_azure_resources(self, company_id: int) -> None:
        """Triage Azure cloud resource assets created by the Azure sync and link them to apps, contracts & on-prem."""
        from app.platform import extensions

        az_helper = extensions.load().capability("connectors.azure_helpers")
        az = self.org.azure
        if not az or not callable(az_helper):
            return
        az_mod = az_helper()
        it_lead = self._user_id(self._by_title("Head of IT"))
        infra = self._user_id(self._by_title("Infrastructure Engineer"))
        ms_id = self.suppliers["Microsoft"].id
        loc_id = self.locations["Azure UK South"].id
        azure_contract = self.contracts.get("azure-ea")
        meta_by_ext: dict[str, dict] = {
            f"sub:{az['subscription_id']}": {
                "key": "az:sub", "criticality": 4, "pii": True, "apps": (),
                "notes": "Primary production Azure subscription in UK South.",
            },
        }
        for rg in az["resource_groups"]:
            meta_by_ext[f"rg:{az['subscription_id']}/{rg['name']}"] = {
                "key": rg["key"], "criticality": rg["criticality"], "pii": rg["pii"], "apps": (),
                "notes": f"Azure resource group ({rg['name']}) in UK South.",
            }
        vnet = az["vnet"]
        meta_by_ext[az_mod._cloud_external_id(vnet["id"])] = {
            "key": vnet["key"], "criticality": vnet["criticality"], "pii": vnet["pii"], "apps": ("portal", "edi"),
            "notes": "Production hub VNet connected to Slough Data Centre via AZ-GW-01.",
        }
        for res in az["resources"] + az["private_endpoints"]:
            meta_by_ext[az_mod._cloud_external_id(res["id"])] = {
                "key": res["key"], "criticality": res["criticality"], "pii": res["pii"],
                "apps": res.get("apps", ()), "notes": res.get("notes"),
            }
        records = (self.db.query(SourceRecord, Asset)
                   .join(Asset, Asset.id == SourceRecord.asset_id)
                   .filter(SourceRecord.source == "azure", SourceRecord.external_id.in_(list(meta_by_ext))).all())
        for rec, asset in records:
            info = meta_by_ext[rec.external_id]
            crit = info["criticality"]
            asset.discovered = False
            asset.owner_id = it_lead
            asset.custodian_id = infra
            asset.owner_group = "IT"
            asset.department = "IT"
            asset.location_id = loc_id
            asset.supplier_id = ms_id
            asset.criticality = crit
            asset.confidentiality = min(4, crit + (1 if info["pii"] else 0))
            asset.integrity = crit
            asset.availability = crit
            asset.contains_personal_data = bool(info["pii"])
            asset.classification = "Confidential" if info["pii"] else "Internal"
            asset.description = info["notes"]
            attrs = dict(asset.attributes or {})
            attrs["custom"] = {"cost_centre": "CC-500 IT & Infrastructure",
                               "backup_tier": "Tier 1 (Hourly)", "iso_scope": "yes"}
            asset.attributes = attrs
            asset.created_at = _at(self.org.today - timedelta(days=400))
            asset.stage_changed_at = _at(self.org.today - timedelta(days=400))
            self.assets[info["key"]] = asset
            if azure_contract is not None:
                self.db.add(ContractAsset(contract_id=azure_contract.id, asset_id=asset.id))
            for app_key in info["apps"]:
                if app_key in self.apps:
                    self.db.add(BusinessApplicationAsset(application_id=self.apps[app_key].id, asset_id=asset.id))
        self.db.flush()

        # Cross-cloud dependencies bridging on-prem Slough DC & data assets into Azure UK South.
        now = _at(self.org.today - timedelta(days=25), 10)
        cross_cloud = [
            ("vm:WEB-01", "az:app-tracking"),
            ("vm:WEB-02", "az:app-tracking"),
            ("vm:EDI-01", "az:app-edi"),
            ("data:customers", "az:sqldb"),
            ("data:customers", "az:st-pod"),
        ]
        for src_key, dst_key in cross_cloud:
            src, dst = self.assets.get(src_key), self.assets.get(dst_key)
            if src is not None and dst is not None:
                self._add_edge(company_id, "asset", src.id, "asset", dst.id, "depends_on", now)
                self.db.add(AssetLink(from_asset_id=src.id, to_asset_id=dst.id, relation="depends_on"))

    def _load_observed_connections(self, company_id: int, box) -> None:
        from app.connectors.services import software_catalogue as catalogue
        from app.platform import extensions

        mods_fn = extensions.load().capability("observed.demo_modules")
        mods = mods_fn() if callable(mods_fn) else None
        if not mods:
            return
        oc, ledger = mods

        today = self.org.today
        # Run the real Defender hunting ingestion pipeline so pending & accepted pairs exist in observed_connections.
        oc.run_job(self.sessions, box, today=today)
        self.db.expire_all()

        # Promote the Defender relationship feed from observe-only to enabled so pending pairs appear in Suggestions.
        defender = self.db.query(Integration).filter(
            Integration.company_id == company_id, Integration.kind == "defender").first()
        it_email = self._by_title("Head of IT")
        it_uid = self._user_id(it_email)
        if defender is not None and it_uid:
            scope = catalogue.Scope(company_id, read=True, unrestricted=True, review=True, reconcile=True)
            sel = ledger.Selection(company_id, "defender", defender.id)
            try:
                plan = ledger.promotion_preview(self.db, scope, sel)
                ledger.enable(self.db, scope, sel, revision=plan.revision, actor_id=it_uid)
                self.db.flush()
            except ValueError as exc:
                log.warning("demo-data: could not promote Defender relationship feed: %s", exc)

        accepted = 0
        for obs in self.org.observed_connections:
            src, dst = self.assets.get(obs["src"]), self.assets.get(obs["dst"])
            if src is None or dst is None:
                continue
            state = obs["state"]
            if state == "pending":
                continue  # stays unreviewed so Governance Inbox shows a live Accept/Dismiss suggestion
            if state == "accepted":
                days = obs["days"]
                band = oc.band_for(days)
                meta = {
                    "origin": "defender", "band": band, "days_seen": days,
                    "ports": [obs["port"]], "processes": [obs["process"]],
                    "first_seen": (today - timedelta(days=days - 1)).isoformat(),
                    "last_seen": today.isoformat(), "connections": obs["count"],
                    "origins": ["defender"], "accepted_by": it_email,
                    "accepted_at": _at(today - timedelta(days=12), 14).isoformat(),
                }
                self._add_edge(company_id, "asset", src.id, "asset", dst.id, "depends_on",
                               _at(today, 6), origin="observed:defender",
                               confidence=oc.BAND_CONFIDENCE[band], metadata=meta)
                accepted += 1
            elif state == "fading":
                last_day = today - timedelta(days=obs.get("last_seen_days_ago", 38))
                first_day = last_day - timedelta(days=obs["days"] - 1)
                self.db.add(ObservedConnection(
                    company_id=company_id, source_asset_id=src.id, target_asset_id=dst.id,
                    port=obs["port"], protocol="tcp", process_name=obs["process"], origin="defender",
                    first_seen=first_day, last_seen=last_day,
                    seen_dates=[(last_day - timedelta(days=i)).isoformat() for i in range(obs["days"])],
                    days_seen=obs["days"], connection_count=obs["count"]))
                meta = {
                    "origin": "defender", "band": "medium", "days_seen": obs["days"],
                    "ports": [obs["port"]], "processes": [obs["process"]],
                    "first_seen": first_day.isoformat(), "last_seen": last_day.isoformat(),
                    "connections": obs["count"], "origins": ["defender"], "fading": True,
                    "accepted_by": it_email, "accepted_at": _at(first_day, 11).isoformat(),
                }
                self._add_edge(company_id, "asset", src.id, "asset", dst.id, "depends_on",
                               _at(last_day, 10), origin="observed:defender", confidence=0.35, metadata=meta)
                accepted += 1
        self.summary.counts["observed_accepted"] = accepted

    def software_decisions(self) -> None:
        """Software decisions, reviewed publisher portfolios, software-to-app links and software requests."""
        from app.connectors.services import software_catalogue as catalogue
        from app.connectors.services.software_inventory import digest
        from app.register.services import software_links, supplier_policy

        today = self.org.today
        company_id = self._company_id()
        scope = catalogue.Scope(company_id, read=True, unrestricted=True, review=True, reconcile=True)
        # title: (decision, days to next review, personal data, AI use, notes)
        plan = {
            "Microsoft 365 Apps for enterprise": ("approved", 200, "yes", "feature", "Copilot is licensed per person."),
            "Google Chrome": ("approved", 90, "no", "none", None),
            "Mozilla Firefox": ("approved", -21, "no", "none", "Review was due before the last audit."),
            "Zoom Workplace": ("approved", 25, "yes", "feature", "AI meeting summaries are off by default."),
            "Slack": ("approved", 300, "yes", "feature", None),
            "Microsoft Teams": ("approved", 120, "yes", "feature", None),
            "Adobe Acrobat Reader": ("approved", 60, "no", "feature", None),
            "Visual Studio Code": ("approved", 250, "no", "none", None),
            "Sage 200 Client": ("approved", 180, "yes", "none", "Finance workstation client for Sage 200."),
            "Veeam Backup & Replication": ("approved", 150, "yes", "none", "Server backup console on VEEAM-01."),
            "Java 8 Update 202": ("denied", None, None, None, "End of support. Replace with a supported runtime."),
            "Microsoft SQL Server 2016": ("denied", None, "yes", "none", "Extended support ended; upgrade booked."),
            "WinRAR": ("denied", None, "no", "none", "Use the archive tool built into Windows instead."),
            "Python 3.12": ("approved", 40, "no", "none", None),
        }
        sent_back = {"Python 3.12"}  # approved, then a mapping change sent it back for review
        # The catalogue refuses a decision on a product nothing reports, so the demo decides only on the products its own
        # connections found. On Core that is Intune's discovered apps, which leaves out what runs on servers.
        installed = {item.product for item in catalogue.evidence(self.db, scope)
                     if item.match != "unknown" and item.asset_id is not None}
        products = {title: key for vendor, title, _, _ in demo_backend.SOFTWARE
                    if (key := catalogue.product_key(vendor, title)) in installed}
        decided = 0
        for title, (decision, days, personal, ai, notes) in plan.items():
            if title not in products:
                continue
            row = catalogue.decide(self.db, scope, products[title], decision,
                                   next_review=today + timedelta(days=days) if days is not None else None,
                                   personal_data=personal, ai_use=ai, notes=notes, actor=self.actor)
            row.needs_review = title in sent_back
            decided += 1
        self.db.flush()

        # Reviewed Publisher -> Supplier links & Standing Rules / Overrides (supplier impact & portfolio pages).
        publisher_plans = [
            ("Microsoft Corporation", "Microsoft", "approved",
             "Approved core enterprise vendor under Microsoft EA.",
             [("Microsoft SQL Server 2016", "denied", "End of support on WMS-DB-01; migrate to SQL Server 2022.")]),
            ("Google LLC", "Google", "approved", "Approved standard browser vendor.", []),
            ("Adobe", "Adobe", "approved", "Approved PDF reader vendor.", []),
            ("Zoom Video Communications", "Zoom Video Communications", "conditional",
             "Approved with AI meeting summaries disabled by default.", []),
            ("Sage", "Sage", "approved", "Approved finance suite vendor under Sage 200 licence.", []),
        ]
        for pub_name, sup_name, standing_outcome, reason, overrides in publisher_plans:
            pub_key = digest(catalogue.normal(pub_name))
            supplier = self.suppliers.get(sup_name)
            if supplier is None:
                continue
            profiles = supplier_policy.directory(self.db, scope, history=False)
            profile = next((p for p in profiles.values() if pub_key in p.publishers), None)
            if profile is None:
                continue
            supplier_policy.link(self.db, scope, pub_key, supplier.id, "publisher",
                                 actor=self.actor, reason=reason, version=profile.version)
            profiles = supplier_policy.directory(self.db, scope, history=False)
            profile = next(p for p in profiles.values() if pub_key in p.publishers)
            decide_kwargs = {}
            if standing_outcome == "conditional":
                decide_kwargs = {
                    "conditions": "AI meeting summaries and third-party recording apps must remain disabled by policy.",
                    "owner": self.actor,
                    "review_date": (today + timedelta(days=180)).isoformat(),
                }
            supplier_policy.decide(self.db, scope, profile.key, "internal", "installed", actor=self.actor,
                                   reason=reason, version=profile.version, mode="standing",
                                   outcome=standing_outcome, products=[], apply=True, **decide_kwargs)
            for prod_title, prod_outcome, prod_reason in overrides:
                profiles = supplier_policy.directory(self.db, scope, history=False)
                profile = next(p for p in profiles.values() if pub_key in p.publishers)
                prod = next((item for item in profile.products if item.title == prod_title), None)
                if prod is not None:
                    supplier_policy.decide(self.db, scope, profile.key, "internal", "installed", actor=self.actor,
                                           reason=prod_reason, version=profile.version, mode="product",
                                           outcome=prod_outcome, products=[prod.key], apply=True)

        # Link installed software products to Business Applications for Supplier -> Product -> App -> Service impact!
        app_product_links = [
            ("Microsoft 365 Apps for enterprise", "m365"),
            ("Sage 200 Client", "sage"),
            ("Veeam Backup & Replication", "backup"),
            ("Microsoft SQL Server 2016", "wms"),
        ]
        for prod_title, app_key in app_product_links:
            if prod_title in products and app_key in self.apps:
                software_links.change(self.db, scope, products[prod_title], self.actor,
                                      {"confirm": "yes", "action": "link",
                                       "application_id": str(self.apps[app_key].id)})

        # Software requests with 5-stage reviews (/requests and ready-made report).
        for req in self.org.software_requests:
            owner_id = self._user_id(req["owner"])
            owner_user = self.db.get(User, owner_id) if owner_id else None
            sr = SoftwareRequest(
                fs_ticket=req["ticket"], fs_url=f"https://servicedesk.{demo_org.DOMAIN}/tickets/{req['ticket']}",
                application_name=req["name"], application_type=req["app_type"],
                description=req["description"], purpose=req["purpose"], requester_email=req["requester"],
                application_owner=owner_user.display_name if owner_user else None, owner_id=owner_id,
                deployment=req["deployment"], cost=Decimal(str(req["cost"])) if req["cost"] else None,
                currency="GBP", supplier_id=self.suppliers[req["supplier"]].id if req["supplier"] else None,
                company_is_supplier="yes" if req["supplier"] else "no",
                contains_personal_data=req["contains_pii"], ai_used=req["ai_used"],
                dpia_required=req["dpia_required"], grc_reference=req["grc_ref"],
                decision=req["decision"], decision_date=req["decision_date"], decided_by=req["decided_by"],
                conditions=req.get("conditions"),
                asset_id=self.assets[req["asset"]].id if req.get("asset") in self.assets else None,
                created_by=req["requester"],
                created_at=_at(req["decision_date"] - timedelta(days=7), 10))
            self.db.add(sr)
            self.db.flush()
            for stage, outcome, reviewer, rdate, notes in req["reviews"]:
                self.db.add(SoftwareReview(
                    request_id=sr.id, stage=stage, outcome=outcome, reviewer=reviewer,
                    review_date=rdate, notes=notes))

        self.db.commit()
        self.summary.counts["software_decisions"] = decided
        self.summary.counts["software_requests"] = len(self.org.software_requests)

    def microsoft_365(self) -> None:
        from app.m365.services import licences
        from app.platform import extensions

        self.summary.notes.append("licence import: " + _ok(
            licences.import_licences(self.db, self.key, self.actor, client_factory=self.ms.client),
            "The licence import",
        ))
        self.db.commit()
        for seeder in extensions.load().demo_seeders("microsoft_365", self.licence):
            seeder(self, _ok)

    def lifecycle(self) -> None:
        """Check-outs, repairs, moves, disposal batches & evidence, stock levels, stock-takes, stage history, warranty."""
        from app.register.services import stocktake

        db, org, today = self.db, self.org, self.org.today
        lc = org.lifecycle
        if not lc:
            return
        company_id = self._company_id()
        sysadmin = self._by_title("Systems Administrator")
        it_lead = self._by_title("Head of IT")

        # 1. Checkout terms & loaner check-outs (never touching Oliver Grant's laptop).
        terms = CheckoutTerms(text=lc["checkout_terms"], created_at=_at(today - timedelta(days=200)), created_by=it_lead)
        db.add(terms)
        db.flush()
        for co in lc["checkouts"]:
            asset = self.assets.get(co["asset"])
            recip = self.users.get(co["recipient"].lower())
            if asset is None or recip is None:
                continue
            out_at = _at(today + timedelta(days=co["out_days"]), 10)
            returned_at = _at(today + timedelta(days=co["returned_days"]), 15) if co.get("returned_days") is not None else None
            db.add(AssetCheckout(
                asset_id=asset.id, user_id=recip.id, recipient_email=recip.email, recipient_name=recip.display_name,
                checked_out_at=out_at, checked_out_by=sysadmin, notes=co["notes"],
                acceptance_required=bool(co.get("require_acceptance") or co.get("accepted")),
                accepted_at=(out_at + timedelta(hours=2)) if co.get("accepted") else None,
                accepted_via="entra" if co.get("accepted") else None,
                terms_id=terms.id,
                returned_at=returned_at, returned_by=sysadmin if returned_at else None,
                return_notes=co.get("return_notes", ""),
                expected_return_date=today + timedelta(days=co["expected_days"]),
                return_condition=co.get("return_condition")))

        # 2. Repairs & RMAs.
        for rep in lc["repairs"]:
            asset = self.assets.get(rep["asset"])
            if asset is None:
                continue
            sent = today + timedelta(days=rep["sent_days"])
            ret = today + timedelta(days=rep["returned_days"]) if rep.get("returned_days") is not None else None
            db.add(AssetRepair(
                asset_id=asset.id, fault=rep["fault"], repaired_by=rep["repaired_by"],
                supplier_id=self.suppliers[rep["supplier"]].id if rep["supplier"] in self.suppliers else None,
                rma_reference=rep["rma"], sent_on=sent, returned_on=ret,
                cost=Decimal(str(rep["cost"])) if rep.get("cost") is not None else None,
                currency="GBP", warranty_claim=bool(rep["warranty_claim"]),
                outcome=rep.get("outcome"), data_check=rep.get("data_check"),
                data_checked_by=sysadmin, data_checked_at=_at(sent, 9),
                notes=rep["notes"], opened_by=sysadmin, opened_at=_at(sent, 8),
                closed_by=sysadmin if ret else None, closed_at=_at(ret, 16) if ret else None))

        # 3. Asset moves (in-transit & historical).
        for mv in lc["moves"]:
            asset = self.assets.get(mv["asset"])
            if asset is None:
                continue
            from_loc = self.locations.get(mv["from_loc"])
            to_loc = self.locations.get(mv["to_loc"])
            from_u = self.users.get((mv.get("from_user") or "").lower())
            to_u = self.users.get((mv.get("to_user") or "").lower())
            moved_on = today + timedelta(days=mv["moved_days"])
            rec_at = _at(today + timedelta(days=mv["received_days"]), 14) if mv.get("received_days") is not None else None
            db.add(AssetMove(
                asset_id=asset.id, from_location_id=from_loc.id if from_loc else None,
                to_location_id=to_loc.id if to_loc else None,
                from_location_name=mv["from_loc"], to_location_name=mv["to_loc"],
                from_user_id=from_u.id if from_u else None, to_user_id=to_u.id if to_u else None,
                from_user_name=from_u.display_name if from_u else "",
                to_user_name=to_u.display_name if to_u else "",
                reason=mv["reason"], moved_on=moved_on, status=mv["status"],
                stage_before=mv["stage_before"], moved_by=sysadmin,
                received_by=to_u.email if (rec_at and to_u) else (sysadmin if rec_at else None),
                received_at=rec_at, created_at=_at(moved_on, 9)))

        # 4. Disposal batches & certificates of destruction.
        for b in lc["disposal_batches"]:
            closed_day = today + timedelta(days=b["closed_days"]) if b["closed_days"] is not None else None
            batch = DisposalBatch(
                company_id=company_id, reference=b["reference"], status=b["status"],
                disposal_date=closed_day, disposal_method=b["method"], sanitisation_level=b["sanitisation"],
                performed_by=b["performed_by"], destination=b["destination"], carrier=b["carrier"],
                recycler=b["recycler"], notes=b["notes"], created_by=sysadmin,
                created_at=_at(closed_day - timedelta(days=14) if closed_day else today - timedelta(days=20), 10),
                closed_by=it_lead if closed_day else None, closed_at=_at(closed_day, 15) if closed_day else None)
            db.add(batch)
            db.flush()
            for akey in b["assets"]:
                asset = self.assets.get(akey)
                if asset is not None:
                    asset.disposal_batch_id = batch.id
                    if b["status"] == "closed":
                        asset.sanitisation_level = b["sanitisation"]
                        asset.disposal_performed_by = b["performed_by"]
                        asset.disposal_destination = b["destination"]
                        asset.disposal_carrier = b["carrier"]
                        asset.disposal_recycler = b["recycler"]
            for kind, ref, url in b["evidence"]:
                db.add(DisposalEvidence(
                    batch_id=batch.id, kind=kind, reference=ref, url=url,
                    added_by=it_lead, added_at=_at(closed_day or today, 16)))

        # 5. Stockroom minimum levels.
        for loc_name, cat, model, minimum in lc["stock_levels"]:
            loc = self.locations.get(loc_name)
            if loc is not None:
                db.add(StockLevel(location_id=loc.id, category=cat, model=model, minimum=minimum))

        # 6. Stock-takes (one finished with snapshot, one open in progress).
        for st_spec in lc["stock_takes"]:
            loc = self.locations.get(st_spec["location"])
            if loc is None:
                continue
            started_at = _at(today + timedelta(days=st_spec["started_days"]), 9)
            finished_at = _at(today + timedelta(days=st_spec["finished_days"]), 16) if st_spec["finished_days"] is not None else None
            st = StockTake(
                company_id=self._company_id(), location_id=loc.id, location_name=loc.name, status=st_spec["status"],
                started_by=st_spec["started_by"], started_at=started_at,
                finished_by=st_spec["started_by"] if finished_at else "", finished_at=finished_at)
            db.add(st)
            db.flush()
            if st_spec["status"] == "finished":
                skip_ids = {self.assets[k].id for k in st_spec.get("skip_keys", ()) if k in self.assets}
                at_loc = (db.query(Asset)
                          .filter(Asset.location_id == loc.id,
                                  Asset.lifecycle_stage.notin_(constants.INACTIVE_STAGES)).all())
                for idx, asset in enumerate(at_loc):
                    if asset.id in skip_ids:
                        continue
                    db.add(StockTakeItem(
                        stock_take_id=st.id, asset_id=asset.id, asset_tag=asset.asset_tag,
                        seen_at=started_at + timedelta(minutes=10 + idx * 3),
                        seen_by=st_spec["started_by"], how="scan"))
                for wp_key in st_spec.get("wrong_place_keys", ()):
                    wp = self.assets.get(wp_key)
                    if wp is not None:
                        db.add(StockTakeItem(
                            stock_take_id=st.id, asset_id=wp.id, asset_tag=wp.asset_tag,
                            seen_at=started_at + timedelta(hours=2),
                            seen_by=st_spec["started_by"], how="typed"))
                db.flush()
                stocktake.write_snapshot(db, st, finished_at)
            else:
                for idx, skey in enumerate(st_spec.get("scan_keys", ())):
                    asset = self.assets.get(skey)
                    if asset is not None:
                        db.add(StockTakeItem(
                            stock_take_id=st.id, asset_id=asset.id, asset_tag=asset.asset_tag,
                            seen_at=started_at + timedelta(minutes=15 + idx * 5),
                            seen_by=st_spec["started_by"], how="scan"))

        # 7. Asset stage change timeline history.
        stage_rows: list[dict] = []
        for key, asset in self.assets.items():
            if key.startswith(("scanner:3", "loaner:4")):
                stage_rows.append(dict(asset_id=asset.id, from_stage="in_use", to_stage="in_repair",
                                       reason="Logged RMA repair", changed_at=asset.stage_changed_at,
                                       changed_by=sysadmin))
            elif key.startswith("transit:"):
                stage_rows.append(dict(asset_id=asset.id, from_stage="in_stock", to_stage="in_transit",
                                       reason="Shipped from IT Store", changed_at=asset.stage_changed_at,
                                       changed_by=sysadmin))
            elif key.startswith("disp:"):
                stage_rows.append(dict(asset_id=asset.id, from_stage="in_use", to_stage="pending_disposal",
                                       reason="Queued for WEEE batch WEEE-2026-Q4", changed_at=asset.stage_changed_at,
                                       changed_by=sysadmin))
            elif key.startswith("old:") and asset.lifecycle_stage == "disposed":
                stage_rows.append(dict(asset_id=asset.id, from_stage="pending_disposal", to_stage="disposed",
                                       reason="Disposed via Thames ITAD", changed_at=asset.stage_changed_at,
                                       changed_by=it_lead))
        if stage_rows:
            db.execute(insert(AssetStageChange), stage_rows)

        # 8. Sample maker warranty lookups (Lenovo & Dell) for /admin/warranty.
        looked_up = 0
        for key, asset in self.assets.items():
            if not key.startswith("laptop:") or asset.manufacturer not in ("Lenovo", "Dell"):
                continue
            if looked_up >= 8:
                break
            maker = asset.manufacturer.lower()
            db.add(WarrantyLookup(
                asset_id=asset.id, maker=maker, status="found",
                checked_at=_at(today - timedelta(days=5), 4),
                warranty_start=asset.warranty_start, warranty_end=asset.warranty_end,
                cover=[{"name": f"{asset.manufacturer} ProSupport / Premier Support", "type": "On-site",
                        "start": asset.warranty_start.isoformat() if asset.warranty_start else None,
                        "end": asset.warranty_end.isoformat() if asset.warranty_end else None}],
                applied=True, note="Matched by serial number."))
            looked_up += 1

        db.commit()
        self.summary.counts.update(
            checkouts=len(lc["checkouts"]), repairs=len(lc["repairs"]), moves=len(lc["moves"]),
            disposal_batches=len(lc["disposal_batches"]), stock_takes=len(lc["stock_takes"]))

    def governance(self) -> None:
        """Saved filters, and with Assizio Intelligence the policies and alerts its settings pages manage."""
        if not self.org.governance:
            return
        self._saved_filters()
        if self.intelligence:
            self._policies_and_alerts()
        self.db.commit()

    def _saved_filters(self) -> None:
        """Saved filters for admin user(s) so demo presenters have 1-click filters ready immediately."""
        from app.register.services import asset_columns, saved_filters

        db = self.db
        admins = (db.query(User)
                  .join(SignInAccount, SignInAccount.person_id == User.id)
                  .filter(SignInAccount.role == "admin", User.is_active.is_(True))
                  .all())
        sort_fields = tuple(asset_columns.SORT_FIELDS) if hasattr(asset_columns, "SORT_FIELDS") else (
            "asset_tag", "name", "warranty_end", "criticality", "created_at")
        for admin in admins:
            for name, query in self.org.governance["saved_filters"]:
                try:
                    saved_filters.save(db, admin, name, query, sort_fields)
                except saved_filters.SavedFilterError:
                    log.warning("demo-data: skipped saved filter %s", name)

    def _policies_and_alerts(self) -> None:
        """Tags, tag rules, coverage & email alerts, custom roles and service accounts."""
        from app.connectors.services import sightings
        from app.register.services import tags as tag_service

        db, today, gov = self.db, self.org.today, self.org.governance
        company_id = self._company_id()
        it_lead = self._by_title("Head of IT")
        it_user_id = self._user_id(it_lead)

        # 1. Tags, tag rules & hand tags.
        tag_map = {}
        for name in gov["tags"]:
            tag_map[name] = tag_service.create_tag(db, name, self.actor)
        for rule_name, tag_name, query in gov["tag_rules"]:
            tag_service.save_rule(db, {"name": rule_name, "tag_id": tag_map[tag_name].id, "query": query}, self.actor)
        hand_touched: set[int] = set()
        now = utcnow()
        for tag_name, asset_keys in gov["hand_tags"].items():
            tid = tag_map[tag_name].id
            for key in asset_keys:
                asset = self.assets.get(key)
                if asset is not None:
                    db.execute(pg_insert(AssetTag).values(
                        asset_id=asset.id, tag_id=tid, rule_id=None, added_at=now,
                    ).on_conflict_do_nothing())
                    hand_touched.add(asset.id)
        if hand_touched:
            tag_service.refresh_copies(db, sorted(hand_touched))

        # 2. Coverage gap alerts + open CoverageGap rows + 1 deliberate exclusion.
        for ca in gov["coverage_alerts"]:
            alert = CoverageAlert(
                name=ca["name"], name_key=ca["name"].lower(), enabled=ca["enabled"],
                pairs=list(ca["pairs"]), asset_filter=ca["asset_filter"], grace_days=ca["grace_days"],
                recipients=[], created_by=it_lead, updated_by=it_lead,
                last_run={"at": _at(today, 6).isoformat(), "status": "ok", "message": "Checked demo devices"})
            db.add(alert)
            db.flush()
            for email in ca["people"]:
                uid = self._user_id(email)
                if uid:
                    db.add(CoverageAlertPerson(alert_id=alert.id, user_id=uid))
            for team_name in ca["teams"]:
                if team_name in self.teams:
                    db.add(CoverageAlertTeam(alert_id=alert.id, team_id=self.teams[team_name].id))
            # Populate open CoverageGap rows for active devices matching each pair.
            days_by_tool = sightings.periods(db, company_id)
            for pair in ca["pairs"]:
                seen_k, miss_k = pair.split(":", 1)
                gap_assets = db.scalars(
                    select(Asset.id).where(
                        Asset.company_id == company_id,
                        Asset.category.in_(constants.DEVICE_CATEGORIES),
                        Asset.lifecycle_stage.notin_(constants.INACTIVE_STAGES),
                        sightings.seen_clause(seen_k, sightings.cutoff(days_by_tool[seen_k], now)),
                        ~sightings.seen_clause(miss_k, sightings.cutoff(days_by_tool[miss_k], now)),
                    )
                ).all()
                for aid in gap_assets:
                    db.add(CoverageGap(
                        alert_id=alert.id, asset_id=aid, seen_kind=seen_k, missing_kind=miss_k,
                        found_at=_at(today - timedelta(days=10), 6),
                        alerted_at=_at(today - timedelta(days=3), 6)))
        # Exclude ESXi-01..04 from Defender (ESXi hypervisors do not run the Windows/Linux Defender agent).
        for i in range(1, 5):
            esx = self.assets.get(f"esxi:{i}")
            if esx is not None:
                db.add(CoverageAlertExclusion(
                    asset_id=esx.id, tool="defender", review_on=today + timedelta(days=180),
                    reason="VMware ESXi hypervisor — monitored via vCenter and Tenable instead of Defender.",
                    created_by=it_lead, created_at=_at(today - timedelta(days=30), 10)))

        # 3. Email alert schedules.
        for al in gov["email_alerts"]:
            row = AlertList(
                name=al["name"], name_key=al["name"].lower(), enabled=al["enabled"],
                kinds=dict(al["kinds"]), asset_filter="", frequency=al["frequency"],
                weekday=al.get("weekday"), month_day=al.get("month_day"),
                recipients=[], send_to_owners=al["send_to_owners"],
                created_by=it_lead, updated_by=it_lead)
            db.add(row)
            db.flush()
            for email in al["people"]:
                uid = self._user_id(email)
                if uid:
                    db.add(AlertListPerson(alert_list_id=row.id, user_id=uid))

        # 4. Custom roles & platform service accounts.
        for cr in gov["custom_roles"]:
            if db.query(CustomRole.id).filter(CustomRole.name_key == cr["name"].lower()).first() is None:
                db.add(CustomRole(name=cr["name"], name_key=cr["name"].lower(), permissions=cr["permissions"]))
        for sa in gov["service_accounts"]:
            if db.query(ServiceAccount.id).filter(ServiceAccount.name == sa["name"]).first() is None:
                db.add(ServiceAccount(
                    company_id=company_id, name=sa["name"], description=sa["description"],
                    role=sa["role"], is_active=True, created_by=it_user_id))

        self.summary.counts.update(tags=len(tag_map), custom_roles=len(gov["custom_roles"]),
                                   service_accounts=len(gov["service_accounts"]))

    def history(self) -> None:
        """Back-dated weekly security and software history (bulk inserts), cross-record discussions and confirmations."""
        db, org, today = self.db, self.org, self.org.today
        company_id = self._company_id()

        sec_rows = []
        for row in db.query(DeviceSecurity).all():
            for week in range(HISTORY_WEEKS, 0, -1):
                extra = week // 8  # older weeks carried more findings: the estate is improving
                at = row.synced_at - timedelta(weeks=week)
                crit = (row.critical or 0) + (1 if extra > 3 and (row.high or 0) else 0)
                high = (row.high or 0) + extra
                med = (row.medium or 0) + extra * 2
                low = (row.low or 0) + extra * 2
                eos = (row.eos or 0) + (1 if extra > 4 else 0)
                weak = (row.weaknesses or 0) + extra * 5
                state = "measured_zero" if (crit == 0 and high == 0 and med == 0 and low == 0 and eos == 0 and (row.eos_upcoming or 0) == 0 and weak == 0) else "measured"
                sec_rows.append({
                    "asset_id": row.asset_id, "source": row.source,
                    "synced_at": at, "last_measured_at": at, "evidence_state": state,
                    "critical": crit, "high": high, "medium": med, "low": low,
                    "eos": eos, "eos_upcoming": row.eos_upcoming, "weaknesses": weak,
                })
        for start in range(0, len(sec_rows), 2000):
            db.execute(insert(DeviceSecurityHistory), sec_rows[start:start + 2000])

        posture_rows = []
        for row in db.query(DeviceSoftwarePosture).all():
            for week in range(12, 0, -1):
                posture_rows.append({
                    "company_id": company_id, "asset_id": row.asset_id, "source_system": row.source_system,
                    "last_synced_at": row.last_synced_at - timedelta(weeks=week),
                    "installed_app_count": max(0, (row.installed_app_count or 0) - week // 3),
                    "eos_software_count": (row.eos_software_count or 0) + (1 if week > 8 else 0),
                    "unapproved_software_count": row.unapproved_software_count,
                })
        for start in range(0, len(posture_rows), 2000):
            db.execute(insert(DeviceSoftwarePostureHistory), posture_rows[start:start + 2000])

        # Discussions across assets, contracts, people, teams and Microsoft 365 licences.
        licences_by_sku = {lp.sku_part_number: lp.id for lp in db.query(LicenceProduct).all()}
        for c in org.comments:
            kwargs: dict[str, object] = {
                "author_id": self._user_id(c["author"]), "company_id": self._company_id(), "body": c["body"],
                "created_at": org.at(c["days"], 10), "pinned": bool(c.get("pinned")),
            }
            if "asset" in c and c["asset"] in self.assets:
                kwargs["asset_id"] = self.assets[c["asset"]].id
            elif "contract" in c and c["contract"] in self.contracts:
                kwargs["contract_id"] = self.contracts[c["contract"]].id
            elif "person" in c and self._user_id(c["person"]):
                kwargs["person_id"] = self._user_id(c["person"])
            elif "team" in c and c["team"] in self.teams:
                kwargs["team_id"] = self.teams[c["team"]].id
            elif "licence" in c and c["licence"] in licences_by_sku:
                kwargs["licence_product_id"] = licences_by_sku[c["licence"]]
            else:
                continue
            db.add(Comment(**kwargs))

        confirmed = 0
        for n, (_key, asset) in enumerate(self.assets.items()):
            if asset.lifecycle_stage != "in_use" or not asset.owner_id or n % 5 == 4:
                continue
            owner = db.get(User, asset.owner_id)
            if owner is None:
                continue
            db.add(AssetConfirmation(asset_id=asset.id, kind="owner", user_id=owner.id, actor=owner.email,
                                     confirmed_at=_at(today - timedelta(days=(n * 13) % 330), 11)))
            asset.last_reviewed = today - timedelta(days=(n * 13) % 330)
            confirmed += 1
        db.commit()
        self.summary.counts["owner_confirmations"] = confirmed

    def _seed_trend_snapshots(self) -> int:
        """Write full weekly AssetDailyFact snapshots over the last 90 days so every trend graph has a real curve."""
        from app.platform import extensions

        demo_fn = extensions.load().capability("reporting.demo_modules")
        mods = demo_fn() if callable(demo_fn) else None
        if not mods:
            return 0
        daily_facts, _report_templates = mods

        db, today = self.db, self.org.today
        base = daily_facts._asset_rows(db, today)
        if not base:
            return 0
        days_written = 0
        defender_bit = daily_facts.TOOL_BITS["defender"]
        intune_bit = daily_facts.TOOL_BITS["intune"]
        for week in range(DAILY_FACT_WEEKS, 0, -1):
            day = today - timedelta(weeks=week)
            db.execute(delete(AssetDailyFact).where(AssetDailyFact.day == day))
            rows = []
            for idx, r in enumerate(base):
                row = dict(r, day=day, backfilled=False)
                # Realistic improving trend over the past 13 weeks: slightly more coverage gaps & missed
                # confirmations earlier, and slightly higher vulnerability/EOS totals.
                extra_missing = (idx % 29 == 0) and week >= 5 and row["active"]
                if extra_missing and row["seen_mask"] is not None:
                    row["missing_defender"] = True
                    row["seen_mask"] = row["seen_mask"] & ~defender_bit
                if (idx % 37 == 0) and week >= 7 and row["active"] and row["seen_mask"] is not None:
                    row["missing_intune"] = True
                    row["seen_mask"] = row["seen_mask"] & ~intune_bit
                if (idx % 19 == 0) and week >= 4 and row["active"]:
                    row["confirmation_missed"] = True
                if row["high"] is not None:
                    row["high"] = row["high"] + (week // 4)
                if row["medium"] is not None:
                    row["medium"] = row["medium"] + (week // 3)
                if row["eos"] is not None and week >= 9 and idx % 23 == 0:
                    row["eos"] = row["eos"] + 1
                rows.append(row)
            for start in range(0, len(rows), 2000):
                db.execute(insert(AssetDailyFact), rows[start:start + 2000])
            days_written += 1
        db.flush()
        return days_written

    def finish(self) -> None:
        from app.collaboration.services import suggestion_inbox
        from app.platform import extensions
        from app.platform.services import app_settings

        db = self.db
        ext = extensions.load()
        rebuild_fn = ext.capability("links.rebuild_all_connector_links")
        if callable(rebuild_fn):
            outcome = rebuild_fn(db)
            db.commit()
            self.summary.counts["graph_edges_created"] = sum(
                s.created for s in list(outcome["rules"].values()) + list(outcome["vcenter"].values()) if s)
        else:
            self.summary.counts["graph_edges_created"] = 0
        query_seed_fn = ext.capability("query.seed_demo")
        if callable(query_seed_fn):
            cid = self._company_id()
            if cid is not None:
                q_counts = query_seed_fn(db, cid)
                self.summary.counts["query_catalog_fields"] = q_counts.get("catalog_fields", 0)
                self.summary.counts["saved_queries"] = q_counts.get("saved_queries", 0)
        cp_seed_fn = ext.capability("coverage.seed_demo")
        if callable(cp_seed_fn):
            cid = self._company_id()
            if cid is not None:
                cp_counts = cp_seed_fn(db, cid)
                self.summary.counts["coverage_policies"] = cp_counts.get("coverage_policies", 0)
        try:
            evaluation = suggestion_inbox.evaluate(db)
            db.commit()
            self.summary.notes.append(f"Governance inbox: {evaluation.created} suggestions opened")
        except Exception:  # noqa: BLE001 - the inbox fills on its own next evaluation
            db.rollback()
            log.exception("demo-data: the governance inbox evaluation failed")
            self.summary.notes.append("Governance inbox: not evaluated (it fills on its next scheduled run)")
        demo_fn = ext.capability("reporting.demo_modules")
        mods = demo_fn() if callable(demo_fn) else None
        if mods:
            daily_facts, report_templates = mods
            days = daily_facts.backfill(db)
            db.commit()
            self._seed_trend_snapshots()
            daily_facts.record_day(db)
            report_templates.ensure(db)
        else:
            days = 0
        self.summary.counts["trend_days"] = days
        app_settings.set(db, SETTING, {"loaded_at": utcnow().isoformat(), "company": demo_org.COMPANY,
                                       "tenant_id": demo_org.TENANT_ID}, self.actor)
        db.commit()
        self.summary.counts["assets"] = db.query(Asset.id).count()
        self.summary.counts["people"] = db.query(User.id).count()
        self.summary.counts["graph_edges_total"] = db.query(EntityLink.id).count()


def load(app, today: date | None = None, actor: str = "demo-data") -> Summary:
    """Load the demo organisation into the app's empty register: all of it, or on any failure nothing. Raises DemoError
    with a reason in words."""
    from app.platform.services import entitlements

    if not app.state.settings.encryption_key:
        raise DemoError("ENCRYPTION_KEY is not set: the demo's Microsoft 365 and connector connections need it.")
    licence = entitlements.active() or entitlements.current(app)
    with entitlements.bind(licence):
        with app.state.engine.connect() as connection, connection.begin():
            # Stopping the installer does not stop a load inside the container, so a quick retry could meet it. The
            # first load's rows are not visible until it finishes, and the register would look empty to the second.
            if not connection.scalar(text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": lock_ids.DEMO_LOAD_LOCK_ID}):
                raise DemoError("Another demo load is still running. Wait for it to finish, then try again.")
            summary = _load(app, connection, demo_org.build(today or today_utc()), actor, licence)
        _seal_audit_log(app, summary)
    return summary


def _load(app, connection: Connection, org: Org, actor: str, licence: EntitlementState) -> Summary:
    from app.platform import extensions
    from app.platform.services import access

    def sessions() -> Session:
        # The imports commit as they go. On this connection a commit or rollback ends a savepoint, never the load.
        return app.state.session_factory(bind=connection, join_transaction_mode="create_savepoint")

    with sessions() as db:
        suppress = extensions.load().capability("links.suppress_graph_refresh")
        if callable(suppress):
            suppress(db)  # the stage at the end rebuilds the graph once; no job per commit
        with access.unlimited(db):
            _check_empty(db)
            loader = _Loader(app, sessions, db, org, actor, licence)
            for stage in (loader.people, loader.places, loader.register, loader.connectors, loader.software_decisions,
                          loader.microsoft_365, loader.lifecycle, loader.governance, loader.history, loader.finish):
                log.info("demo-data: %s", stage.__name__)
                stage()
            db.commit()
    return loader.summary


def _seal_audit_log(app, summary: Summary) -> None:
    """Seal the demo's audit rows once they are saved. The sealer's lock would otherwise be held for the whole load."""
    from app.platform.services import audit_chain

    try:
        with app.state.session_factory() as db:
            audit_chain.seal(db)
    except Exception:  # noqa: BLE001 - the demo is loaded, and the worker seals every few minutes
        log.exception("demo-data: the audit log was not sealed")
        summary.notes.append("Audit log: not sealed yet (the worker seals it within a few minutes)")
