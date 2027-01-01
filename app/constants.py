"""Fixed vocabularies for the asset register.

Categories follow ISO/IEC 27002:2022 control 5.9 ("Inventory of information and
other associated assets"), which lists information, hardware, software, virtual
machines, facilities, personnel, competence, capabilities and records as example
inventories. Cloud services, suppliers and certificates/domains are added
because ISO 27001 Annex A 5.19-5.23 (suppliers, cloud) and 8.24 (cryptography)
need them to be traceable.
"""

from __future__ import annotations

# category key -> (label, tag prefix, suggested subtypes)
CATEGORIES: dict[str, tuple[str, str, list[str]]] = {
    "information": ("Information", "INF", ["Dataset", "Database", "Document repository", "Intellectual property", "Customer data", "HR data", "Financial data"]),
    "hardware": ("Hardware", "HW", ["Laptop", "Desktop", "Server", "Network device", "Mobile device", "Tablet", "Peripheral", "Removable media", "Specialist equipment", "Authentication hardware", "IoT / OT device"]),
    "software": ("Software", "SW", ["Application", "Operating system", "Utility", "Development tool", "Firmware", "Security tool"]),
    "virtual": ("Virtual machine / container", "VM", ["Virtual machine", "Container", "Virtual appliance"]),
    "cloud_service": ("Cloud / SaaS service", "CLD", ["SaaS", "IaaS / PaaS", "Managed service", "Subscription"]),
    "facility": ("Facility", "FAC", ["Office", "Data centre", "Comms room", "Secure storage"]),
    "personnel": ("Personnel / capability", "PER", ["Role", "Team", "Competence", "Capability"]),
    "record": ("Record / document", "REC", ["Policy", "Procedure", "Audit record", "Contract record", "Log source"]),
    "supplier": ("Supplier / service provider", "SUP", ["Supplier", "Service provider", "Outsourced function"]),
    "certificate": ("Certificate / domain / key", "CRT", ["TLS certificate", "Domain name", "Code-signing certificate", "Encryption key"]),
    "intangible": ("Intangible", "INT", ["Reputation", "Brand", "Goodwill", "Other"]),
    # 2.45.0 (migration 0033): read from Microsoft 365 (app/m365/services/directory.py); people can add them by hand too.
    "enterprise_app": ("Enterprise app", "EAP", ["Single sign-on app", "Integration", "Other"]),
    "ai_agent": ("AI agent", "AGT", ["Agent", "Other"]),
    # 2.46.0 (migration 0034): SharePoint sites read from Microsoft 365 (app/m365/services/sharepoint.py).
    "sharepoint_site": ("SharePoint site", "SPS", ["Team site", "Communication site", "Other"]),
    # 2.52.0 (migration 0039): service accounts move here from the Certificate category's subtypes (issue #270).
    "service_account": ("Service account", "SVC", ["Service account", "Managed identity", "Other"]),
    # Migration 0040: Exchange Online mailboxes read from Microsoft 365 (app/m365/services/mailboxes.py, issue #271).
    "mailbox": ("Mailbox", "MBX", ["User", "Shared", "Room", "Equipment", "Other"]),
}

# Fields a connector refreshes on every sync by default (see app/connectors/reconcile.py). A person's edit to one of
# them is recorded as owned by MANUAL_SOURCE in attributes["field_sources"], which outranks
# every connector, so the next sync does not undo it. Clearing the field hands it back.
CONNECTOR_REFRESH_FIELDS = ("os_name", "os_version", "ip_addresses")
# Wave 14 (#638): every connector-managed field eligible for per-field source priority and render-time
# diffing (RENDERED_PREFIX), so unrelated form edits never silently pin fields as manual. Never includes owner_id.
CONNECTOR_MANAGED_FIELDS: tuple[str, ...] = (
    "os_name",
    "os_version",
    "ip_addresses",
    "serial_number",
    "hostname",
    "manufacturer",
    "model",
    "assigned_user_id",
)
MANUAL_SOURCE = "manual"
# Fields a maker's warranty lookup writes (2.46.0, app/register/services/warranty.py). A person's change marks them
# MANUAL_SOURCE the same way, and the lookup leaves a manual date alone unless the admin chose otherwise.
MAKER_REFRESH_FIELDS = ("warranty_start", "warranty_end")
RELEASABLE_MANUAL_FIELDS: tuple[str, ...] = (
    *CONNECTOR_MANAGED_FIELDS,
    *MAKER_REFRESH_FIELDS,
    "owner_id",
    "name",
    "subtype",
)
# #495: the asset edit form carries the value each of those fields had when the form was drawn in a hidden field named
# RENDERED_PREFIX + the field, so a form left open while a sync or lookup refreshed a field does not write the old value
# back and pin it as a person's edit (services/assets.untouched_refresh_fields).
RENDERED_PREFIX = "rendered_"

# Hardware and virtual machines are the categories that connectors populate.
DEVICE_CATEGORIES = ("hardware", "virtual")

# lifecycle key -> label (order matters: it is the lifecycle order)
LIFECYCLE_STAGES: dict[str, str] = {
    "planned": "Planned",
    "ordered": "Ordered",
    "in_stock": "In stock",
    "in_transit": "In transit",
    "in_use": "In use",
    "in_repair": "In repair",
    "pending_disposal": "Pending disposal",
    "retired": "Retired",
    "disposed": "Disposed",
    "lost_stolen": "Lost / stolen",
}
# #537: the key that linked a connector record to its asset (SourceRecord.matched_on), as the Discovery tab words it.
MATCHED_ON_LABELS = {
    "external_id": "External ID",
    "entra_id": "Entra ID",
    "bios_uuid": "BIOS UUID",
    "cloud_instance_id": "Cloud instance ID",
    "edr_agent_id": "EDR agent ID",
    "serial": "Serial number",
    "mac": "MAC address",
    "hostname": "Host name",
}

# 3.13.0 (#201 End-to-end lifecycle workflows, migration 0068): the stages a person may move an asset to from each stage
# (app/register/services/lifecycle.py). A connector sync is not held to this map: it reports what it sees. "Lost /
# stolen" can follow any stage, and a found asset goes back to In stock or In use.
STAGE_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "planned": ("ordered", "in_stock", "in_use", "retired"),
    "ordered": ("in_stock", "in_transit", "in_use", "planned", "retired"),
    "in_stock": ("in_use", "in_transit", "in_repair", "pending_disposal", "retired"),
    "in_transit": ("in_stock", "in_use", "in_repair", "pending_disposal"),
    "in_use": ("in_stock", "in_transit", "in_repair", "pending_disposal", "retired"),
    "in_repair": ("in_stock", "in_use", "in_transit", "pending_disposal", "retired"),
    "pending_disposal": ("disposed", "in_stock", "retired"),
    "retired": ("pending_disposal", "disposed", "in_stock"),
    "disposed": (),
    "lost_stolen": ("in_stock", "in_use", "retired", "disposed"),
}
STAGE_TRANSITIONS = {key: (*targets, "lost_stolen") if key not in ("disposed", "lost_stolen") else targets
                     for key, targets in STAGE_TRANSITIONS.items()}

# 3.13.0 (#204 Disposal and decommissioning workflow, migration 0068). Sanitisation levels as NIST SP 800-88 and
# IEEE 2883 name them; the database refuses anything else.
SANITISATION_LEVELS = {
    "clear": "Clear (overwrite, logical techniques)",
    "purge": "Purge (cryptographic or block erase, degauss)",
    "destroy": "Destroy (shred, disintegrate, incinerate)",
}
DISPOSAL_EVIDENCE_KINDS = {
    "certificate": "Certificate of destruction or sanitisation",
    "waste_transfer_note": "Waste transfer note",
    "sanitisation_report": "Sanitisation report",
    "photo": "Photograph",
    "other": "Other",
}
DISPOSAL_BATCH_STATUSES = ("open", "closed")
# #202 Loaner asset management: the condition recorded when a loaned device comes back.
RETURN_CONDITIONS = {
    "good": "Good",
    "damaged": "Damaged",
    "missing_parts": "Missing parts",
    "not_working": "Not working",
}
# #205 Repair and RMA management.
REPAIR_OUTCOMES = {"repaired": "Repaired", "replaced": "Replaced", "unrepairable": "Unrepairable"}
# What was done to the data on a device before it left for repair.
REPAIR_DATA_CHECKS = {
    "wiped": "Wiped",
    "encrypted": "Encrypted at rest (checked)",
    "removed": "Storage removed and kept",
    "not_needed": "Not needed (no storage media)",
}
# #206 Asset transfer between users and locations.
MOVE_STATUSES = {"in_transit": "In transit", "received": "Received", "done": "Done"}

# Stages that count as "no longer in service" for expiry and review alerts.
INACTIVE_STAGES = ("retired", "disposed", "lost_stolen")

# Default classification levels. ASSUMPTION: align these with the organisation's sensitivity
# label scheme. Override with the CLASSIFICATION_LEVELS environment variable
# (comma separated, lowest first).
# Seeded into the classification_levels table by migration 0005 (which keeps its own copy).
DEFAULT_CLASSIFICATION_LEVELS = ["Public", "Internal", "Confidential", "Highly Confidential"]

# 1 (low) .. 4 (critical), used for criticality and the C / I / A ratings.
RATING_LABELS = {1: "Low", 2: "Medium", 3: "High", 4: "Critical"}

LINK_RELATIONS = {
    "depends_on": "Depends on",
    "installed_on": "Installed on",
    "hosted_on": "Hosted on",
    "part_of": "Part of",
    "connected_to": "Connected to",
    "supports": "Supports",
}

# 3.11.0 (#521 Phase 2, Slice 2A): the polymorphic relationship graph (app/register/models.py EntityLink). Both lists
# are closed: the database refuses anything else (CHECK constraints, migration 0058) and so does the reconciler.
# 3.11.0 (migration 0061): ``licence`` is a Microsoft 365 product (LicenceProduct); "licence used_by person" is
# "person holds licence", as the old Relationship Explorer showed it.
# 3.13.0 (#186 Business service views, migration 0070): ``business_service`` is the tenth type and ``supports`` the
# twelfth relationship ("business app / asset / supplier / contract supports business service").
ENTITY_TYPES = ("asset", "business_app", "person", "supplier", "contract", "team", "location", "certificate",
                "licence", "business_service")
# 4.8.0 (#965, migration 0007): extension-contributed entity types permitted on ``entity_links`` while Core keeps
# ``ENTITY_TYPES`` at its 10 built-in types when optional modules are absent.
ENTITY_LINK_TYPES = ENTITY_TYPES + ("identity",)
EDGE_RELATIONSHIPS = {
    "hosted_on": "Hosted on",
    "depends_on": "Depends on",
    "owned_by": "Owned by",
    "used_by": "Used by",
    "administers": "Administers",
    "supplied_by": "Supplied by",
    "governed_by": "Governed by",
    "secures": "Secures",
    "authenticates_via": "Authenticates via",
    "member_of": "Member of",
    "located_at": "Located at",
    "supports": "Supports",
    "instantiates": "Instantiates",
    "authenticates_as": "Authenticates as",
}
EDGE_STATUSES = ("active", "stale")
EDGE_ORIGIN_MANUAL = "manual"
# 3.13.0 (#185 Application dependency mapping, migration 0069): an edge a person accepted from an observed connection
# carries ``observed:<source>`` ("observed:defender", "observed:collector").
EDGE_ORIGIN_OBSERVED_PREFIX = "observed:"
OBSERVED_CONNECTION_ORIGINS = ("defender", "collector", "darktrace")
# #186: business services.
SERVICE_STATUSES = {"live": "Live", "planned": "Planned", "retired": "Retired"}
# The asset_links relation each old link was carried into EntityLink as (migration 0058, the manual-link mirror):
# (relationship, reversed). "A supports B" becomes "B depends on A".
LEGACY_LINK_RELATIONSHIPS = {
    "depends_on": ("depends_on", False),
    "hosted_on": ("hosted_on", False),
    "installed_on": ("hosted_on", False),
    "part_of": ("member_of", False),
    "connected_to": ("depends_on", False),
    "supports": ("depends_on", True),
}

CONTRACT_KINDS = {
    "warranty": "Warranty",
    "support": "Support / maintenance",
    "licence": "Licence",
    "subscription": "Subscription",
    "domain": "Domain registration",
    "certificate": "Certificate",
    "insurance": "Insurance",
    "lease": "Lease",
    "other": "Other",
}

RENEWAL_STATUSES = {
    "upcoming": "Upcoming",
    "in_review": "In review",
    "renewed": "Renewed",
    "cancelled": "Cancelled",
    "lapsed": "Lapsed",
}
# Renewal statuses that still need somebody to act.
OPEN_RENEWAL_STATUSES = ("upcoming", "in_review")

DISPOSAL_METHODS = {
    "wipe_reuse": "Securely wiped and re-used",
    "wipe_recycle": "Securely wiped and recycled",
    "physical_destruction": "Physical destruction",
    "returned_to_vendor": "Returned to vendor / lessor",
    "cryptographic_erase": "Cryptographic erase",
    "not_applicable": "Not applicable (no storage media)",
}

# Ascending privilege. "staff" (2.20.0) sees only their own items (the portal, /my-assets); every route that
# asks for "viewer" or above refuses it without a change to the route. Stored in users.role, checked by the
# database (migration 0022).
ROLES = ("staff", "viewer", "editor", "admin")
ROLE_LABELS = {
    "staff": "Staff: own items only",
    "viewer": "Viewer: reads the whole register",
    "editor": "Editor",
    "admin": "Admin",
    "custom": "Custom role",  # 2.47.0: never in ROLES; the person's custom role decides (app/platform/services/permissions.py)
}
ROLE_NAMES = {"staff": "Staff", "viewer": "Viewer", "editor": "Editor", "admin": "Admin",
              "custom": "Custom role"}  # short, for lists

# Accounts the register creates by itself (first Microsoft sign-in, people imports, people added from forms).
# Existing accounts keep their level on upgrade.
DEFAULT_NEW_ROLE = "staff"

SOURCES = ("manual", "import", "defender", "intune", "tenable", "snow", "vcenter", "configmgr", "azure", "aws",
           "jamf", "fleetdm", "crowdstrike", "microsoft365")  # 2.45.0: enterprise apps and AI agents (app/m365/services/directory.py)

# Device feeds are the only valid sources for inventory sightings and hardware coverage.
CONNECTOR_KINDS = ("defender", "intune", "tenable", "snow", "vcenter", "configmgr", "azure", "aws",
                   "jamf", "fleetdm", "crowdstrike")
SYNC_CONNECTOR_KINDS = CONNECTOR_KINDS + ("okta", "google_workspace")

# Serial numbers that firmware vendors leave in place; never match on these.
PLACEHOLDER_SERIALS = {
    "", "0", "none", "n/a", "na", "unknown", "default string", "system serial number",
    "to be filled by o.e.m.", "to be filled by oem", "not specified", "not available",
    "123456789", "0123456789", "serial number", "chassis serial number",
}

# ---------------------------------------------------------------------------
# Per-category asset form (1.1). The asset form, its validation and the detail
# page all read these, so a field hidden for a category is neither shown nor kept.
# ---------------------------------------------------------------------------

# Standard Asset columns that only some categories use, grouped for readability.
_PURCHASE = ("purchase_date", "purchase_cost", "currency", "purchase_order")
_WARRANTY = ("warranty_start", "warranty_end")
_HARDWARE_IDS = ("serial_number", "manufacturer", "model")
_NETWORK_IDS = ("hostname", "mac_addresses", "ip_addresses", "entra_device_id")
_OS = ("os_name", "os_version")
_SUPPORT = ("support_end",)
# 3.13.0 (#204): the disposal details that go with the method. A category that hides the method hides these too, whatever
# its stored list says (app/register/services/categories.py adds them), so the admin tick boxes stay one "Disposal method".
DISPOSAL_DETAIL_FIELDS = ("disposal_performed_by", "sanitisation_level", "disposal_destination", "disposal_carrier",
                          "disposal_recycler")
_MEDIA_DISPOSAL = ("disposal_method", "disposal_evidence", *DISPOSAL_DETAIL_FIELDS)

# Every optional field the per-category rules can hide.
OPTIONAL_ASSET_FIELDS: tuple[str, ...] = (
    *_PURCHASE, *_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL,
    "end_of_life", "deployed_date", "assigned_user_id", "location_id", "supplier_id",
)

# category -> fields from OPTIONAL_ASSET_FIELDS that do NOT apply to it.
CATEGORY_HIDDEN_FIELDS: dict[str, tuple[str, ...]] = {
    "hardware": (),
    # VMs keep serial / manufacturer / model: Defender reports them and reconcile matches on serial.
    "virtual": (*_PURCHASE, *_WARRANTY),
    # Software keeps manufacturer (shown as "Vendor"): discovered software is matched on it.
    "software": (*_WARRANTY, "serial_number", "model", *_NETWORK_IDS, *_OS, *_MEDIA_DISPOSAL, "location_id"),
    "cloud_service": (*_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL, "location_id"),
    "information": (*_PURCHASE, *_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT,
                    "end_of_life", "deployed_date", "assigned_user_id", "supplier_id"),
    "facility": (*_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL,
                 "deployed_date", "assigned_user_id"),
    "personnel": (*_PURCHASE, *_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL,
                  "end_of_life", "deployed_date", "assigned_user_id", "location_id", "supplier_id"),
    "record": (*_PURCHASE, *_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT,
               "end_of_life", "deployed_date", "assigned_user_id", "supplier_id"),
    "supplier": (*_PURCHASE, *_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL,
                 "end_of_life", "deployed_date", "assigned_user_id", "location_id"),
    "certificate": (*_PURCHASE, *_WARRANTY, *_HARDWARE_IDS, "mac_addresses", "ip_addresses", "entra_device_id",
                    *_OS, *_SUPPORT, *_MEDIA_DISPOSAL, "deployed_date", "assigned_user_id", "location_id"),
    "intangible": (*_PURCHASE, *_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL,
                   "end_of_life", "deployed_date", "assigned_user_id", "location_id", "supplier_id"),
    # 2.45.0: as cloud services (docs/M365-DIRECTORY-SPEC.md, design call 5).
    "enterprise_app": (*_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL, "location_id"),
    "ai_agent": (*_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL, "location_id"),
    # 2.46.0: as cloud services (docs/CONNECTORS-FIXES-2.46.0-SPEC.md, design call 2).
    "sharepoint_site": (*_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL, "location_id"),
    # 2.52.0: as AI agents (docs/PEOPLE-AREAS-SPEC.md, design call 8).
    "service_account": (*_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL, "location_id"),
    # Issue #271: as SharePoint sites (docs/MAILBOXES-SPEC.md).
    "mailbox": (*_WARRANTY, *_HARDWARE_IDS, *_NETWORK_IDS, *_OS, *_SUPPORT, *_MEDIA_DISPOSAL, "location_id"),
}
assert set(CATEGORY_HIDDEN_FIELDS) == set(CATEGORIES), "CATEGORY_HIDDEN_FIELDS must cover every category"
assert all(set(v) <= set(OPTIONAL_ASSET_FIELDS) for v in CATEGORY_HIDDEN_FIELDS.values())

# category -> {field: label} where the generic label reads wrongly for that category.
CATEGORY_FIELD_LABELS: dict[str, dict[str, str]] = {
    "certificate": {"end_of_life": "Expiry date", "hostname": "Domain / common name"},
    "cloud_service": {"deployed_date": "Go-live date", "end_of_life": "Planned retirement"},
    "software": {"end_of_life": "Vendor end of life", "support_end": "Vendor support end", "manufacturer": "Vendor"},
    "virtual": {"location_id": "Hosting location"},
    "information": {"location_id": "Storage location", "disposal_date": "Deletion date"},
    "record": {"location_id": "Storage location", "disposal_date": "Destruction date"},
}

YES_NO_UNKNOWN = {"yes": "Yes", "no": "No", "unknown": "Unknown"}

# Freshservice "What type of application is this?" options (from the Freshservice request form,
# 19 Nov 2026). "Web application / SaaS" is ASSUMED: that option was cut off in the screenshots.
APPLICATION_TYPES = {
    "api": "API",
    "app_extension": "Application extension",
    "browser_extension": "Browser extension",
    "mobile": "Mobile application",
    "office_addin": "Office add-in",
    "self_developed": "Self-developed application",
    "teams": "Teams application",
    "web_saas": "Web application / SaaS",
    "windows": "Windows application (desktop / server)",
    "macos": "macOS application",
    "not_sure": "Not sure",
}

# Extra category-specific fields, stored in Asset.attributes["details"].
# Each entry: (key, label, kind, options, help). kind is text | url | select.
CATEGORY_DETAIL_FIELDS: dict[str, list[tuple[str, str, str, dict[str, str] | None, str]]] = {
    "hardware": [
        ("disk_encryption", "Disk encryption", "select", YES_NO_UNKNOWN, "BitLocker, FileVault or equivalent enabled."),
    ],
    "virtual": [
        ("platform", "Platform", "text", None, "Hyper-V, VMware, Azure, AWS and so on."),
        ("size", "Size / SKU", "text", None, "vCPU and memory, or the cloud instance size."),
    ],
    "software": [
        ("application_type", "Application type", "select", APPLICATION_TYPES, "Same choices as the Freshservice request form."),
        ("version", "Version", "text", None, "Version or release in use."),
        ("licence_type", "Licence type", "select",
         {"subscription": "Subscription", "perpetual": "Perpetual", "open_source": "Open source",
          "freeware": "Freeware", "internal": "Internally developed"}, ""),
        ("licence_metric", "Licence metric", "text", None, "Per user, per device, per core, site licence."),
    ],
    "cloud_service": [
        ("application_type", "Application type", "select", APPLICATION_TYPES, "Same choices as the Freshservice request form."),
        ("service_url", "Service URL", "url", None, "Sign-in or admin address."),
        ("tenant", "Tenant / instance", "text", None, "Tenant name, instance ID or account number."),
        ("hosting_region", "Data hosting region", "text", None, "Where the provider stores your organisation's data, for example UK South."),
        ("sso", "Single sign-on (Entra ID)", "select", YES_NO_UNKNOWN, ""),
        ("mfa", "MFA enforced", "select", YES_NO_UNKNOWN, ""),
        ("ai_used", "Uses AI", "select", YES_NO_UNKNOWN, "As answered on the Freshservice request."),
    ],
    "information": [
        ("storage_system", "Stored in", "text", None, "System or repository holding the information."),
        ("retention_period", "Retention period", "text", None, "From the retention schedule."),
    ],
    "facility": [
        ("access_control", "Access control", "text", None, "Badge, key, alarm, CCTV."),
    ],
    "personnel": [
        ("evidence", "Competence evidence", "text", None, "Certification, training record or role profile."),
    ],
    "record": [
        ("storage_system", "Stored in", "text", None, "System or repository holding the record."),
        ("retention_period", "Retention period", "text", None, "From the retention schedule."),
    ],
    "supplier": [],
    "certificate": [
        ("issuer", "Issuer / registrar", "text", None, ""),
        ("auto_renew", "Renews automatically", "select", YES_NO_UNKNOWN, ""),
    ],
    "intangible": [],
    "enterprise_app": [],
    "ai_agent": [],
    "sharepoint_site": [],
    "service_account": [],
    "mailbox": [],
}
assert set(CATEGORY_DETAIL_FIELDS) == set(CATEGORIES)

# ---------------------------------------------------------------------------
# Software requests (1.1): decided in Freshservice, recorded here afterwards.
# ---------------------------------------------------------------------------
REQUEST_DECISIONS = {
    "approved": "Approved",
    "approved_conditions": "Approved with conditions",
    "denied": "Denied",
    "withdrawn": "Withdrawn",
}
APPROVED_DECISIONS = ("approved", "approved_conditions")

REVIEW_STAGES = {
    "compliance_dpia": "Compliance: DPIA",
    "compliance_supplier": "Compliance: third-party supplier review",
    "infrastructure": "Infrastructure architect review",
    "secops": "SecOps threat and security review",
    "senior_it": "Senior IT management sign-off",
}
REVIEW_OUTCOMES = {
    "not_recorded": "Not recorded",
    "approved": "Approved",
    "approved_conditions": "Approved with conditions",
    "rejected": "Rejected",
    "not_required": "Not required",
}

SUPPLIER_REVIEW_OUTCOMES = {
    "approved": "Approved",
    "approved_conditions": "Approved with conditions",
    "rejected": "Rejected",
    "in_progress": "In progress",
}
SUPPLIER_REVIEW_DAYS = 365  # default interval between third-party supplier reviews

# Outbound integrations (placeholders until built). Stored as Integration rows but
# deliberately not in CONNECTOR_KINDS: they push data out and never reconcile.
OUTBOUND_KINDS = ("freshservice",)
OUTBOUND_SCHEDULES = {"off": "Off", "hourly": "Hourly", "daily": "Daily"}

# 3.10.0 (#520 Slice 1C): business applications (app/register/models.py BusinessApplication).
APP_STATUSES = {"active": "Active", "planned": "Planned", "retiring": "Retiring", "decommissioned": "Decommissioned"}
APP_HOSTING_TYPES = {"saas": "SaaS", "cloud_hosted": "Cloud hosted", "on_prem": "On premises", "hybrid": "Hybrid"}

WARNING_DAYS = 90      # "due soon" window for warranty / support / EOL / renewals
STALE_DAYS = 30        # discovered asset not seen by any source for this long
