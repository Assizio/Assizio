"""Short guidance shown in the "i" tooltips (templates/_macros.html `tip(key)`).

Keys are form field names, or `section_<name>` / `page_<name>` for headings.
Keep each entry to one or two plain sentences; longer guidance belongs in the Help pages.
ISO references are to ISO/IEC 27002:2022 control numbers.
"""

from __future__ import annotations

FIELD_HELP: dict[str, str] = {
    # ---- asset identity ----
    "name": "What people call it day to day, for example 'Finance laptop 12' or 'Tenable Vulnerability Management'.",
    "category": "The ISO 27002 5.9 inventory group. It decides which fields the form shows.",
    "subtype": "A finer grouping inside the category, for example Laptop or SaaS. Used for filtering and reports.",
    "description": "What it is for and anything a newcomer would need to know.",
    # ---- ownership ----
    "owner_id": "The one person accountable for the asset: they approve access, review it and decide its classification (ISO 27002 5.9).",
    "owner_group": "Use when a team rather than a person owns it, for example 'SecOps'. Set a named owner as well where you can.",
    "custodian_id": "Looks after the asset day to day on the owner's behalf, for example the IT engineer who runs a server.",
    "assigned_user_id": "The person using it now, for a laptop or phone. Not the same as the owner.",
    "department": "Business area that funds or relies on it.",
    "contains_personal_data": "Tick if it stores or processes personal data. Those assets need a lawful basis and may need a DPIA (ISO 27002 5.34).",
    # ---- classification ----
    "classification": "Sensitivity of the information it holds, using your organisation's sensitivity labels (ISO 27002 5.12). Pick the highest level it holds.",
    "criticality": "How much the business would suffer if it were unavailable or compromised. Drives patching and recovery priority.",
    "confidentiality": "Impact if the information were disclosed to the wrong people.",
    "integrity": "Impact if the information were changed or corrupted.",
    "availability": "Impact if it could not be used when needed.",
    # ---- lifecycle and dates ----
    "lifecycle_stage": "Where it is in its life. Only the stages allowed from the current one are offered, and each change is kept in the stage history with who made it and why. Retired, disposed and lost or stolen assets drop out of expiry and review alerts.",
    "location_id": "Where it physically sits (office, data centre, comms room), or where a hosted service runs. Manage the list under Locations.",
    "supplier_id": "Who supplies or supports it. Add a new supplier from here with the + button.",
    "purchase_date": "Date of purchase or contract start.",
    "purchase_cost": "One-off cost in the currency beside it. Recurring costs belong on a contract.",
    "currency": "Three-letter code, for example GBP, EUR or USD. Totals are never added across currencies.",
    "purchase_order": "PO or invoice reference, so finance can trace it.",
    "deployed_date": "When it went into service.",
    "warranty_start": "Start of the manufacturer or reseller warranty.",
    "warranty_end": "The dashboard warns 90 days before this date.",
    "support_end": "When the vendor stops support or maintenance for this version. Unsupported assets stop receiving security fixes.",
    "end_of_life": "Vendor end of life, or the planned replacement date.",
    "next_review": "When the owner must next confirm the record is correct. 'Confirm still held' on the asset page moves it on by the confirmation frequency.",
    "last_reviewed": "Set automatically when the owner marks it reviewed.",
    "disposal_date": "When it left service for good. Required once the stage is Disposed, with a method and at least one piece of disposal evidence.",
    "disposal_method": "How storage media were made unreadable before disposal or re-use (ISO 27002 7.14).",
    "disposal_evidence": "Certificate or waste transfer note references are added on the asset page as evidence items; an old text value is kept read-only.",
    "sanitisation_level": "How far the media was sanitised, as NIST SP 800-88 names it: Clear, Purge or Destroy.",
    "disposal_performed_by": "Who carried out the wipe or destruction.",
    "disposal_destination": "Where the equipment went, for example the recycler's site.",
    "disposal_carrier": "Who carried it away.",
    "disposal_recycler": "The recycler or vendor that took it.",
    # ---- identifiers ----
    "serial_number": "Manufacturer serial. Connectors match devices on this, so copy it exactly.",
    "hostname": "Network name. Used to match records from Defender, Intune, Tenable and Snow.",
    "entra_device_id": "The device ID in Entra ID. The most reliable match between Defender and Intune.",
    "mac_addresses": "Comma separated. Helps match devices that have no serial number.",
    "ip_addresses": "Comma separated. Refreshed by connectors, so manual values may be replaced.",
    "manufacturer": "For example Dell, Lenovo or Cisco.",
    "model": "Model name or number.",
    "os_name": "Operating system. Kept up to date by connectors when one is enabled.",
    "os_version": "Version or build number.",
    "tags": "Labels from the list admins keep. Access can be limited by tag.",
    "notes": "Anything else worth recording. Never put passwords or keys here.",
    # ---- suppliers ----
    "supplier_name": "Start typing: well-known vendors are suggested from the built-in list and fill in the details for you to check.",
    "website": "Company home page.",
    "privacy_url": "Link to the supplier's privacy notice. Software request forms usually ask for it.",
    "trust_url": "Security or trust centre page, where certificates and audit reports are published.",
    "country": "Country of the supplier's headquarters. Data location is recorded separately on the service.",
    "company_number": "Companies House number for UK companies, or the local registration number.",
    "supplier_criticality": "How much your organisation depends on this supplier. High and Critical suppliers need a yearly review (ISO 27002 5.22).",
    "processes_personal_data": "Tick if the supplier processes personal data on your organisation's behalf. A data processing agreement is then required.",
    "dpa_in_place": "A signed data processing agreement (UK GDPR Article 28) is in place.",
    "certifications": "Comma separated, for example ISO 27001, SOC 2 Type II, Cyber Essentials Plus. Check the evidence on the trust page.",
    "review_outcome": "Result of the last third-party supplier review by Compliance.",
    "last_review_date": "When Compliance last reviewed the supplier.",
    "next_review_date": "When the next review is due. Defaults to a year after the last review.",
    "grc_reference": "The matching record in the GRC tool, where the full assessment is held.",
    # ---- software requests ----
    "fs_ticket": "The request's number in your service desk, for example SR-12345 or INC0012345.",
    "fs_url": "Link to the request in your service desk.",
    "application_type": "The kind of software or service requested.",
    "decision": "The final outcome in your service desk. Approved requests can create or link the asset.",
    "dpia_required": "Whether Compliance decided a full DPIA was needed. The DPIA itself is kept in the GRC tool.",
    "ai_used": "As answered on the request. AI services get extra scrutiny for data use and model training.",
    "data_location": "Country or region where the service stores your organisation's data.",
    "review_stage": "Each review is run in your service desk. Record the outcome here once the process has finished.",
    # ---- sections and pages ----
    "section_ownership": "ISO 27002 5.9 expects every asset to have an owner who is accountable for it.",
    "section_classification": "Ratings run from 1 (Low) to 4 (Critical).",
    "section_details": "Fields that only apply to this category.",
    "page_locations": "Sites and rooms where physical assets are kept, plus hosting locations for services. Pick them on the asset form.",
    "page_suppliers": "Companies that supply products or services, with the due diligence evidence ISO 27002 5.19 to 5.22 expects.",
    "page_business_apps": "ISO 27001 register of business applications and SaaS: owner, supplier, ratings, personal data, contracts and the assets each one runs on. Software found on devices stays on each device's page.",
    "page_business_services": "Business outcomes such as Payroll, with their owner, criticality and recovery objectives (ISO 27001 5.30), and the applications, assets, suppliers and contracts that support each one.",
    "page_requests": "Software and service requests decided in your service desk. Approved ones link to their asset.",
}
