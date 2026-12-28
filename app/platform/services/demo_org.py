"""The demo organisation: Harbourside Logistics Ltd, a fictional 60-person UK logistics firm. Pure data.

``build(today)`` returns one ``Org``: the same people, places, suppliers, contracts, applications, business services,
devices, Azure cloud resources, observed server connections, lifecycle workflows and Microsoft 365 objects every time
for a given day (a seeded ``random.Random``; dates are relative to ``today``), so a demo is reproducible and its story
stays the same. app/platform/services/demo_data.py writes it into the register and app/platform/services/demo_backend.py
answers as Microsoft 365 and the connectors (Intune, Defender, vCenter, Tenable and Azure) would, from the same ``Org``.

Every name, address and domain is invented; the domain is ``harbourside.example`` (RFC 2606, never a real one) and every
identifier (Entra object ids, device ids, serials, Azure resource ids) is derived from a fixed namespace, so none can
belong to a real tenant. Suppliers are named after real vendors because that is what a register holds; nothing here
speaks for them.

The story the data tells (across every pillar: Inventory, Graph, Governance, Intelligence, Requests and Settings):
- **Dependencies & blast radius (Graph / Explorer)**: multi-hop chains from Slough colocation rack -> CORE-SW-DC-01 &
  SAN-01 (single point of failure) -> ESXi hosts -> VMs -> on-prem & Azure cloud resources (App Services, SQL Database,
  Key Vault, Storage Accounts, VNet, Private Endpoint) -> Business Applications -> Business Services with RTO/RPO/MTD.
- **Observed server connections**: both accepted observed edges (with port/process evidence) and unreviewed server-to-
  server connections waiting in Suggestions so a presenter can accept or dismiss them live.
- **Identity & leaver risks**: Oliver Grant left Sales three weeks ago (Entra disabled, still holds laptop, phone,
  licence and SharePoint/app access); Priya Shah is a dormant Global Administrator (124 days inactive); Chris Dunn
  (external MSP guest) owns a privileged enterprise app; Fleet telematics portal holds high-risk Graph permissions.
- **Suppliers, contracts & software governance**: HubSpot processes personal data with no DPA on a synced contract
  renewing in 18 days; FortiCare ends in 9 days; Zebra OneCare lapsed 14 days ago; wildcard TLS certificate expires in
  12 days (securing both on-prem tracking web servers and Azure App Services) and the EDI cert expired 4 days ago;
  reviewed publisher portfolios, standing rules, software-to-application links and 5-stage software requests.
- **Security & coverage**: WMS-DB-01 has critical vulnerabilities and runs end-of-support SQL Server 2016; five
  warehouse scanners and two meeting-room PCs are seen by no tool; two Defender-only laptops miss Intune; one Intune
  laptop has a broken Defender sensor; coverage alerts and open coverage gaps are populated.
- **Lifecycle operations**: stockrooms with minimum-level shortages, overdue and due-soon loaner check-outs, overdue
  and in-SLA repairs (RMA), in-transit asset moves, closed & open WEEE disposal batches with destruction certificates
  (plus a disposal-without-evidence finding), and both finished and in-progress stock-takes.
"""
from __future__ import annotations

import random
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

DOMAIN = "harbourside.example"
COMPANY = "Harbourside Logistics Ltd"
TENANT_ID = "d3e0a5f1-4b7c-4e2a-9c61-0de70a5e2026"  # fixed and invented: the demo tenant, recognised by demo_backend
CLIENT_ID = "d3e0a5f1-0000-4000-8000-00000000c11e"
SECRET = "demo-secret-not-real"
AZURE_SUB_ID = "d3e0a5f1-5b01-4a7e-8c12-0de70a5e2026"
NS = uuid.UUID("6f1d3b2e-8a44-4c1b-9e5d-2b7a0c3d4e5f")
SEED = 2026


def gid(*parts: object) -> str:
    """A stable, invented GUID for ``parts``."""
    return str(uuid.uuid5(NS, "/".join(str(p) for p in parts)))


@dataclass
class Person:
    first: str
    last: str
    department: str
    title: str
    location: str
    enabled: bool = True
    guest: bool = False
    joined_days_ago: int = 400
    last_sign_in_days_ago: int = 1

    @property
    def name(self) -> str:
        return f"{self.first} {self.last}"

    @property
    def email(self) -> str:
        if self.guest:
            return f"{self.first.lower()}.{self.last.lower()}@partner-{self.department.lower()}.example"
        return f"{self.first.lower()}.{self.last.lower()}@{DOMAIN}".replace("'", "")

    @property
    def oid(self) -> str:
        return gid("user", self.email)


@dataclass
class Device:
    key: str  # stable demo key, e.g. "laptop:james.whitfield"
    name: str
    category: str
    subtype: str
    manufacturer: str
    model: str
    os_name: str | None
    os_version: str | None
    serial: str
    hostname: str | None
    location: str
    supplier: str | None
    purchase_date: date
    purchase_cost: float
    warranty_end: date | None
    end_of_life: date | None = None
    support_end: date | None = None
    assigned_to: str | None = None  # person email
    owner: str | None = None
    custodian: str | None = None
    owner_group: str | None = None
    criticality: int | None = None
    contains_personal_data: bool = False
    classification: str | None = "__default__"  # "__default__" derives Confidential/Internal; None leaves unclassified
    lifecycle_stage: str = "in_use"
    stage_changed_days_ago: int | None = None
    disposal_date: date | None = None
    disposal_method: str | None = None
    sources: tuple[str, ...] = ()  # intune, defender, vcenter, tenable, azure
    entra_device_id: str | None = None
    ip: str | None = None
    vm_host: str | None = None  # the key of the ESXi host a VM runs on
    notes: str | None = None
    vulns: tuple[int, int, int, int] = (0, 0, 0, 0)  # critical, high, medium, low
    eos: int = 0
    attributes: dict = field(default_factory=dict)


@dataclass
class Org:
    today: date
    people: list[Person]
    locations: list[dict]
    suppliers: list[dict]
    devices: list[Device]
    contracts: list[dict]
    apps: list[dict]
    other_assets: list[dict]
    licences: list[dict]
    roles: list[dict]
    enterprise_apps: list[dict]
    agents: list[dict]
    groups: list[dict]
    shared_mailboxes: list[dict]
    comments: list[dict]
    dependencies: list[tuple[str, str, str, str, str]] = field(default_factory=list)
    services: list[dict] = field(default_factory=list)
    azure: dict = field(default_factory=dict)
    observed_connections: list[dict] = field(default_factory=list)
    software_requests: list[dict] = field(default_factory=list)
    lifecycle: dict = field(default_factory=dict)
    governance: dict = field(default_factory=dict)

    def person(self, email: str) -> Person:
        return next(p for p in self.people if p.email == email)

    def at(self, days: int, hour: int = 9) -> datetime:
        """A naive UTC time ``days`` from today (negative is the past)."""
        return datetime.combine(self.today + timedelta(days=days), time(hour, 0))


# ------------------------------------------------------------------ people
DEPARTMENTS = {  # department -> (location, titles in order; the first is the head)
    "Leadership": ("London HQ", ["Managing Director", "Finance Director", "Operations Director", "Commercial Director"]),
    "Finance": ("London HQ", ["Financial Controller", "Management Accountant", "Accounts Payable Lead",
                              "Credit Controller", "Payroll Officer", "Finance Assistant", "Purchase Ledger Clerk"]),
    "Sales": ("Manchester Office", ["Head of Sales", "Key Account Manager", "Key Account Manager",
                                    "Business Development Manager", "Business Development Manager", "Sales Executive",
                                    "Sales Executive", "Sales Executive", "Sales Coordinator", "Bid Writer",
                                    "Inside Sales Executive", "Sales Analyst"]),
    "Operations": ("Bristol Distribution Centre", ["Head of Operations", "Transport Planner", "Transport Planner",
                                                   "Fleet Manager", "Customs Specialist", "Operations Analyst",
                                                   "Contracts Manager", "Health and Safety Lead", "Planner",
                                                   "Operations Coordinator"]),
    "Warehouse": ("Bristol Distribution Centre", ["Warehouse Manager", "Shift Supervisor", "Shift Supervisor",
                                                  "Inventory Controller", "Goods-in Lead", "Despatch Lead",
                                                  "Warehouse Operative", "Warehouse Operative"]),
    "IT": ("London HQ", ["Head of IT", "Systems Administrator", "Service Desk Analyst", "Service Desk Analyst",
                         "Infrastructure Engineer", "Information Security Analyst"]),
    "HR": ("London HQ", ["HR Manager", "HR Business Partner", "Recruiter", "HR Administrator"]),
    "Marketing": ("Manchester Office", ["Marketing Manager", "Content Lead", "Digital Marketing Executive",
                                        "Designer", "Marketing Assistant"]),
    "Customer Service": ("Bristol Distribution Centre", ["Customer Service Manager", "Customer Service Advisor",
                                                         "Customer Service Advisor", "Customer Service Advisor"]),
}
NAMES = [  # 60 invented names, in department order
    ("Eleanor", "Hart"), ("David", "Okafor"), ("Marcus", "Bell"), ("Hannah", "Lowe"),
    ("Grace", "Patel"), ("Thomas", "Reid"), ("Aisha", "Rahman"), ("Callum", "Fraser"), ("Megan", "Doyle"),
    ("Ravi", "Menon"), ("Lucy", "Barker"),
    ("James", "Whitfield"), ("Sofia", "Rossi"), ("Oliver", "Grant"), ("Chloe", "Bennett"), ("Daniel", "Kowalski"),
    ("Jessica", "Moore"), ("Ethan", "Clarke"), ("Amira", "Haddad"), ("Ryan", "Murphy"), ("Zoe", "Campbell"),
    ("Nathan", "Price"), ("Isla", "Morgan"),
    ("Liam", "O'Connor"), ("Fatima", "Hussain"), ("George", "Turner"), ("Emily", "Walsh"), ("Samuel", "Adeyemi"),
    ("Olivia", "Hughes"), ("Joseph", "Nowak"), ("Holly", "Simmons"), ("Adam", "Brooks"), ("Niamh", "Kelly"),
    ("Kieran", "Lewis"), ("Ruby", "Ward"), ("Tomasz", "Zielinski"), ("Leah", "Foster"), ("Connor", "Byrne"),
    ("Ellie", "Shaw"), ("Mohammed", "Ali"), ("Sophie", "Grey"),
    ("Andrew", "Collins"), ("Priya", "Shah"), ("Ben", "Harris"), ("Kate", "Jennings"), ("Owen", "Pryce"),
    ("Yasmin", "Khan"),
    ("Rachel", "Green"), ("Michael", "Osei"), ("Laura", "Dawson"), ("Jade", "Fletcher"),
    ("Alex", "Rivera"), ("Freya", "Marsh"), ("Harvey", "Cole"), ("Mia", "Ahmed"), ("Lewis", "Grant"),
    ("Charlotte", "King"), ("Dylan", "Evans"), ("Erin", "Quinn"), ("Jack", "Robinson"),
]
GUESTS = [Person("Martin", "Lang", "Audit", "External auditor", "Remote", guest=True, last_sign_in_days_ago=30),
          Person("Nadia", "Petrov", "Agency", "Agency designer", "Remote", guest=True, last_sign_in_days_ago=6),
          Person("Chris", "Dunn", "MSP", "MSP engineer", "Remote", guest=True, last_sign_in_days_ago=2)]


def _people(rng: random.Random) -> list[Person]:
    people: list[Person] = []
    names = iter(NAMES)
    for dept, (loc, titles) in DEPARTMENTS.items():
        for title in titles:
            first, last = next(names)
            people.append(Person(first, last, dept, title, loc, joined_days_ago=rng.randint(90, 2400),
                                 last_sign_in_days_ago=rng.choice([0, 0, 1, 1, 2, 3, 5])))
    for p in people:
        if p.email.startswith("oliver.grant@"):
            p.enabled, p.last_sign_in_days_ago = False, 21  # the leaver
        if p.email.startswith("priya.shah@"):
            p.last_sign_in_days_ago = 124  # the dormant admin
        if p.email.startswith("lewis.grant@"):
            p.joined_days_ago = 12  # a new starter
    return people + GUESTS


# ------------------------------------------------------------------ places and suppliers
LOCATIONS = [
    {"name": "London HQ", "kind": "Office", "address": "4th Floor, 12 Quayside Walk, London E14 9XX"},
    {"name": "Manchester Office", "kind": "Office", "address": "Suite 210, 88 Canal Street, Manchester M1 3XX"},
    {"name": "Bristol Distribution Centre", "kind": "Warehouse", "address": "Unit 7, Avonmouth Park, Bristol BS11 9XX"},
    {"name": "Slough Data Centre", "kind": "Data centre", "address": "Colocation suite C3, Slough SL1 4XX"},
    {"name": "Remote / home", "kind": "Home", "address": ""},
    {"name": "London HQ — IT Store", "kind": "Stockroom",
     "address": "4th Floor Store Room, 12 Quayside Walk, London E14 9XX", "is_stockroom": True},
    {"name": "Bristol Distribution Centre — IT Cage", "kind": "Stockroom",
     "address": "Unit 7 Cage B, Avonmouth Park, Bristol BS11 9XX", "is_stockroom": True},
    {"name": "Azure UK South", "kind": "Cloud region", "address": "London, United Kingdom"},
]
SUPPLIERS = [  # name, website, country, criticality, personal data, DPA, certifications, review outcome
    ("Dell Technologies", "https://www.dell.com", "United States", 3, False, True, ["ISO 27001"], "approved"),
    ("Apple", "https://www.apple.com", "United States", 2, False, True, ["ISO 27001"], "approved"),
    ("Lenovo", "https://www.lenovo.com", "China", 2, False, True, ["ISO 27001"], "approved"),
    ("Samsung Electronics", "https://www.samsung.com", "South Korea", 2, False, True, ["ISO 27001"], "approved"),
    ("Microsoft", "https://www.microsoft.com", "United States", 4, True, True, ["ISO 27001", "SOC 2"], "approved"),
    ("Broadcom (VMware)", "https://www.broadcom.com", "United States", 4, False, True, ["ISO 27001"], "approved"),
    ("Fortinet", "https://www.fortinet.com", "United States", 4, False, True, ["ISO 27001"], "approved"),
    ("Cisco Meraki", "https://meraki.cisco.com", "United States", 3, False, True, ["ISO 27001"], "approved"),
    ("Zebra Technologies", "https://www.zebra.com", "United States", 2, False, True, [], "approved"),
    ("HubSpot", "https://www.hubspot.com", "United States", 3, True, False, ["SOC 2"], "approved_conditions"),
    ("Sage", "https://www.sage.com", "United Kingdom", 4, True, True, ["ISO 27001"], "approved"),
    ("Atlassian", "https://www.atlassian.com", "Australia", 2, True, True, ["ISO 27001", "SOC 2"], "approved"),
    ("BT Business", "https://business.bt.com", "United Kingdom", 3, False, True, ["ISO 27001"], "approved"),
    ("Avon IT Services Ltd", "https://avon-it.example", "United Kingdom", 3, True, True, ["Cyber Essentials Plus"],
     "approved"),
    ("Sectigo", "https://www.sectigo.com", "United States", 2, False, True, ["WebTrust"], "approved"),
    ("Brightpay", "https://www.brightpay.co.uk", "Ireland", 3, True, True, ["ISO 27001"], "approved"),
    ("Zoom Video Communications", "https://www.zoom.com", "United States", 2, True, True, ["ISO 27001", "SOC 2"],
     "approved_conditions"),
    ("Adobe", "https://www.adobe.com", "United States", 2, False, True, ["ISO 27001", "SOC 2"], "approved"),
    ("Google", "https://www.google.com", "United States", 2, False, True, ["ISO 27001", "SOC 2"], "approved"),
    ("Thames ITAD Ltd", "https://thames-itad.example", "United Kingdom", 2, True, True, ["ISO 27001", "ADISA"],
     "approved"),
]


# ------------------------------------------------------------------ devices
LAPTOPS = [  # (manufacturer, model, os, os version, supplier, cost)
    ("Dell", "Latitude 7450", "Windows", "11 24H2", "Dell Technologies", 1349.0),
    ("Apple", "MacBook Pro 14 M4", "macOS", "15.1", "Apple", 1899.0),
    ("Lenovo", "ThinkPad X1 Carbon Gen 12", "Windows", "11 24H2", "Lenovo", 1599.0),
    ("Dell", "Latitude 5450", "Windows", "11 23H2", "Dell Technologies", 999.0),
]
PHONES = [("Apple", "iPhone 15", "iOS", "18.1", "Apple", 799.0),
          ("Samsung", "Galaxy S24", "Android", "14", "Samsung Electronics", 749.0)]
DEPT_LAPTOP = {"Leadership": 1, "Marketing": 1, "Finance": 0, "Sales": 2, "Operations": 3, "Warehouse": 3, "IT": 2,
               "HR": 0, "Customer Service": 3}
PHONE_DEPTS = {"Leadership", "Sales", "Operations", "Warehouse", "IT", "Customer Service"}


def _serial(rng: random.Random, prefix: str) -> str:
    return prefix + "".join(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ0123456789") for _ in range(8))


def _devices(rng: random.Random, today: date, people: list[Person]) -> list[Device]:
    out: list[Device] = []
    staff = [p for p in people if not p.guest]
    it_lead = next(p for p in staff if p.title == "Head of IT").email
    sysadmin = next(p for p in staff if p.title == "Systems Administrator").email
    wh_manager = next(p for p in staff if p.title == "Warehouse Manager").email

    for n, p in enumerate(staff):
        make, model, os_name, os_ver, supplier, cost = LAPTOPS[DEPT_LAPTOP[p.department]]
        if p.email.startswith("james.whitfield@"):
            make, model, os_name, os_ver, supplier, cost = LAPTOPS[1]
        if p.email.startswith("sofia.rossi@"):
            make, model, os_name, os_ver, supplier, cost = LAPTOPS[0]
        age = rng.randint(60, 1300) if not p.email.startswith("lewis.grant@") else 10
        bought = today - timedelta(days=age)
        # Laptops bought 33-35 months ago reach the end of their 3-year warranty within 60 days.
        warranty = bought + timedelta(days=365 * 3)
        sources = ("intune", "defender")
        if n in (7, 29):
            sources = ("defender",)  # enrolled in Defender but missing from Intune
        if n == 44:
            sources = ("intune",)  # Defender sensor broken
        host = f"HSL-{'MAC' if make == 'Apple' else 'LT'}-{n + 101:03d}"
        out.append(Device(
            key=f"laptop:{p.email}", name=f"{make} {model}" if make != "Apple" else f"Apple {model}",
            category="hardware", subtype="Laptop", manufacturer=make, model=model, os_name=os_name, os_version=os_ver,
            serial=_serial(rng, "C02" if make == "Apple" else "SN"), hostname=host, location=p.location,
            supplier=supplier, purchase_date=bought, purchase_cost=cost, warranty_end=warranty,
            end_of_life=bought + timedelta(days=365 * 4), assigned_to=p.email, owner=p.email, custodian=sysadmin,
            criticality=2, contains_personal_data=p.department in ("HR", "Finance", "Leadership"), sources=sources,
            entra_device_id=gid("device", host), ip=f"10.20.{n // 200}.{n % 200 + 20}",
            vulns=(0, rng.choice([0, 0, 0, 1, 2]), rng.randint(0, 6), rng.randint(0, 12)),
            eos=1 if n % 17 == 0 else 0))
        if p.department in PHONE_DEPTS:
            make, model, os_name, os_ver, supplier, cost = PHONES[n % 2]
            host = f"HSL-PH-{n + 101:03d}"
            out.append(Device(
                key=f"phone:{p.email}", name=f"{make} {model}", category="hardware", subtype="Mobile device",
                manufacturer=make, model=model, os_name=os_name, os_version=os_ver, serial=_serial(rng, "F"),
                hostname=host, location=p.location, supplier=supplier,
                purchase_date=today - timedelta(days=rng.randint(30, 900)), purchase_cost=cost,
                warranty_end=today + timedelta(days=rng.randint(-200, 500)), assigned_to=p.email, owner=p.email,
                criticality=1, sources=("intune", "defender"), entra_device_id=gid("device", host)))

    # Meeting-room and warehouse PCs, handheld scanners (some seen by nothing).
    for i in range(1, 9):
        loc = "Bristol Distribution Centre" if i <= 5 else ("London HQ" if i <= 7 else "Manchester Office")
        host = f"HSL-PC-{i:03d}"
        seen = ("intune", "defender") if i not in (6, 8) else ()
        out.append(Device(
            key=f"pc:{i}", name=f"{'Warehouse' if i <= 5 else 'Meeting room'} PC {i:02d}", category="hardware",
            subtype="Desktop", manufacturer="Dell", model="OptiPlex 7020 Micro", os_name="Windows",
            os_version="11 23H2", serial=_serial(rng, "SN"), hostname=host, location=loc,
            supplier="Dell Technologies", purchase_date=today - timedelta(days=rng.randint(200, 1100)),
            purchase_cost=689.0, warranty_end=today + timedelta(days=rng.randint(-100, 700)), custodian=sysadmin,
            owner_group="Warehouse" if i <= 5 else "IT", criticality=2, sources=seen, entra_device_id=gid("device", host),
            vulns=(0, 1, 3, 5) if seen else (0, 0, 0, 0)))
    for i in range(1, 13):
        in_repair = i == 3
        out.append(Device(
            key=f"scanner:{i}", name=f"Handheld scanner {i:02d}", category="hardware", subtype="Specialist equipment",
            manufacturer="Zebra", model="TC52ax", os_name="Android", os_version="13" if i > 5 else "11",
            serial=_serial(rng, "Z"), hostname=None if i <= 5 else f"HSL-SCN-{i:03d}",
            location="Bristol Distribution Centre", supplier="Zebra Technologies",
            purchase_date=today - timedelta(days=rng.randint(300, 1400)), purchase_cost=1150.0,
            warranty_end=today + timedelta(days=rng.randint(-300, 400)), custodian=wh_manager, owner_group="Warehouse",
            criticality=3, lifecycle_stage="in_repair" if in_repair else "in_use",
            stage_changed_days_ago=19 if in_repair else None,
            sources=() if i <= 5 else ("intune", "defender"),
            entra_device_id=None if i <= 5 else gid("device", f"scn{i}"),
            notes="Not enrolled in Intune: legacy Android 11 build." if i <= 5 else None))

    # Data centre: ESXi hosts, VMs, network and storage.
    for i in range(1, 5):
        host = f"esx-{i:02d}.dc.{DOMAIN}"
        out.append(Device(
            key=f"esxi:{i}", name=f"ESX-{i:02d}", category="hardware", subtype="Server", manufacturer="Dell",
            model="PowerEdge R760", os_name="VMware ESXi", os_version="8.0 U3", serial=_serial(rng, "SVC"),
            hostname=host, location="Slough Data Centre", supplier="Dell Technologies",
            purchase_date=today - timedelta(days=900 + i * 20), purchase_cost=14250.0,
            warranty_end=today + timedelta(days=900 - i * 20), support_end=today + timedelta(days=720),
            owner=it_lead, custodian=sysadmin, owner_group="IT", criticality=4, sources=("vcenter",),
            ip=f"10.0.10.{10 + i}", vulns=(0, 0, 1, 2)))
    vms = [  # name, os, criticality, personal data, host, vulns, eos, purpose
        ("WMS-APP-01", "Windows Server 2022", 4, True, 1, (0, 2, 5, 9), 0, "Warehouse management system application"),
        ("WMS-APP-02", "Windows Server 2022", 4, True, 2, (0, 1, 4, 7), 0, "Warehouse management system application"),
        ("WMS-DB-01", "Windows Server 2016", 4, True, 1, (4, 9, 14, 22), 3, "Warehouse management database (SQL 2016)"),
        ("SAGE-01", "Windows Server 2019", 4, True, 2, (0, 3, 6, 10), 1, "Sage 200 finance server"),
        ("DC-01", "Windows Server 2022", 4, True, 1, (0, 0, 2, 4), 0, "Domain controller"),
        ("DC-02", "Windows Server 2022", 4, True, 3, (0, 0, 2, 4), 0, "Domain controller"),
        ("FILE-01", "Windows Server 2019", 3, True, 3, (0, 1, 5, 12), 0, "File server"),
        ("PRINT-01", "Windows Server 2019", 2, False, 4, (0, 1, 3, 6), 0, "Print server"),
        ("VEEAM-01", "Windows Server 2022", 4, True, 4, (0, 0, 1, 3), 0, "Backup server"),
        ("TMS-APP-01", "Ubuntu 22.04", 4, True, 2, (0, 1, 3, 8), 0, "Transport management system"),
        ("TMS-DB-01", "Ubuntu 22.04", 4, True, 3, (0, 2, 4, 6), 0, "Transport management database (PostgreSQL)"),
        ("EDI-01", "Ubuntu 20.04", 4, True, 4, (1, 3, 6, 9), 1, "EDI gateway for customer orders"),
        ("WEB-01", "Ubuntu 22.04", 3, False, 1, (0, 1, 2, 4), 0, "Customer tracking portal"),
        ("WEB-02", "Ubuntu 22.04", 3, False, 2, (0, 1, 2, 4), 0, "Customer tracking portal"),
        ("JUMP-01", "Windows Server 2022", 3, False, 3, (0, 0, 1, 2), 0, "Admin jump host"),
        ("SIEM-01", "Ubuntu 22.04", 3, True, 4, (0, 0, 2, 3), 0, "Log collector"),
        ("MON-01", "Ubuntu 22.04", 2, False, 1, (0, 0, 1, 1), 0, "Monitoring"),
        ("RDS-01", "Windows Server 2019", 3, True, 2, (0, 2, 4, 8), 0, "Remote desktop for warehouse supervisors"),
        ("CA-01", "Windows Server 2022", 4, False, 3, (0, 0, 0, 1), 0, "Internal certificate authority"),
        ("TEST-WMS-01", "Windows Server 2022", 1, False, 4, (0, 2, 6, 10), 0, "WMS test environment"),
    ]
    for i, (name, os_name, crit, pii, host, vulns, eos, purpose) in enumerate(vms):
        hostname = f"{name.lower()}.corp.{DOMAIN}"
        sources = ("vcenter", "defender")
        out.append(Device(
            key=f"vm:{name}", name=name, category="virtual", subtype="Virtual machine", manufacturer="VMware",
            model="VMware Virtual Platform", os_name=os_name, os_version=None, serial=f"VMware-{gid('vm', name)[:23]}",
            hostname=hostname, location="Slough Data Centre", supplier=None,
            purchase_date=today - timedelta(days=rng.randint(200, 1500)), purchase_cost=0.0, warranty_end=None,
            owner=it_lead, custodian=sysadmin, owner_group="IT", criticality=crit, contains_personal_data=pii,
            classification=None if name == "TEST-WMS-01" else "__default__",
            sources=sources, ip=f"10.0.20.{20 + i}", vm_host=f"esxi:{host}", vulns=vulns, eos=eos, notes=purpose,
            support_end=today + timedelta(days=-30 if "2016" in os_name else 900)))
    network = [  # key, name, subtype, make, model, location, supplier, cost, crit, warranty days
        ("fw:1", "FW-LON-01", "Network device", "Fortinet", "FortiGate 100F", "London HQ", "Fortinet", 3200.0, 4, 300),
        ("fw:2", "FW-BRS-01", "Network device", "Fortinet", "FortiGate 100F", "Bristol Distribution Centre",
         "Fortinet", 3200.0, 4, 300),
        ("fw:3", "FW-DC-01", "Network device", "Fortinet", "FortiGate 200F", "Slough Data Centre", "Fortinet",
         7400.0, 4, 300),
        ("core:1", "CORE-SW-DC-01", "Network device", "Cisco", "Catalyst 9300", "Slough Data Centre", "Cisco Meraki",
         6800.0, 4, 500),
        ("san:1", "SAN-01", "Server", "Dell", "PowerStore 500T", "Slough Data Centre", "Dell Technologies",
         38500.0, 4, 650),
    ]
    for i in range(1, 7):
        loc = ["London HQ", "London HQ", "Manchester Office", "Bristol Distribution Centre",
               "Bristol Distribution Centre", "Bristol Distribution Centre"][i - 1]
        network.append((f"sw:{i}", f"SW-{loc.split()[0][:3].upper()}-{i:02d}", "Network device", "Cisco Meraki",
                        "MS250-48FP", loc, "Cisco Meraki", 4100.0, 3, 700))
    for i in range(1, 11):
        loc = ["London HQ"] * 3 + ["Manchester Office"] * 2 + ["Bristol Distribution Centre"] * 5
        network.append((f"ap:{i}", f"AP-{loc[i - 1].split()[0][:3].upper()}-{i:02d}", "Network device",
                        "Cisco Meraki", "MR46", loc[i - 1], "Cisco Meraki", 899.0, 2, 900))
    for i in range(1, 5):
        loc = ["London HQ", "Manchester Office", "Bristol Distribution Centre", "Bristol Distribution Centre"][i - 1]
        network.append((f"printer:{i}", f"Printer {loc.split()[0]} {i}", "Peripheral", "HP",
                        "Color LaserJet Enterprise M555", loc, None, 1100.0, 1, 200))
    for n, (key, name, subtype, make, model, loc, supplier, cost, crit, wdays) in enumerate(network):
        scanned = key.startswith(("fw:", "core:"))
        unowned = key == "printer:4"
        unclassified = key in ("printer:3", "printer:4")
        out.append(Device(
            key=key, name=name, category="hardware", subtype=subtype, manufacturer=make, model=model,
            os_name="FortiOS" if key.startswith("fw:") else None, os_version="7.4.5" if key.startswith("fw:") else None,
            serial=_serial(rng, "NW"), hostname=f"{name.lower()}.net.{DOMAIN}" if scanned else None,
            ip=f"10.0.1.{n + 1}" if scanned else None, location=loc, supplier=supplier,
            purchase_date=today - timedelta(days=rng.randint(400, 1400)), purchase_cost=cost,
            warranty_end=today + timedelta(days=wdays),
            owner=None if unowned else it_lead, custodian=None if unowned else sysadmin,
            owner_group=None if unowned else "IT",
            criticality=crit, classification=None if unclassified else "__default__",
            sources=("tenable",) if scanned else (), vulns=(0, 1, 2, 3) if scanned else (0, 0, 0, 0)))

    # Azure virtual machine: UK South gateway linking Slough DC and Azure cloud services.
    out.append(Device(
        key="vm:AZ-GW-01", name="AZ-GW-01", category="virtual", subtype="Virtual machine", manufacturer="Microsoft",
        model="Standard_D2s_v5", os_name="Ubuntu 22.04", os_version="22.04 LTS",
        serial=f"AZ-{gid('azvm', 'AZ-GW-01')[:16].upper()}", hostname=f"az-gw-01.azure.{DOMAIN}",
        location="Azure UK South", supplier="Microsoft", purchase_date=today - timedelta(days=420),
        purchase_cost=0.0, warranty_end=None, owner=it_lead, custodian=sysadmin, owner_group="IT",
        criticality=4, contains_personal_data=False, sources=("azure", "defender"),
        ip="10.40.1.10", vulns=(0, 1, 2, 5), eos=0,
        notes="Azure UK South VPN and ExpressRoute gateway appliance."))

    # Loaner pool (check-out, return and in-repair workflows; Oliver Grant's laptop is never loaned here).
    loaners = [
        ("loaner:1", "Loaner Laptop 01", "Laptop", "Dell", "Latitude 5450", "Windows", "11 24H2", "Dell Technologies",
         999.0, "London HQ", "ryan.murphy@" + DOMAIN, "in_use", ("intune", "defender")),
        ("loaner:2", "Loaner Laptop 02", "Laptop", "Dell", "Latitude 5450", "Windows", "11 24H2", "Dell Technologies",
         999.0, "Manchester Office", "chloe.bennett@" + DOMAIN, "in_use", ("intune", "defender")),
        ("loaner:3", "Loaner iPad 01", "Tablet", "Apple", "iPad Air M2", "iPadOS", "18.1", "Apple",
         699.0, "London HQ", "lewis.grant@" + DOMAIN, "in_use", ("intune", "defender")),
        ("loaner:4", "Loaner Laptop 03", "Laptop", "Dell", "Latitude 5450", "Windows", "11 24H2", "Dell Technologies",
         999.0, "London HQ — IT Store", None, "in_repair", ()),
    ]
    for idx, (key, name, subtype, make, model, os_name, os_ver, supplier, cost, loc, assignee, stage, srcs) in enumerate(loaners, start=1):
        host = f"HSL-LOAN-{idx:03d}"
        out.append(Device(
            key=key, name=name, category="hardware", subtype=subtype, manufacturer=make, model=model,
            os_name=os_name, os_version=os_ver, serial=_serial(rng, "LN"), hostname=host,
            location=loc, supplier=supplier, purchase_date=today - timedelta(days=260 + idx * 15),
            purchase_cost=cost, warranty_end=today + timedelta(days=800),
            assigned_to=assignee, owner=it_lead, custodian=sysadmin, owner_group="IT",
            criticality=1, lifecycle_stage=stage, stage_changed_days_ago=4 if stage == "in_repair" else 30,
            sources=srcs, entra_device_id=gid("device", host) if srcs else None,
            ip=f"10.20.2.{10 + idx}" if srcs else None, vulns=(0, 0, 1, 2) if srcs else (0, 0, 0, 0)))

    # Tenable agents run wherever Defender does, and Tenable scans the hypervisors: the two security tools cover the
    # same managed estate, so coverage drift shows only the deliberate gaps above.
    for d in out:
        if "defender" in d.sources or d.key.startswith("esxi:"):
            d.sources = tuple(dict.fromkeys(d.sources + ("tenable",)))

    # Stockroom spares (London HQ — IT Store & Bristol Distribution Centre — IT Cage).
    for i in range(1, 5):
        out.append(Device(
            key=f"spare:lt:{i}", name=f"Spare Dell Latitude 7450 #{i}", category="hardware", subtype="Laptop",
            manufacturer="Dell", model="Latitude 7450", os_name="Windows", os_version="11 24H2",
            serial=_serial(rng, "SP"), hostname=None, location="London HQ — IT Store",
            supplier="Dell Technologies", purchase_date=today - timedelta(days=45 + i * 5), purchase_cost=1349.0,
            warranty_end=today + timedelta(days=1040), owner=it_lead, custodian=sysadmin, owner_group="IT",
            criticality=1, lifecycle_stage="in_stock", stage_changed_days_ago=40))
    for i in range(1, 3):
        out.append(Device(
            key=f"spare:mac:{i}", name=f"Spare Apple MacBook Pro 14 M4 #{i}", category="hardware", subtype="Laptop",
            manufacturer="Apple", model="MacBook Pro 14 M4", os_name="macOS", os_version="15.1",
            serial=_serial(rng, "SM"), hostname=None, location="London HQ — IT Store",
            supplier="Apple", purchase_date=today - timedelta(days=60 + i * 10), purchase_cost=1899.0,
            warranty_end=today + timedelta(days=1020), owner=it_lead, custodian=sysadmin, owner_group="IT",
            criticality=1, lifecycle_stage="in_stock", stage_changed_days_ago=50))
    for i in range(1, 3):
        out.append(Device(
            key=f"spare:scn:{i}", name=f"Spare Handheld scanner #{i}", category="hardware",
            subtype="Specialist equipment", manufacturer="Zebra", model="TC52ax", os_name="Android", os_version="13",
            serial=_serial(rng, "ZS"), hostname=None, location="Bristol Distribution Centre — IT Cage",
            supplier="Zebra Technologies", purchase_date=today - timedelta(days=90 + i * 7), purchase_cost=1150.0,
            warranty_end=today + timedelta(days=980), owner=wh_manager, custodian=wh_manager, owner_group="Warehouse",
            criticality=2, lifecycle_stage="in_stock", stage_changed_days_ago=80))
    out.append(Device(
        key="spare:pc:1", name="Spare Warehouse PC 01", category="hardware", subtype="Desktop",
        manufacturer="Dell", model="OptiPlex 7020 Micro", os_name="Windows", os_version="11 24H2",
        serial=_serial(rng, "SD"), hostname=None, location="Bristol Distribution Centre — IT Cage",
        supplier="Dell Technologies", purchase_date=today - timedelta(days=75), purchase_cost=689.0,
        warranty_end=today + timedelta(days=1000), owner=it_lead, custodian=sysadmin, owner_group="IT",
        criticality=1, lifecycle_stage="in_stock", stage_changed_days_ago=70))

    # Assets in transit (one overdue, one recent).
    out.append(Device(
        key="transit:1", name="Lenovo ThinkPad X1 Carbon Gen 12", category="hardware", subtype="Laptop",
        manufacturer="Lenovo", model="ThinkPad X1 Carbon Gen 12", os_name="Windows", os_version="11 24H2",
        serial=_serial(rng, "TR"), hostname=None, location="London HQ — IT Store",
        supplier="Lenovo", purchase_date=today - timedelta(days=30), purchase_cost=1599.0,
        warranty_end=today + timedelta(days=1060), owner=it_lead, custodian=sysadmin, owner_group="IT",
        criticality=2, lifecycle_stage="in_transit", stage_changed_days_ago=10,
        notes="Dispatched via courier to Manchester Office; awaiting delivery confirmation."))
    out.append(Device(
        key="transit:2", name="Zebra TC52ax Replacement", category="hardware", subtype="Specialist equipment",
        manufacturer="Zebra", model="TC52ax", os_name="Android", os_version="13",
        serial=_serial(rng, "TZ"), hostname=None, location="London HQ — IT Store",
        supplier="Zebra Technologies", purchase_date=today - timedelta(days=20), purchase_cost=1150.0,
        warranty_end=today + timedelta(days=1075), owner=wh_manager, custodian=sysadmin, owner_group="Warehouse",
        criticality=2, lifecycle_stage="in_transit", stage_changed_days_ago=2,
        notes="Replacement scanner shipped to Bristol Distribution Centre."))

    # Pending disposal (open batch WEEE-2026-Q4; disp:1 waiting > 30 days triggers disposal_without_evidence).
    for i, wait_days in enumerate((42, 18, 12), start=1):
        bought = today - timedelta(days=1650 + i * 25)
        out.append(Device(
            key=f"disp:{i}", name=f"Decommissioned Dell Latitude 5420 #{i}", category="hardware", subtype="Laptop",
            manufacturer="Dell", model="Latitude 5420", os_name="Windows", os_version="11 22H2",
            serial=_serial(rng, "PD"), hostname=None, location="London HQ — IT Store",
            supplier="Dell Technologies", purchase_date=bought, purchase_cost=949.0,
            warranty_end=bought + timedelta(days=365 * 3), owner=it_lead, custodian=sysadmin, owner_group="IT",
            criticality=1, lifecycle_stage="pending_disposal", stage_changed_days_ago=wait_days,
            notes="Queued for Thames ITAD WEEE collection batch WEEE-2026-Q4."))

    # Ordered & planned expansion kit (completes all lifecycle stages).
    out.append(Device(
        key="ordered:1", name="ESX-05 (expansion node)", category="hardware", subtype="Server",
        manufacturer="Dell", model="PowerEdge R760", os_name="VMware ESXi", os_version="8.0 U3",
        serial=_serial(rng, "OR"), hostname=None, location="Slough Data Centre",
        supplier="Dell Technologies", purchase_date=today - timedelta(days=12), purchase_cost=14950.0,
        warranty_end=None, owner=it_lead, custodian=sysadmin, owner_group="IT",
        criticality=4, lifecycle_stage="ordered", stage_changed_days_ago=12,
        notes="Ordered for Q1 hypervisor cluster capacity expansion."))
    out.append(Device(
        key="planned:1", name="FW-DC-02 (HA standby)", category="hardware", subtype="Network device",
        manufacturer="Fortinet", model="FortiGate 200F", os_name="FortiOS", os_version="7.4.5",
        serial=_serial(rng, "PL"), hostname=None, location="Slough Data Centre",
        supplier="Fortinet", purchase_date=today - timedelta(days=5), purchase_cost=7400.0,
        warranty_end=None, owner=it_lead, custodian=sysadmin, owner_group="IT",
        criticality=4, lifecycle_stage="planned", stage_changed_days_ago=5,
        notes="Planned HA failover pair for FW-DC-01 in Slough Data Centre."))

    # Retired and disposed kit: lifecycle history for the trend graphs & WEEE batches.
    for i in range(1, 11):
        make, model, os_name, os_ver, supplier, cost = LAPTOPS[i % 4]
        bought = today - timedelta(days=1500 + i * 30)
        disposed = today - timedelta(days=30 * i)
        out.append(Device(
            key=f"old:{i}", name=f"{make} {model}", category="hardware", subtype="Laptop", manufacturer=make,
            model=model, os_name=os_name, os_version=os_ver, serial=_serial(rng, "OLD"), hostname=None,
            location="London HQ", supplier=supplier, purchase_date=bought, purchase_cost=cost,
            warranty_end=bought + timedelta(days=365 * 3), lifecycle_stage="disposed" if i % 3 else "retired",
            stage_changed_days_ago=30 * i,
            disposal_date=disposed if i % 3 else None, disposal_method="wipe_recycle" if i % 3 else None,
            criticality=1))
    return out


# ------------------------------------------------------------------ software, cloud services, certificates, service accounts
def _other_assets(today: date, people: list[Person]) -> list[dict]:
    by_title = {p.title: p.email for p in people if not p.guest}
    it = by_title["Head of IT"]
    sysadmin = by_title["Systems Administrator"]
    infra = by_title["Infrastructure Engineer"]
    return [
        {"key": "cert:wildcard", "name": f"*.{DOMAIN}", "category": "certificate", "subtype": "TLS certificate",
         "hostname": f"*.{DOMAIN}", "end_of_life": today + timedelta(days=12), "supplier": "Sectigo", "owner": it,
         "criticality": 4, "notes": "Wildcard certificate on the tracking portal, Azure APIs and WMS front end."},
        {"key": "cert:www", "name": f"www.{DOMAIN}", "category": "certificate", "subtype": "TLS certificate",
         "hostname": f"web-01.corp.{DOMAIN}", "end_of_life": today + timedelta(days=210), "supplier": "Sectigo",
         "owner": it, "criticality": 3},
        {"key": "cert:wms", "name": f"wms-app-01.corp.{DOMAIN}", "category": "certificate",
         "subtype": "TLS certificate", "hostname": f"wms-app-01.corp.{DOMAIN}", "end_of_life": today + timedelta(days=95),
         "owner": it, "criticality": 4},
        {"key": "cert:tms", "name": f"tms-app-01.corp.{DOMAIN}", "category": "certificate",
         "subtype": "TLS certificate", "hostname": f"tms-app-01.corp.{DOMAIN}", "end_of_life": today + timedelta(days=150),
         "owner": it, "criticality": 4},
        {"key": "cert:edi", "name": f"edi-01.corp.{DOMAIN}", "category": "certificate", "subtype": "TLS certificate",
         "hostname": f"edi-01.corp.{DOMAIN}", "end_of_life": today - timedelta(days=4), "owner": it, "criticality": 3,
         "notes": "Expired: renewal raised with Avon IT."},
        {"key": "domain:main", "name": DOMAIN, "category": "certificate", "subtype": "Domain name",
         "end_of_life": today + timedelta(days=340), "supplier": "BT Business", "owner": it, "criticality": 4},
        {"key": "data:customers", "name": "Customer and consignee database", "category": "information",
         "subtype": "Customer data", "owner": by_title["Head of Operations"], "criticality": 4,
         "contains_personal_data": True, "location": "Slough Data Centre"},
        {"key": "data:hr", "name": "Employee records", "category": "information", "subtype": "HR data",
         "owner": by_title["HR Manager"], "criticality": 4, "contains_personal_data": True},
        {"key": "data:finance", "name": "Ledgers and payroll data", "category": "information",
         "subtype": "Financial data", "owner": by_title["Finance Director"], "criticality": 4,
         "contains_personal_data": True},
        {"key": "sw:office", "name": "Microsoft 365 Apps for enterprise", "category": "software",
         "subtype": "Application", "supplier": "Microsoft", "owner": it, "criticality": 3},
        {"key": "sw:veeam", "name": "Veeam Backup & Replication", "category": "software", "subtype": "Utility",
         "supplier": "Avon IT Services Ltd", "owner": it, "criticality": 4},
        {"key": "sw:defender", "name": "Microsoft Defender for Endpoint", "category": "software",
         "subtype": "Security tool", "supplier": "Microsoft", "owner": it, "criticality": 4},
        {"key": "sw:sage200", "name": "Sage 200 Client", "category": "software",
         "subtype": "Application", "supplier": "Sage", "owner": by_title["Financial Controller"], "criticality": 4,
         "contains_personal_data": True},
        {"key": "sw:sql2016", "name": "Microsoft SQL Server 2016", "category": "software",
         "subtype": "Application", "supplier": "Microsoft", "owner": it, "criticality": 4,
         "contains_personal_data": True, "end_of_life": today - timedelta(days=60),
         "notes": "Extended support ended; migration to SQL Server 2022 booked."},
        {"key": "cloud:hubspot", "name": "HubSpot Marketing Hub", "category": "cloud_service", "subtype": "SaaS",
         "supplier": "HubSpot", "owner": by_title["Marketing Manager"], "criticality": 2,
         "contains_personal_data": True},
        {"key": "cloud:jira", "name": "Jira Service Management", "category": "cloud_service", "subtype": "SaaS",
         "supplier": "Atlassian", "owner": it, "criticality": 3, "contains_personal_data": True},
        {"key": "cloud:bt", "name": "Leased line - Bristol (1 Gbps)", "category": "cloud_service",
         "subtype": "Managed service", "supplier": "BT Business", "owner": it, "criticality": 4,
         "location": "Bristol Distribution Centre"},
        {"key": "fac:dc", "name": "Slough colocation rack C3-14", "category": "facility", "subtype": "Data centre",
         "owner": it, "criticality": 4, "location": "Slough Data Centre"},
        {"key": "rec:isms", "name": "Information security policy", "category": "record", "subtype": "Policy",
         "owner": by_title["Information Security Analyst"], "criticality": 3},
        {"key": "rec:bcp", "name": "Business continuity plan", "category": "record", "subtype": "Procedure",
         "owner": by_title["Operations Director"], "criticality": 4},
        {"key": "svc:wms-sql", "name": "svc-wms-sql", "category": "service_account", "subtype": "Service account",
         "owner": sysadmin, "criticality": 4, "contains_personal_data": True,
         "notes": "Database service account used by WMS-APP-01/02 to connect to WMS-DB-01."},
        {"key": "svc:edi-as2", "name": "svc-edi-as2", "category": "service_account", "subtype": "Service account",
         "owner": infra, "criticality": 4, "contains_personal_data": True,
         "notes": "Automated AS2/SFTP interchange account on EDI-01."},
        {"key": "svc:veeam", "name": "svc-veeam-backup", "category": "service_account", "subtype": "Service account",
         "owner": infra, "criticality": 4,
         "notes": "Backup agent account with snapshot privileges across Slough DC VMs."},
        {"key": "svc:sage-db", "name": "svc-sage-ledger", "category": "service_account", "subtype": "Service account",
         "owner": sysadmin, "criticality": 4, "contains_personal_data": True,
         "notes": "Service account for Sage 200 nightly ledger sync."},
    ]


# ------------------------------------------------------------------ contracts and applications
def _contracts(today: date, people: list[Person]) -> list[dict]:
    t = {p.title: p.email for p in people if not p.guest}
    d = lambda n: today + timedelta(days=n)  # noqa: E731
    return [  # key, name, kind, supplier, owner, start, end, notice, auto renew, cost, covers (asset key prefixes)
        dict(key="dell-prosupport", name="Dell ProSupport - laptops and desktops", kind="warranty",
             supplier="Dell Technologies", owner=t["Head of IT"], start=d(-700), end=d(45), notice=30, auto=False,
             cost=8400, covers=("laptop:", "pc:", "loaner:")),
        dict(key="dell-servers", name="Dell ProSupport Plus - servers and storage", kind="support",
             supplier="Dell Technologies", owner=t["Head of IT"], start=d(-900), end=d(560), notice=60, auto=False,
             cost=11200, covers=("esxi:", "san:")),
        dict(key="applecare", name="AppleCare for Enterprise", kind="warranty", supplier="Apple",
             owner=t["Head of IT"], start=d(-400), end=d(330), notice=30, auto=True, cost=3100,
             covers=("laptop:eleanor.hart", "laptop:david.okafor", "laptop:james.whitfield", "loaner:3")),
        dict(key="m365-ea", name="Microsoft 365 E3/E5 subscription", kind="subscription", supplier="Microsoft",
             owner=t["Finance Director"], start=d(-300), end=d(65), notice=30, auto=True, cost=28400,
             covers=("sw:office", "sw:defender")),
        dict(key="azure-ea", name="Microsoft Azure Enterprise Agreement", kind="subscription", supplier="Microsoft",
             owner=t["Head of IT"], start=d(-225), end=d(140), notice=60, auto=True, cost=24600,
             covers=("vm:AZ-GW-01",)),
        dict(key="vmware", name="VMware vSphere Foundation subscription", kind="subscription",
             supplier="Broadcom (VMware)", owner=t["Head of IT"], start=d(-200), end=d(165), notice=60, auto=False,
             cost=19800, covers=("esxi:",)),
        dict(key="fortigate", name="FortiCare and FortiGuard bundle", kind="support", supplier="Fortinet",
             owner=t["Head of IT"], start=d(-356), end=d(9), notice=30, auto=False, cost=6200, covers=("fw:",)),
        dict(key="meraki", name="Meraki Enterprise licences", kind="licence", supplier="Cisco Meraki",
             owner=t["Head of IT"], start=d(-500), end=d(230), notice=30, auto=False, cost=5400,
             covers=("sw:", "ap:", "core:")),
        dict(key="zebra", name="Zebra OneCare - scanners", kind="support", supplier="Zebra Technologies",
             owner=t["Warehouse Manager"], start=d(-600), end=d(-14), notice=30, auto=False, cost=2900,
             covers=("scanner:",)),
        dict(key="hubspot", name="HubSpot Marketing Hub Professional", kind="subscription", supplier="HubSpot",
             owner=t["Marketing Manager"], start=d(-347), end=d(18), notice=30, auto=True, cost=9600,
             covers=("cloud:hubspot",), source_system="freshservice", external_id="FS-CON-1042",
             external_url=f"https://servicedesk.{DOMAIN}/contracts/1042"),
        dict(key="sage", name="Sage 200 Professional", kind="licence", supplier="Sage", owner=t["Financial Controller"],
             start=d(-250), end=d(115), notice=90, auto=True, cost=12400, covers=("vm:SAGE-01", "sw:sage200")),
        dict(key="atlassian", name="Atlassian Cloud (Jira Service Management)", kind="subscription",
             supplier="Atlassian", owner=t["Head of IT"], start=d(-120), end=d(245), notice=30, auto=True,
             cost=4300, covers=("cloud:jira",)),
        dict(key="bt-line", name="BT leased lines and SIP trunks", kind="support", supplier="BT Business",
             owner=t["Operations Director"], start=d(-800), end=d(295), notice=90, auto=False, cost=14800,
             covers=("cloud:bt",)),
        dict(key="avon-msp", name="Avon IT managed services", kind="support", supplier="Avon IT Services Ltd",
             owner=t["Head of IT"], start=d(-450), end=d(42), notice=90, auto=True, cost=36000, covers=("vm:",)),
        dict(key="sectigo", name="Sectigo certificate bundle", kind="certificate", supplier="Sectigo",
             owner=t["Head of IT"], start=d(-353), end=d(12), notice=14, auto=False, cost=780, covers=("cert:",)),
        dict(key="domain", name=f"Domain registration - {DOMAIN}", kind="domain", supplier="BT Business",
             owner=t["Head of IT"], start=d(-25), end=d(340), notice=30, auto=True, cost=45, covers=("domain:",)),
        dict(key="brightpay", name="Brightpay Connect", kind="subscription", supplier="Brightpay",
             owner=t["Payroll Officer"], start=d(-90), end=d(275), notice=30, auto=True, cost=1450, covers=()),
        dict(key="lease-lon", name="London HQ lease", kind="lease", supplier=None, owner=t["Finance Director"],
             start=d(-1400), end=d(420), notice=180, auto=False, cost=148000, covers=()),
        dict(key="lease-brs", name="Bristol distribution centre lease", kind="lease", supplier=None,
             owner=t["Operations Director"], start=d(-2000), end=d(1650), notice=365, auto=False, cost=312000,
             covers=()),
        dict(key="cyber", name="Cyber insurance policy", kind="insurance", supplier=None, owner=t["Finance Director"],
             start=d(-310), end=d(55), notice=30, auto=False, cost=7600, covers=()),
        dict(key="veeam", name="Veeam Data Platform Foundation", kind="licence", supplier="Avon IT Services Ltd",
             owner=t["Head of IT"], start=d(-150), end=d(215), notice=30, auto=True, cost=3600,
             covers=("vm:VEEAM", "sw:veeam")),
        dict(key="lenovo", name="Lenovo Premier Support", kind="warranty", supplier="Lenovo", owner=t["Head of IT"],
             start=d(-500), end=d(230), notice=30, auto=False, cost=2100, covers=()),
        dict(key="samsung", name="Samsung Knox Suite", kind="licence", supplier="Samsung Electronics",
             owner=t["Head of IT"], start=d(-60), end=d(305), notice=30, auto=True, cost=900, covers=()),
        dict(key="tms", name="Transport management system support", kind="support", supplier="Avon IT Services Ltd",
             owner=t["Head of Operations"], start=d(-700), end=d(30), notice=60, auto=False, cost=18500,
             covers=("vm:TMS",)),
    ]


def _apps(people: list[Person]) -> list[dict]:
    t = {p.title: p.email for p in people if not p.guest}
    return [  # key, name, status, hosting, owner, team, criticality, pii, classification, supplier, contracts, assets
        dict(key="wms", name="Warehouse Management System", hosting="on_prem", owner=t["Head of Operations"],
             team="Operations", crit=4, pii=True, cls="Confidential", supplier="Avon IT Services Ltd",
             contracts=("avon-msp",),
             assets=("vm:WMS-APP-01", "vm:WMS-APP-02", "vm:WMS-DB-01", "cert:wms", "svc:wms-sql", "sw:sql2016",
                     "data:customers"),
             description="Stock, picking and despatch for the Bristol distribution centre."),
        dict(key="tms", name="Transport Management System", hosting="on_prem", owner=t["Fleet Manager"],
             team="Operations", crit=4, pii=True, cls="Confidential", supplier="Avon IT Services Ltd",
             contracts=("tms",), assets=("vm:TMS-APP-01", "vm:TMS-DB-01", "cert:tms"),
             description="Route planning, driver allocation and proof of delivery."),
        dict(key="sage", name="Sage 200", hosting="on_prem", owner=t["Financial Controller"], team="Finance",
             crit=4, pii=True, cls="Confidential", supplier="Sage", contracts=("sage",),
             assets=("vm:SAGE-01", "sw:sage200", "data:finance", "svc:sage-db"),
             description="Ledgers, purchasing and management accounts."),
        dict(key="portal", name="Customer tracking portal", hosting="hybrid", owner=t["Customer Service Manager"],
             team="Customer Service", crit=3, pii=True, cls="Internal", supplier="Microsoft",
             contracts=("azure-ea",),
             assets=("vm:WEB-01", "vm:WEB-02", "cert:wildcard", "cert:www"),
             description="Customers track consignments and download proof of delivery across Slough DC and Azure."),
        dict(key="edi", name="EDI order gateway", hosting="hybrid", owner=t["Head of Operations"],
             team="Operations", crit=4, pii=True, cls="Confidential", supplier="Avon IT Services Ltd",
             contracts=("avon-msp", "azure-ea"), assets=("vm:EDI-01", "cert:edi", "svc:edi-as2"),
             description="Receives customer orders over AS2, SFTP and Azure webhooks."),
        dict(key="m365", name="Microsoft 365", hosting="saas", owner=t["Head of IT"], team="IT", crit=4, pii=True,
             cls="Confidential", supplier="Microsoft", contracts=("m365-ea",), assets=("sw:office", "sw:defender"),
             entra="00000003-0000-0ff1-ce00-000000000000", description="Email, Teams, SharePoint and OneDrive."),
        dict(key="hubspot", name="HubSpot", hosting="saas", owner=t["Marketing Manager"], team="Marketing", crit=2,
             pii=True, cls="Internal", supplier="HubSpot", contracts=("hubspot",), assets=("cloud:hubspot",),
             entra=gid("app", "hubspot"), confirmed_days_ago=410,
             description="Marketing email, forms and the prospect database."),
        dict(key="jira", name="Jira Service Management", hosting="saas", owner=t["Head of IT"], team="IT", crit=3,
             pii=True, cls="Internal", supplier="Atlassian", contracts=("atlassian",), assets=("cloud:jira",),
             entra=gid("app", "jira"), description="IT service desk and change management."),
        dict(key="brightpay", name="Brightpay", hosting="saas", owner=t["Payroll Officer"], team="Finance", crit=4,
             pii=True, cls="Restricted", supplier="Brightpay", contracts=("brightpay",), assets=("data:hr",),
             entra=gid("app", "brightpay"), description="Payroll and payslips."),
        dict(key="backup", name="Backup and recovery", hosting="on_prem", owner=t["Infrastructure Engineer"],
             team="IT", crit=4, pii=True, cls="Confidential", supplier="Avon IT Services Ltd", contracts=("veeam",),
             assets=("vm:VEEAM-01", "sw:veeam", "san:1", "svc:veeam"),
             description="Nightly backups of every server to SAN-01."),
        dict(key="identity", name="Active Directory and Entra ID", hosting="hybrid", owner=t["Systems Administrator"],
             team="IT", crit=4, pii=True, cls="Confidential", supplier="Microsoft", contracts=("m365-ea",),
             assets=("vm:DC-01", "vm:DC-02", "vm:CA-01"), description="Sign-in for every system."),
        dict(key="rds", name="Supervisor remote desktop", hosting="on_prem", owner=t["Warehouse Manager"],
             team="Warehouse", crit=2, pii=False, cls="Internal", supplier=None, contracts=(), assets=("vm:RDS-01",),
             confirmed_days_ago=430, description="Remote desktop for shift supervisors."),
    ]


# ------------------------------------------------------------------ Business services (#186)
def _services(today: date, people: list[Person]) -> list[dict]:
    """Business services delivering Harbourside Logistics' outcomes (none named 'Payroll' or 'Reseller support')."""
    t = {p.title: p.email for p in people if not p.guest}
    d = lambda n: today + timedelta(days=n)  # noqa: E731
    return [
        dict(
            key="fulfilment", name="Warehouse fulfilment & despatch", status="live", criticality=4,
            owner=t["Head of Operations"], team="Operations",
            rto=120, rpo=30, mtd=480, bia_reviewed=d(-150), bia_next=d(215), last_test=d(-110),
            plan_url=f"https://intranet.{DOMAIN}/bcp/warehouse-fulfilment",
            description="Picking, packing, barcode scanning and outbound despatch from Bristol Distribution Centre.",
            supporters=(("business_app", "wms"), ("business_app", "edi"), ("business_app", "rds"),
                        ("asset", "cloud:bt"), ("supplier", "Avon IT Services Ltd"), ("contract", "avon-msp")),
        ),
        dict(
            key="fleet", name="Fleet routing & delivery", status="live", criticality=4,
            owner=t["Fleet Manager"], team="Operations",
            rto=240, rpo=60, mtd=720, bia_reviewed=d(-190), bia_next=d(175), last_test=d(-160),
            plan_url=f"https://intranet.{DOMAIN}/bcp/fleet-routing",
            description="Route optimisation, driver allocation and live proof-of-delivery capture.",
            supporters=(("business_app", "tms"), ("business_app", "edi"), ("contract", "tms")),
        ),
        dict(
            key="tracking", name="Customer order tracking", status="live", criticality=3,
            owner=t["Customer Service Manager"], team="Customer Service",
            rto=240, rpo=60, mtd=1440, bia_reviewed=d(-390), bia_next=d(-25), last_test=d(-410),
            plan_url=f"https://intranet.{DOMAIN}/bcp/customer-tracking",
            description="Customer-facing portal and API for consignment status and POD downloads.",
            supporters=(("business_app", "portal"), ("business_app", "edi"), ("certificate", "cert:wildcard")),
        ),
        dict(
            key="finance", name="Finance & statutory reporting", status="live", criticality=4,
            owner=t["Finance Director"], team="Finance",
            rto=480, rpo=60, mtd=2880, bia_reviewed=d(-120), bia_next=d(245), last_test=d(-140),
            plan_url=f"https://intranet.{DOMAIN}/bcp/finance-payroll",
            description="General ledger, invoicing, payroll runs and HMRC submissions.",
            supporters=(("business_app", "sage"), ("business_app", "brightpay"),
                        ("contract", "sage"), ("supplier", "Sage")),
        ),
        dict(
            key="comms", name="Workforce email & collaboration", status="live", criticality=3,
            owner=t["Head of IT"], team="IT",
            rto=240, rpo=15, mtd=1440, bia_reviewed=d(-100), bia_next=d(265), last_test=d(-85),
            plan_url=f"https://intranet.{DOMAIN}/bcp/email-collaboration",
            description="Corporate email, Teams meetings, SharePoint document collaboration and identity sign-in.",
            supporters=(("business_app", "m365"), ("business_app", "identity"),
                        ("contract", "m365-ea"), ("supplier", "Microsoft")),
        ),
        dict(
            key="it_ops", name="IT service desk & resilience", status="live", criticality=3,
            owner=t["Head of IT"], team="IT",
            rto=240, rpo=60, mtd=1440, bia_reviewed=d(-90), bia_next=d(275), last_test=d(-60),
            plan_url=f"https://intranet.{DOMAIN}/bcp/it-resilience",
            description="Incident response, change management, directory services and nightly disaster recovery.",
            supporters=(("business_app", "jira"), ("business_app", "backup"), ("business_app", "identity")),
        ),
        dict(
            key="marketing", name="Marketing & lead generation", status="live", criticality=2,
            owner=t["Marketing Manager"], team="Marketing",
            rto=1440, rpo=1440, mtd=4320, bia_reviewed=None, bia_next=None, last_test=None,
            plan_url=None,
            description="Inbound enquiries, prospect nurturing and campaign analytics.",
            supporters=(("business_app", "hubspot"), ("contract", "hubspot")),
        ),
        dict(
            key="partner_api", name="Partner freight API", status="planned", criticality=3,
            owner=t["Head of Operations"], team="Operations",
            rto=240, rpo=60, mtd=720, bia_reviewed=None, bia_next=None, last_test=None,
            plan_url=None,
            description="Planned REST API for third-party hauliers to submit consignment manifests.",
            supporters=(),
        ),
    ]


# ------------------------------------------------------------------ Azure UK South cloud topology
def _azure() -> dict:
    """Azure subscription, resource groups, VNet, Private Endpoint, App Services, SQL DB, Key Vault & Storage."""
    sub = AZURE_SUB_ID
    rg_portal = "rg-customer-portal-prod"
    rg_edi = "rg-integration-prod"
    rg_net = "rg-shared-network-prod"

    def rid(rg: str, provider_type: str, name: str) -> str:
        return f"/subscriptions/{sub}/resourcegroups/{rg}/providers/{provider_type}/{name}"

    vnet_id = rid(rg_net, "microsoft.network/virtualnetworks", "vnet-harbourside-uksouth")
    kv_id = rid(rg_net, "microsoft.keyvault/vaults", "kv-harbourside-prod")
    sql_server_id = rid(rg_portal, "microsoft.sql/servers", "sql-harbourside-prod")
    sqldb_id = f"{sql_server_id}/databases/sqldb-consignments"
    st_pod_id = rid(rg_portal, "microsoft.storage/storageaccounts", "stharboursidepod")
    st_edi_id = rid(rg_edi, "microsoft.storage/storageaccounts", "stharboursideedi")
    app_track_id = rid(rg_portal, "microsoft.web/sites", "app-tracking-api")
    app_edi_id = rid(rg_edi, "microsoft.web/sites", "app-edi-webhook")
    pe_sql_id = rid(rg_net, "microsoft.network/privateendpoints", "pe-sqldb-consignments")
    vm_gw_id = rid(rg_net, "microsoft.compute/virtualmachines", "az-gw-01")

    return {
        "subscription_id": sub,
        "subscription_name": "Harbourside Production (UK South)",
        "location": "uksouth",
        "resource_groups": [
            {"key": "az:rg-portal", "name": rg_portal, "id": f"/subscriptions/{sub}/resourcegroups/{rg_portal}",
             "criticality": 4, "pii": True},
            {"key": "az:rg-edi", "name": rg_edi, "id": f"/subscriptions/{sub}/resourcegroups/{rg_edi}",
             "criticality": 4, "pii": True},
            {"key": "az:rg-net", "name": rg_net, "id": f"/subscriptions/{sub}/resourcegroups/{rg_net}",
             "criticality": 4, "pii": False},
        ],
        "vnet": {
            "key": "az:vnet", "name": "vnet-harbourside-uksouth", "rg": rg_net, "id": vnet_id,
            "address_prefixes": ["10.40.0.0/16"],
            "subnets": [
                {"name": "snet-gateway", "prefix": "10.40.1.0/24"},
                {"name": "snet-app", "prefix": "10.40.2.0/24"},
                {"name": "snet-pe", "prefix": "10.40.3.0/24"},
            ],
            "criticality": 4, "pii": False,
        },
        "resources": [
            {"key": "az:kv", "name": "kv-harbourside-prod", "rg": rg_net, "id": kv_id,
             "azure_type": "microsoft.keyvault/vaults", "criticality": 4, "pii": True, "apps": ("portal", "edi"),
             "notes": "Holds TLS keys, database credentials and EDI signing secrets."},
            {"key": "az:sqldb", "name": "sqldb-consignments", "rg": rg_portal, "id": sqldb_id,
             "azure_type": "microsoft.sql/servers/databases", "criticality": 4, "pii": True, "apps": ("portal",),
             "notes": "Azure SQL database backing customer consignment tracking and POD lookups."},
            {"key": "az:st-pod", "name": "stharboursidepod", "rg": rg_portal, "id": st_pod_id,
             "azure_type": "microsoft.storage/storageaccounts", "criticality": 3, "pii": True, "apps": ("portal",),
             "notes": "Blob storage for signed proof-of-delivery photographs."},
            {"key": "az:st-edi", "name": "stharboursideedi", "rg": rg_edi, "id": st_edi_id,
             "azure_type": "microsoft.storage/storageaccounts", "criticality": 4, "pii": True, "apps": ("edi",),
             "notes": "Archive of inbound AS2/webhook customer order payloads."},
            {"key": "az:app-tracking", "name": "app-tracking-api", "rg": rg_portal, "id": app_track_id,
             "azure_type": "microsoft.web/sites", "host_names": [f"tracking-api.{DOMAIN}"],
             "principal_id": gid("mi", "app-tracking-api"),
             "depends_on": [
                 {"resource_id": kv_id, "roles": ["Key Vault Secrets User"]},
                 {"resource_id": st_pod_id, "roles": ["Storage Blob Data Contributor"]},
             ],
             "connections": [{"name": "sqldb-consignments", "resource_id": sqldb_id}],
             "criticality": 4, "pii": True, "apps": ("portal",),
             "notes": "Public API serving consignment tracking updates to WEB-01/02 and mobile customers."},
            {"key": "az:app-edi", "name": "app-edi-webhook", "rg": rg_edi, "id": app_edi_id,
             "azure_type": "microsoft.web/sites", "host_names": [f"edi-hook.{DOMAIN}"],
             "principal_id": gid("mi", "app-edi-webhook"),
             "depends_on": [
                 {"resource_id": kv_id, "roles": ["Key Vault Secrets User"]},
                 {"resource_id": st_edi_id, "roles": ["Storage Blob Data Contributor"]},
             ],
             "connections": [],
             "criticality": 4, "pii": True, "apps": ("edi",),
             "notes": "Inbound webhook receiver forwarding partner orders to on-prem EDI-01."},
        ],
        "private_endpoints": [
            {"key": "az:pe-sql", "name": "pe-sqldb-consignments", "rg": rg_net, "id": pe_sql_id,
             "subnet_id": f"{vnet_id}/subnets/snet-pe",
             "targets": [{"resource_id": sql_server_id, "group_ids": ["sqlServer"], "manual": False}],
             "criticality": 4, "pii": False, "apps": ("portal",),
             "notes": "Private Link endpoint exposing sqldb-consignments inside vnet-harbourside-uksouth."},
        ],
        "vm_gw": {
            "device_key": "vm:AZ-GW-01", "rg": rg_net, "id": vm_gw_id, "vm_id": gid("azvm-id", "AZ-GW-01"),
            "subnet_ids": [f"{vnet_id}/subnets/snet-gateway"],
            "principal_id": gid("mi", "az-gw-01"),
            "depends_on": [{"resource_id": kv_id, "roles": ["Key Vault Secrets User"]}],
        },
    }


# ------------------------------------------------------------------ Observed server connections (#185)
def _observed_connections() -> list[dict]:
    """Server-to-server network observations from Defender advanced hunting:
    - state='pending': left unreviewed so Suggestions shows live Accept/Dismiss dependency proposals.
    - state='accepted': recorded as active observed:defender EntityLink edges with port/process evidence.
    - state='fading': accepted edge whose traffic stopped >30 days ago (shows ageing evidence).
    """
    return [
        # Unreviewed -> live Suggestions in Governance Inbox!
        dict(src="vm:WMS-APP-02", dst="vm:WMS-DB-01", port=1433, process="sqlservr.exe",
             days=13, count=1840, state="pending"),
        dict(src="vm:TMS-APP-01", dst="vm:SAGE-01", port=443, process="w3wp.exe",
             days=10, count=310, state="pending"),
        dict(src="vm:RDS-01", dst="vm:PRINT-01", port=9100, process="spoolsv.exe",
             days=12, count=640, state="pending"),
        dict(src="vm:WEB-01", dst="vm:EDI-01", port=8443, process="nginx",
             days=7, count=195, state="pending"),
        dict(src="vm:SIEM-01", dst="vm:DC-01", port=5985, process="svchost.exe",
             days=14, count=2200, state="pending"),
        # Accepted -> active observed:defender edges in Explorer with evidence!
        dict(src="vm:WMS-APP-01", dst="vm:WMS-DB-01", port=1433, process="sqlservr.exe",
             days=14, count=4120, state="accepted"),
        dict(src="vm:TMS-APP-01", dst="vm:TMS-DB-01", port=5432, process="postgres",
             days=14, count=2950, state="accepted"),
        dict(src="vm:WEB-01", dst="vm:TMS-APP-01", port=443, process="node",
             days=13, count=1480, state="accepted"),
        dict(src="vm:WEB-02", dst="vm:TMS-APP-01", port=443, process="node",
             days=13, count=1390, state="accepted"),
        # Fading -> accepted edge unseen for 38 days!
        dict(src="vm:TEST-WMS-01", dst="vm:WMS-DB-01", port=1433, process="sqlservr.exe",
             days=8, count=120, state="fading", last_seen_days_ago=38),
    ]


# ------------------------------------------------------------------ Software requests (#1.1)
def _software_requests(today: date, people: list[Person]) -> list[dict]:
    t = {p.title: p.email for p in people if not p.guest}
    d = lambda n: today + timedelta(days=n)  # noqa: E731
    return [
        dict(
            ticket="SR-4102", name="HubSpot Marketing Hub", app_type="web_saas", supplier="HubSpot",
            asset="cloud:hubspot", requester=t["Digital Marketing Executive"], owner=t["Marketing Manager"],
            purpose="internal", deployment="saas", cost=9600, decision="approved_conditions",
            decision_date=d(-350), decided_by=t["Head of IT"], contains_pii="yes", ai_used="yes",
            dpia_required="yes", grc_ref="DPIA-2025-019",
            conditions="Approved on condition that HubSpot signs Harbourside's UK GDPR DPA before first renewal.",
            description="Marketing automation, forms and prospect CRM.",
            reviews=[
                ("compliance_dpia", "approved_conditions", t["Information Security Analyst"], d(-355), "DPIA required; DPA outstanding."),
                ("compliance_supplier", "approved_conditions", t["Contracts Manager"], d(-354), "SOC 2 reviewed; awaiting countersigned DPA."),
                ("infrastructure", "approved", t["Infrastructure Engineer"], d(-353), "Entra ID SSO enforced."),
                ("secops", "approved", t["Information Security Analyst"], d(-352), "MFA and audit logging verified."),
                ("senior_it", "approved_conditions", t["Head of IT"], d(-350), "Proceed with 12-month review condition."),
            ],
        ),
        dict(
            ticket="SR-4118", name="Jira Service Management", app_type="web_saas", supplier="Atlassian",
            asset="cloud:jira", requester=t["Service Desk Analyst"], owner=t["Head of IT"],
            purpose="internal", deployment="saas", cost=4300, decision="approved",
            decision_date=d(-130), decided_by=t["Head of IT"], contains_pii="yes", ai_used="no",
            dpia_required="yes", grc_ref="DPIA-2026-004",
            description="IT service desk ticketing and change approvals.",
            reviews=[
                ("compliance_dpia", "approved", t["Information Security Analyst"], d(-135), "EU/UK data residency selected."),
                ("compliance_supplier", "approved", t["Contracts Manager"], d(-134), "ISO 27001 & DPA in place."),
                ("infrastructure", "approved", t["Infrastructure Engineer"], d(-133), "SAML SSO via Entra ID."),
                ("secops", "approved", t["Information Security Analyst"], d(-132), "Approved."),
                ("senior_it", "approved", t["Head of IT"], d(-130), "Approved for production rollout."),
            ],
        ),
        dict(
            ticket="SR-4145", name="Visual Studio Code", app_type="windows", supplier="Microsoft",
            asset=None, requester=t["Infrastructure Engineer"], owner=t["Head of IT"],
            purpose="internal", deployment="installed", cost=0, decision="approved",
            decision_date=d(-95), decided_by=t["Head of IT"], contains_pii="no", ai_used="no",
            dpia_required="no", grc_ref=None,
            description="Code and Infrastructure-as-Code editor for IT engineering scripts.",
            reviews=[
                ("compliance_dpia", "not_required", t["Information Security Analyst"], d(-98), "No personal data processed."),
                ("compliance_supplier", "approved", t["Contracts Manager"], d(-97), "Existing approved vendor (Microsoft)."),
                ("infrastructure", "approved", t["Infrastructure Engineer"], d(-96), "Packaged via Intune."),
                ("secops", "approved", t["Information Security Analyst"], d(-96), "Telemetry restricted; extensions reviewed."),
                ("senior_it", "approved", t["Head of IT"], d(-95), "Approved."),
            ],
        ),
        dict(
            ticket="SR-4189", name="Unverified AI Desktop Assistant", app_type="windows", supplier=None,
            asset=None, requester=t["Sales Executive"], owner=t["Head of Sales"],
            purpose="internal", deployment="installed", cost=1200, decision="denied",
            decision_date=d(-32), decided_by=t["Head of IT"], contains_pii="yes", ai_used="yes",
            dpia_required="yes", grc_ref="DPIA-2026-031",
            conditions=None,
            description="Desktop AI assistant for drafting customer proposals from local files.",
            reviews=[
                ("compliance_dpia", "rejected", t["Information Security Analyst"], d(-35), "No UK/EU data residency or opt-out from model training."),
                ("compliance_supplier", "rejected", t["Contracts Manager"], d(-34), "No ISO 27001/SOC 2 or DPA offered."),
                ("infrastructure", "not_required", t["Infrastructure Engineer"], d(-33), "Stopped following compliance rejection."),
                ("secops", "rejected", t["Information Security Analyst"], d(-33), "Uploads local documents to third-party cloud."),
                ("senior_it", "rejected", t["Head of IT"], d(-32), "Denied. Use Microsoft 365 Copilot instead."),
            ],
        ),
        dict(
            ticket="SR-4203", name="WinRAR", app_type="windows", supplier=None,
            asset=None, requester=t["Operations Coordinator"], owner=t["Head of Operations"],
            purpose="internal", deployment="installed", cost=0, decision="denied",
            decision_date=d(-18), decided_by=t["Head of IT"], contains_pii="no", ai_used="no",
            dpia_required="no", grc_ref=None,
            description="File archiving utility requested to open supplier ZIP/RAR manifests.",
            reviews=[
                ("compliance_dpia", "not_required", t["Information Security Analyst"], d(-20), "No personal data."),
                ("secops", "rejected", t["Information Security Analyst"], d(-19), "Historic CVE exposure; Windows 11 supports RAR natively."),
                ("senior_it", "rejected", t["Head of IT"], d(-18), "Denied — use built-in Windows archive support."),
            ],
        ),
        dict(
            ticket="SR-4214", name="Miro Enterprise", app_type="web_saas", supplier=None,
            asset=None, requester=t["Content Lead"], owner=t["Marketing Manager"],
            purpose="internal", deployment="saas", cost=2800, decision="withdrawn",
            decision_date=d(-11), decided_by=t["Marketing Manager"], contains_pii="no", ai_used="yes",
            dpia_required="no", grc_ref=None,
            description="Collaborative whiteboarding tool for campaign workshops.",
            reviews=[
                ("compliance_dpia", "not_required", t["Information Security Analyst"], d(-14), "No personal data."),
                ("senior_it", "not_recorded", None, None, "Withdrawn — team adopted Microsoft Whiteboard."),
            ],
        ),
    ]


# ------------------------------------------------------------------ Lifecycle workflows (#201-#206, #95)
def _lifecycle(today: date, people: list[Person]) -> dict:
    t = {p.title: p.email for p in people if not p.guest}
    return {
        "checkout_terms": (
            "Harbourside Logistics Equipment Loan Policy (v2.1): Loaned devices remain the property of "
            "Harbourside Logistics Ltd, must stay encrypted, must not be shared, and must be returned to IT "
            "on or before the expected return date or on leaving the company."
        ),
        "checkouts": [
            # Overdue loan (9 days past due -> triggers loan_overdue)
            dict(asset="loaner:1", recipient=f"ryan.murphy@{DOMAIN}", out_days=-28, expected_days=-9,
                 accepted=True, notes="Temporary cover while primary laptop was re-imaged."),
            # Loan due in 3 days (-> triggers loan_due)
            dict(asset="loaner:2", recipient=f"chloe.bennett@{DOMAIN}", out_days=-11, expected_days=3,
                 accepted=True, notes="Customer roadshow presentation loaner."),
            # Loan awaiting staff acceptance
            dict(asset="loaner:3", recipient=f"lewis.grant@{DOMAIN}", out_days=-2, expected_days=28,
                 accepted=False, require_acceptance=True, notes="Onboarding tablet for warehouse induction."),
            # Returned historical checkouts (good & damaged)
            dict(asset="loaner:4", recipient=f"ethan.clarke@{DOMAIN}", out_days=-90, returned_days=-55,
                 expected_days=-60, accepted=True, return_condition="damaged",
                 notes="Loaned for trade conference.", return_notes="USB-C charging port loose on return; logged RMA."),
            dict(asset="loaner:1", recipient=f"sofia.rossi@{DOMAIN}", out_days=-130, returned_days=-110,
                 expected_days=-105, accepted=True, return_condition="good",
                 notes="Client site visit.", return_notes="Returned clean with charger."),
        ],
        "repairs": [
            # Overdue open repair (19 days -> triggers repair_overdue)
            dict(asset="scanner:3", fault="Cracked touchscreen glass dropped on night shift",
                 repaired_by="Zebra Repair Depot UK", supplier="Zebra Technologies", rma="ZBR-RMA-88412",
                 sent_days=-19, returned_days=None, cost=None, warranty_claim=False,
                 outcome=None, data_check="wiped",
                 notes="Spare issued to Bristol warehouse while Zebra replaces digitiser."),
            # Open in-SLA warranty repair (4 days)
            dict(asset="loaner:4", fault="USB-C charging port intermittent power loss",
                 repaired_by="Dell ProSupport Depot", supplier="Dell Technologies", rma="DLL-RMA-44109",
                 sent_days=-4, returned_days=None, cost=0, warranty_claim=True,
                 outcome=None, data_check="encrypted",
                 notes="Covered under Dell ProSupport warranty."),
            # Historical closed repairs
            dict(asset="scanner:7", fault="Barcode laser trigger stuck",
                 repaired_by="Zebra Repair Depot UK", supplier="Zebra Technologies", rma="ZBR-RMA-79201",
                 sent_days=-115, returned_days=-103, cost=185.00, warranty_claim=False,
                 outcome="repaired", data_check="wiped", notes="Trigger module replaced and recalibrated."),
            dict(asset=f"laptop:thomas.reid@{DOMAIN}", fault="Swollen battery detected during health check",
                 repaired_by="Dell ProSupport On-site", supplier="Dell Technologies", rma="DLL-RMA-39802",
                 sent_days=-75, returned_days=-72, cost=0, warranty_claim=True,
                 outcome="replaced", data_check="encrypted", notes="Battery replaced next-business-day."),
        ],
        "moves": [
            # Overdue in-transit move (10 days -> triggers transit_overdue)
            dict(asset="transit:1", from_loc="London HQ — IT Store", to_loc="Manchester Office",
                 from_user=None, to_user=f"isla.morgan@{DOMAIN}", moved_days=-10, status="in_transit",
                 stage_before="in_stock", reason="Hardware refresh for Manchester sales analyst."),
            # Active recent in-transit move (2 days)
            dict(asset="transit:2", from_loc="London HQ — IT Store", to_loc="Bristol Distribution Centre",
                 from_user=None, to_user=t["Warehouse Manager"], moved_days=-2, status="in_transit",
                 stage_before="in_stock", reason="Replacement scanner for damaged unit scanner:3."),
            # Completed moves
            dict(asset=f"laptop:lewis.grant@{DOMAIN}", from_loc="London HQ — IT Store", to_loc="Manchester Office",
                 from_user=None, to_user=f"lewis.grant@{DOMAIN}", moved_days=-12, received_days=-11,
                 status="received", stage_before="in_stock", reason="New starter onboarding shipment."),
            dict(asset="pc:7", from_loc="London HQ — IT Store", to_loc="London HQ",
                 from_user=None, to_user=None, moved_days=-65, received_days=-64,
                 status="done", stage_before="in_stock", reason="Boardroom AV refresh."),
            dict(asset="scanner:12", from_loc="Bristol Distribution Centre — IT Cage",
                 to_loc="Bristol Distribution Centre", from_user=None, to_user=t["Warehouse Manager"],
                 moved_days=-45, received_days=-45, status="done", stage_before="in_stock",
                 reason="Issued from Bristol IT Cage for peak season."),
        ],
        "disposal_batches": [
            # Closed WEEE batch with full certificates covering old:2, old:4, old:5, old:7, old:8, old:10
            # (leaving old:1 WITHOUT evidence so disposal_without_evidence triggers cleanly!)
            dict(reference="WEEE-2026-Q3", status="closed", closed_days=-45, method="wipe_recycle",
                 sanitisation="purge", performed_by="Thames ITAD Ltd", destination="Thames ITAD Recycling Centre, Reading",
                 carrier="Thames Secure Logistics", recycler="Thames ITAD Ltd",
                 notes="Q3 quarterly WEEE collection from London HQ IT Store.",
                 assets=("old:2", "old:4", "old:5", "old:7", "old:8", "old:10"),
                 evidence=(
                     ("certificate", "COD-THAMES-2026-0842", "https://thames-itad.example/certs/COD-2026-0842"),
                     ("waste_transfer_note", "WTN-2026-Q3-4419", "https://thames-itad.example/wtn/WTN-2026-Q3-4419"),
                 )),
            # Open WEEE batch holding pending_disposal laptops
            dict(reference="WEEE-2026-Q4", status="open", closed_days=None, method="wipe_recycle",
                 sanitisation="purge", performed_by="Thames ITAD Ltd", destination="Thames ITAD Recycling Centre, Reading",
                 carrier="Thames Secure Logistics", recycler="Thames ITAD Ltd",
                 notes="Awaiting next scheduled WEEE pickup at end of quarter.",
                 assets=("disp:1", "disp:2", "disp:3"),
                 evidence=()),
        ],
        "stock_levels": [
            # 4 in stock vs min 5 -> 1 short (triggers stock_below_minimum!)
            ("London HQ — IT Store", "hardware", "Latitude 7450", 5),
            # 2 in stock vs min 2 -> healthy
            ("London HQ — IT Store", "hardware", "MacBook Pro 14 M4", 2),
            # 2 in stock vs min 3 -> 1 short (triggers stock_below_minimum!)
            ("Bristol Distribution Centre — IT Cage", "hardware", "TC52ax", 3),
        ],
        "stock_takes": [
            dict(location="Bristol Distribution Centre", status="finished", started_days=-21, finished_days=-20,
                 started_by=t["Warehouse Manager"],
                 # Leave 2 Bristol assets unscanned (missing) and include 1 London asset scanned here (wrong_place)
                 skip_keys=("scanner:4", "printer:4"), wrong_place_keys=("pc:6",)),
            dict(location="London HQ — IT Store", status="open", started_days=-2, finished_days=None,
                 started_by=t["Systems Administrator"],
                 scan_keys=("spare:lt:1", "spare:lt:2", "spare:mac:1")),
        ],
    }


# ------------------------------------------------------------------ Governance: tags, custom fields, alerts, roles
def _governance(people: list[Person]) -> dict:
    t = {p.title: p.email for p in people if not p.guest}
    return {
        "custom_fields": [
            dict(key="cost_centre", label="Cost centre", type="choice", categories=[],
                 choices=["CC-100 Leadership", "CC-200 Finance", "CC-300 Operations & Fleet",
                          "CC-400 Bristol Warehouse", "CC-500 IT & Infrastructure", "CC-600 Sales & Marketing"],
                 help_text="Budget code charged for renewals and replacements.", rank=1),
            dict(key="backup_tier", label="Backup tier", type="choice",
                 categories=["hardware", "virtual", "cloud_service"],
                 choices=["Tier 1 (Hourly)", "Tier 2 (Nightly)", "Tier 3 (Weekly)", "Not backed up"],
                 help_text="Disaster recovery backup schedule for servers and cloud data.", rank=2),
            dict(key="iso_scope", label="ISO 27001 ISMS scope", type="yes_no_unknown", categories=[],
                 choices=[], help_text="Whether the asset sits inside Harbourside's ISO 27001 certification boundary.",
                 rank=3),
        ],
        "tags": ["Crown jewels", "ISO 27001 in-scope", "Personal data", "Cloud production",
                 "Bristol Warehouse", "Finance & PCI", "Legacy / EOL"],
        "tag_rules": [
            ("Cloud production assets", "Cloud production", "category=cloud_service"),
            ("Bristol Warehouse assets", "Bristol Warehouse", "department=Warehouse"),
            ("Finance department assets", "Finance & PCI", "department=Finance"),
            ("Confidential information & systems", "ISO 27001 in-scope", "classification=Confidential"),
        ],
        "hand_tags": {
            "Crown jewels": ["vm:WMS-APP-01", "vm:WMS-APP-02", "vm:WMS-DB-01", "vm:TMS-APP-01", "vm:TMS-DB-01",
                             "vm:EDI-01", "vm:SAGE-01", "vm:DC-01", "vm:DC-02", "san:1", "fw:3", "core:1",
                             "vm:AZ-GW-01", "data:customers", "data:finance", "cert:wildcard"],
            "Legacy / EOL": ["vm:WMS-DB-01", "vm:EDI-01", "sw:sql2016", "scanner:1", "scanner:2",
                             "scanner:3", "scanner:4", "scanner:5"],
            "Personal data": ["data:customers", "data:hr", "data:finance", "cloud:hubspot", "vm:WMS-DB-01",
                              "vm:SAGE-01", "vm:EDI-01"],
        },
        "saved_filters": [
            ("Critical servers and VMs", "category=virtual&category=hardware&subtype=Server&subtype=Virtual+machine"),
            ("Warranties due within 90 days", "filter=warranty_due&sort=warranty_end&dir=asc"),
            ("Assets with no owner", "filter=no_owner"),
            ("Bristol Distribution Centre kit", "department=Warehouse"),
            ("Cloud & SaaS estate", "category=cloud_service"),
        ],
        "coverage_alerts": [
            dict(name="Intune endpoints missing Defender", enabled=True, pairs=["intune:defender"],
                 grace_days=7, asset_filter="", people=[t["Head of IT"], t["Information Security Analyst"]],
                 teams=["IT"]),
            dict(name="Defender endpoints missing Intune", enabled=True, pairs=["defender:intune"],
                 grace_days=7, asset_filter="", people=[t["Systems Administrator"]], teams=["IT"]),
        ],
        "email_alerts": [
            dict(name="Weekly IT renewals and expiries", enabled=True,
                 kinds={"warranty": 60, "support": 90, "renewal": 60, "end_of_life": 90},
                 frequency="weekly", weekday=0, send_to_owners=True,
                 people=[t["Head of IT"], t["Finance Director"]]),
            dict(name="Monthly security and governance digest", enabled=True,
                 kinds={"supplier_review": 30, "confirmation": 0, "licence_reclaim": 0},
                 frequency="monthly", month_day=1, send_to_owners=False,
                 people=[t["Information Security Analyst"], t["HR Manager"]]),
        ],
        "custom_roles": [
            dict(name="External ISO Auditor", permissions={
                "areas": {"assets": "view", "people": "view", "contracts": "view", "suppliers": "view",
                          "requests": "view", "licences": "view", "sites": "view", "apps": "view"},
                "actions": ["see_reports"],
            }),
            dict(name="Warehouse Operations Lead", permissions={
                "areas": {"assets": "edit", "people": "view", "contracts": "view", "suppliers": "view",
                          "requests": "none", "licences": "none", "sites": "none", "apps": "none"},
                "actions": ["run_stock_takes", "see_reports"],
            }),
        ],
        "service_accounts": [
            dict(name="Power BI Reporting Export", role="viewer",
                 description="Read-only API account feeding executive compliance dashboards in Power BI."),
            dict(name="SIEM Asset Enrichment Feed", role="viewer",
                 description="Streams asset criticality, owner and service context into SIEM-01."),
        ],
    }


# ------------------------------------------------------------------ Microsoft 365
SKUS = [  # sku id, part number, product name, applies to, seats
    ("05e9a617-0261-4cee-bb44-138d3ef5d965", "SPE_E3", "Microsoft 365 E3", "User", 55),
    ("06ebc4ee-1bb5-47dd-8120-11324bc54e06", "SPE_E5", "Microsoft 365 E5", "User", 8),
    ("c5928f49-12ba-48f7-ada3-0d743a3601d5", "VISIOCLIENT", "Visio Plan 2", "User", 5),
    ("f8a1db68-be16-40ed-86d5-cb42ce701560", "POWER_BI_PRO", "Power BI Pro", "User", 12),
    ("6070a4c8-34c6-4937-8dfb-39bbc6397a60", "MEETING_ROOM", "Microsoft Teams Rooms Standard", "User", 3),
    ("4b585984-651b-448a-9e53-3b10f069cf7f", "DESKLESSPACK", "Office 365 F3", "User", 10),
]
ROLE_DEFS = {"62e90394-69f5-4237-9190-012177145e10": "Global Administrator",
             "29232cdf-9323-42fd-ade2-1d097af3e4de": "Exchange Administrator",
             "fe930be7-5e62-47db-91af-98c3a49a38b1": "User Administrator",
             "f28a1f50-f6e7-4571-818b-6a12f2af6b6c": "SharePoint Administrator",
             "194ae4cb-b126-40b2-bd5b-6091b380977d": "Security Administrator",
             "f2ef992c-3afb-46b9-b7cf-a126ee74c451": "Global Reader"}


def _m365(people: list[Person]) -> dict:
    t = {p.title: p.email for p in people if not p.guest}
    staff = [p for p in people if not p.guest]
    msp_guest = next(p for p in people if p.guest and p.department == "MSP").email
    e5 = {t[x] for x in ("Managing Director", "Finance Director", "Head of IT", "Systems Administrator",
                         "Information Security Analyst", "Infrastructure Engineer", "Financial Controller",
                         "HR Manager")}
    licences = []
    for p in staff:
        if p.department == "Warehouse" and p.title.startswith(("Warehouse Operative", "Goods-in", "Despatch")):
            licences.append((p.email, "4b585984-651b-448a-9e53-3b10f069cf7f"))
        else:
            licences.append((p.email, "06ebc4ee-1bb5-47dd-8120-11324bc54e06" if p.email in e5
                             else "05e9a617-0261-4cee-bb44-138d3ef5d965"))
        if p.department in ("Finance", "Leadership") or p.title in ("Operations Analyst", "Sales Analyst"):
            licences.append((p.email, "f8a1db68-be16-40ed-86d5-cb42ce701560"))
        if p.title in ("Transport Planner", "Infrastructure Engineer", "Designer"):
            licences.append((p.email, "c5928f49-12ba-48f7-ada3-0d743a3601d5"))
    roles = [(t["Head of IT"], "62e90394-69f5-4237-9190-012177145e10"),
             (t["Systems Administrator"], "62e90394-69f5-4237-9190-012177145e10"),
             (t["Infrastructure Engineer"], "29232cdf-9323-42fd-ade2-1d097af3e4de"),
             (t["Service Desk Analyst"], "fe930be7-5e62-47db-91af-98c3a49a38b1"),
             (t["Information Security Analyst"], "194ae4cb-b126-40b2-bd5b-6091b380977d"),
             (t["Information Security Analyst"], "f2ef992c-3afb-46b9-b7cf-a126ee74c451"),
             (t["Content Lead"], "f28a1f50-f6e7-4571-818b-6a12f2af6b6c"),
             # External MSP guest still holding Global Reader (triggers guest_privilege review!)
             (msp_guest, "f2ef992c-3afb-46b9-b7cf-a126ee74c451")]
    enterprise = [  # app id, name, publisher, owners (emails), users assigned
        (gid("app", "hubspot"), "HubSpot", "HubSpot, Inc.", [t["Marketing Manager"]], 9),
        (gid("app", "jira"), "Atlassian Cloud", "Atlassian", [t["Head of IT"], t["Service Desk Analyst"]], 60),
        (gid("app", "brightpay"), "Brightpay Connect", "Brightpay", [t["Payroll Officer"]], 4),
        (gid("app", "zoom"), "Zoom", "Zoom Video Communications", [], 14),
        (gid("app", "docusign"), "DocuSign", "DocuSign", [t["Contracts Manager"]], 6),
        (gid("app", "fleet"), "Fleet telematics portal", "Avon IT Services Ltd",
         [t["Fleet Manager"], msp_guest], 5),
    ]
    agents = [(gid("agent", "helpdesk"), "Service desk triage agent", [t["Head of IT"]]),
              (gid("agent", "orders"), "Order status agent", [])]
    groups = []
    for dept in DEPARTMENTS:
        members = [p.email for p in staff if p.department == dept]
        head = members[0]
        groups.append({"id": gid("group", dept), "name": f"{dept} team", "site": dept.replace(" ", ""),
                       "owners": [head], "members": members})
    groups.append({"id": gid("group", "allstaff"), "name": "All staff", "site": "Intranet",
                   "owners": [t["Content Lead"], t["HR Manager"]], "members": [p.email for p in staff]})
    shared = [("accounts", "Accounts payable", "SharedMailbox", [t["Accounts Payable Lead"], t["Finance Assistant"]]),
              ("info", "Harbourside enquiries", "SharedMailbox", [t["Customer Service Manager"]]),
              ("servicedesk", "IT service desk", "SharedMailbox", [t["Service Desk Analyst"], t["Head of IT"]]),
              ("orders", "Customer orders", "SharedMailbox", [t["Customer Service Manager"]]),
              ("boardroom", "London boardroom", "RoomMailbox", []),
              ("bristol-meeting", "Bristol meeting room", "RoomMailbox", [])]
    return {"licences": licences, "roles": roles, "enterprise": enterprise, "agents": agents, "groups": groups,
            "shared": shared}


def _comments(people: list[Person]) -> list[dict]:
    t = {p.title: p.email for p in people if not p.guest}
    return [
        {"asset": "vm:WMS-DB-01", "author": t["Information Security Analyst"], "days": -6, "pinned": True,
         "body": "Four critical CVEs on SQL Server 2016. Upgrade to 2022 is booked for the January change window."},
        {"asset": "vm:WMS-DB-01", "author": t["Head of IT"], "days": -5,
         "body": "Agreed. Until then the server is isolated to the WMS app VLAN."},
        {"asset": "scanner:3", "author": t["Warehouse Manager"], "days": -18,
         "body": "Screen cracked on night shift; spare issued while Zebra repairs it."},
        {"asset": "fw:1", "author": t["Infrastructure Engineer"], "days": -3,
         "body": "FortiCare renewal quote requested; current cover ends next week."},
        {"asset": "laptop:oliver.grant@" + DOMAIN, "author": t["HR Manager"], "days": -20, "pinned": True,
         "body": "Oliver left on the 19th. Laptop and phone to be collected by courier."},
        {"asset": "cert:edi", "author": t["Systems Administrator"], "days": -2, "pinned": True,
         "body": "Expired at the weekend. Two customers report AS2 failures; replacement CSR sent to Avon IT."},
        {"asset": "cert:wildcard", "author": t["Infrastructure Engineer"], "days": -4, "pinned": True,
         "body": "Renewal CSR raised with Sectigo — covers tracking portal VMs and Azure App Services."},
        {"asset": "esxi:1", "author": t["Infrastructure Engineer"], "days": -40,
         "body": "Firmware updated to the latest iDRAC release during the quarterly maintenance."},
        {"asset": "san:1", "author": t["Head of IT"], "days": -15, "pinned": True,
         "body": "Single point of failure for Slough DC hypervisors. Dual-controller failover tested in Q3."},
        {"contract": "hubspot", "author": t["Information Security Analyst"], "days": -8, "pinned": True,
         "body": "Do not allow auto-renewal until HubSpot returns the signed UK GDPR DPA."},
        {"contract": "fortigate", "author": t["Head of IT"], "days": -4,
         "body": "PO approved by Finance Director; awaiting Fortinet renewal keys."},
        {"contract": "zebra", "author": t["Warehouse Manager"], "days": -10,
         "body": "Support lapsed while we decide whether to renew OneCare or replace the five Android 11 units."},
        {"person": f"oliver.grant@{DOMAIN}", "author": t["HR Manager"], "days": -14,
         "body": "Chased courier collection for MacBook/ThinkPad and company phone; IT notified to reclaim E3 licence."},
        {"person": f"priya.shah@{DOMAIN}", "author": t["Head of IT"], "days": -7,
         "body": "On extended sabbatical — reviewing whether to revoke Global Administrator role until return."},
        {"team": "Warehouse", "author": t["Warehouse Manager"], "days": -12,
         "body": "Five legacy Android 11 scanners are scheduled for Intune-enrolled replacements in Q1."},
        {"licence": "SPE_E5", "author": t["Finance Director"], "days": -9,
         "body": "Confirmed all eight Microsoft 365 E5 seats are assigned to Leadership, Finance and IT security roles."},
    ]


def _dependencies() -> list[tuple[str, str, str, str, str]]:
    """Multi-hop operational dependencies across the whole Harbourside estate for Explorer & Blast Radius:
    (source_type, source_key, target_type, target_key, relationship_type).
    Direction reminder (explorer.UPSTREAM_END): source depends_on target means target is upstream (breaking target
    impacts source). Observed server pairs (both pending and accepted) are deliberately left out here so they come
    from observed_connections instead.
    """
    return [
        # ---- Layer 1: Slough Data Centre facility, network & shared storage SPOF spine ----
        ("asset", "fw:3", "asset", "fac:dc", "depends_on"),
        ("asset", "core:1", "asset", "fw:3", "depends_on"),
        ("asset", "core:1", "asset", "fac:dc", "depends_on"),
        ("asset", "san:1", "asset", "core:1", "depends_on"),
        ("asset", "san:1", "asset", "fac:dc", "depends_on"),
        ("asset", "esxi:1", "asset", "san:1", "depends_on"),
        ("asset", "esxi:2", "asset", "san:1", "depends_on"),
        ("asset", "esxi:3", "asset", "san:1", "depends_on"),
        ("asset", "esxi:4", "asset", "san:1", "depends_on"),
        ("asset", "esxi:1", "asset", "core:1", "depends_on"),
        ("asset", "esxi:2", "asset", "core:1", "depends_on"),
        ("asset", "esxi:3", "asset", "core:1", "depends_on"),
        ("asset", "esxi:4", "asset", "core:1", "depends_on"),
        ("asset", "esxi:1", "asset", "fac:dc", "depends_on"),
        ("asset", "esxi:2", "asset", "fac:dc", "depends_on"),
        ("asset", "esxi:3", "asset", "fac:dc", "depends_on"),
        ("asset", "esxi:4", "asset", "fac:dc", "depends_on"),

        # ---- Layer 1b: Branch WAN, firewalls, switches, Wi-Fi & Azure VPN bridge ----
        ("asset", "fw:2", "asset", "cloud:bt", "depends_on"),
        ("asset", "fw:2", "asset", "fw:3", "depends_on"),
        ("asset", "fw:1", "asset", "fw:3", "depends_on"),
        ("asset", "vm:AZ-GW-01", "asset", "fw:3", "depends_on"),
        ("asset", "sw:1", "asset", "fw:1", "depends_on"),
        ("asset", "sw:2", "asset", "fw:1", "depends_on"),
        ("asset", "sw:3", "asset", "fw:1", "depends_on"),
        ("asset", "sw:4", "asset", "fw:2", "depends_on"),
        ("asset", "sw:5", "asset", "fw:2", "depends_on"),
        ("asset", "sw:6", "asset", "fw:2", "depends_on"),
        ("asset", "ap:1", "asset", "sw:1", "depends_on"),
        ("asset", "ap:2", "asset", "sw:1", "depends_on"),
        ("asset", "ap:3", "asset", "sw:2", "depends_on"),
        ("asset", "ap:4", "asset", "sw:3", "depends_on"),
        ("asset", "ap:5", "asset", "sw:3", "depends_on"),
        ("asset", "ap:6", "asset", "sw:4", "depends_on"),
        ("asset", "ap:7", "asset", "sw:4", "depends_on"),
        ("asset", "ap:8", "asset", "sw:5", "depends_on"),
        ("asset", "ap:9", "asset", "sw:5", "depends_on"),
        ("asset", "ap:10", "asset", "sw:6", "depends_on"),

        # ---- Layer 2: EDI-01 -> WMS / TMS / consignee data / tracking portal / teams / SLA contracts ----
        ("asset", "vm:WMS-APP-01", "asset", "vm:EDI-01", "depends_on"),
        ("asset", "vm:WMS-DB-01", "asset", "vm:EDI-01", "depends_on"),
        ("asset", "data:customers", "asset", "vm:EDI-01", "depends_on"),
        ("business_app", "wms", "business_app", "edi", "depends_on"),
        ("business_app", "tms", "business_app", "edi", "depends_on"),
        ("business_app", "portal", "asset", "data:customers", "depends_on"),
        ("business_app", "wms", "team", "Warehouse", "owned_by"),
        ("contract", "tms", "business_app", "tms", "depends_on"),
        ("contract", "avon-msp", "business_app", "wms", "depends_on"),
        ("contract", "cyber", "asset", "vm:EDI-01", "depends_on"),
        ("contract", "sectigo", "certificate", "cert:edi", "depends_on"),
        ("contract", "sectigo", "asset", "vm:EDI-01", "depends_on"),

        # ---- Layer 2b: Server-to-server, service account, data & backup chains ----
        ("asset", "vm:WMS-APP-01", "asset", "svc:wms-sql", "depends_on"),
        ("asset", "vm:WMS-APP-02", "asset", "svc:wms-sql", "depends_on"),
        ("asset", "vm:WMS-APP-01", "asset", "vm:DC-01", "depends_on"),
        ("asset", "vm:WMS-APP-02", "asset", "vm:DC-02", "depends_on"),
        ("asset", "vm:WMS-DB-01", "asset", "sw:sql2016", "depends_on"),
        ("asset", "vm:WMS-DB-01", "asset", "svc:wms-sql", "depends_on"),
        ("asset", "vm:WMS-DB-01", "asset", "vm:VEEAM-01", "depends_on"),
        ("asset", "data:customers", "asset", "vm:WMS-DB-01", "depends_on"),
        ("asset", "data:customers", "asset", "vm:TMS-DB-01", "depends_on"),
        ("asset", "vm:TMS-APP-01", "asset", "vm:WMS-APP-01", "depends_on"),
        ("asset", "vm:TMS-APP-01", "asset", "vm:DC-01", "depends_on"),
        ("asset", "vm:TMS-DB-01", "asset", "vm:VEEAM-01", "depends_on"),
        ("asset", "vm:EDI-01", "asset", "svc:edi-as2", "depends_on"),
        ("asset", "vm:EDI-01", "asset", "vm:DC-01", "depends_on"),
        ("asset", "vm:EDI-01", "asset", "fw:3", "depends_on"),
        ("asset", "vm:SAGE-01", "asset", "svc:sage-db", "depends_on"),
        ("asset", "vm:SAGE-01", "asset", "vm:VEEAM-01", "depends_on"),
        ("asset", "vm:SAGE-01", "asset", "vm:DC-01", "depends_on"),
        ("asset", "data:finance", "asset", "vm:SAGE-01", "depends_on"),
        ("asset", "vm:WEB-01", "asset", "vm:WMS-APP-01", "depends_on"),
        ("asset", "vm:WEB-01", "asset", "vm:AZ-GW-01", "depends_on"),
        ("asset", "vm:WEB-01", "asset", "data:customers", "depends_on"),
        ("asset", "vm:WEB-02", "asset", "vm:WMS-APP-02", "depends_on"),
        ("asset", "vm:WEB-02", "asset", "vm:AZ-GW-01", "depends_on"),
        ("asset", "vm:WEB-02", "asset", "data:customers", "depends_on"),
        ("asset", "vm:RDS-01", "asset", "vm:WMS-APP-01", "depends_on"),
        ("asset", "vm:RDS-01", "asset", "vm:TMS-APP-01", "depends_on"),
        ("asset", "vm:RDS-01", "asset", "vm:FILE-01", "depends_on"),
        ("asset", "vm:RDS-01", "asset", "vm:DC-01", "depends_on"),
        ("asset", "vm:FILE-01", "asset", "vm:DC-01", "depends_on"),
        ("asset", "vm:FILE-01", "asset", "vm:DC-02", "depends_on"),
        ("asset", "vm:FILE-01", "asset", "vm:VEEAM-01", "depends_on"),
        ("asset", "vm:PRINT-01", "asset", "vm:DC-01", "depends_on"),
        ("asset", "vm:JUMP-01", "asset", "vm:DC-01", "depends_on"),
        ("asset", "vm:JUMP-01", "asset", "vm:CA-01", "depends_on"),
        ("asset", "vm:CA-01", "asset", "vm:DC-01", "depends_on"),
        ("asset", "vm:VEEAM-01", "asset", "san:1", "depends_on"),
        ("asset", "vm:VEEAM-01", "asset", "svc:veeam", "depends_on"),
        ("asset", "vm:VEEAM-01", "asset", "sw:veeam", "depends_on"),
        ("asset", "vm:SIEM-01", "asset", "core:1", "depends_on"),
        ("asset", "vm:MON-01", "asset", "core:1", "depends_on"),
        ("asset", "vm:MON-01", "asset", "vm:DC-02", "depends_on"),
        # Bristol warehouse managed scanners depend on WMS and Bristol warehouse Wi-Fi
        ("asset", "scanner:6", "asset", "vm:WMS-APP-01", "depends_on"),
        ("asset", "scanner:6", "asset", "ap:6", "depends_on"),
        ("asset", "scanner:7", "asset", "vm:WMS-APP-01", "depends_on"),
        ("asset", "scanner:7", "asset", "ap:7", "depends_on"),
        ("asset", "scanner:8", "asset", "vm:WMS-APP-02", "depends_on"),
        ("asset", "scanner:8", "asset", "ap:8", "depends_on"),

        # ---- Layer 3: Business Application cross-dependencies & authentication chains ----
        ("business_app", "wms", "asset", "vm:DC-01", "authenticates_via"),
        ("business_app", "wms", "asset", "vm:DC-02", "authenticates_via"),
        ("business_app", "tms", "asset", "vm:DC-01", "authenticates_via"),
        ("business_app", "sage", "asset", "vm:DC-01", "authenticates_via"),
        ("business_app", "edi", "asset", "vm:DC-01", "authenticates_via"),
        ("business_app", "rds", "asset", "vm:DC-01", "authenticates_via"),
        ("business_app", "wms", "business_app", "identity", "depends_on"),
        ("business_app", "wms", "business_app", "backup", "depends_on"),
        ("business_app", "tms", "business_app", "wms", "depends_on"),
        ("business_app", "tms", "business_app", "identity", "depends_on"),
        ("business_app", "portal", "business_app", "wms", "depends_on"),
        ("business_app", "portal", "business_app", "tms", "depends_on"),
        ("business_app", "portal", "business_app", "identity", "depends_on"),
        ("business_app", "sage", "business_app", "backup", "depends_on"),
        ("business_app", "sage", "business_app", "identity", "depends_on"),
        ("business_app", "brightpay", "business_app", "sage", "depends_on"),
        ("business_app", "brightpay", "asset", "data:finance", "depends_on"),
        ("business_app", "edi", "business_app", "backup", "depends_on"),
        ("business_app", "rds", "business_app", "wms", "depends_on"),
        ("business_app", "rds", "business_app", "tms", "depends_on"),
        ("business_app", "hubspot", "asset", "data:customers", "depends_on"),
        ("business_app", "jira", "business_app", "m365", "depends_on"),
        ("asset", "rec:bcp", "business_app", "backup", "depends_on"),
    ]


def build(today: date) -> Org:
    rng = random.Random(SEED)
    people = _people(rng)
    m365 = _m365(people)
    return Org(
        today=today, people=people, locations=LOCATIONS,
        suppliers=[dict(zip(("name", "website", "country", "criticality", "pii", "dpa", "certifications", "review"),
                            row)) for row in SUPPLIERS],
        devices=_devices(rng, today, people), contracts=_contracts(today, people), apps=_apps(people),
        other_assets=_other_assets(today, people), licences=m365["licences"], roles=m365["roles"],
        enterprise_apps=m365["enterprise"], agents=m365["agents"], groups=m365["groups"],
        shared_mailboxes=m365["shared"], comments=_comments(people), dependencies=_dependencies(),
        services=_services(today, people), azure=_azure(), observed_connections=_observed_connections(),
        software_requests=_software_requests(today, people), lifecycle=_lifecycle(today, people),
        governance=_governance(people))
