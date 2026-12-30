"""initial

Revision ID: 0001
Revises: 
Create Date: 2026-12-26 09:52:56.475616
"""
from __future__ import annotations

from datetime import datetime, timezone
import json as _json
import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None

SEARCH_INDEXES: dict[str, tuple[str, str]] = {'ix_search_assets': ('assets', "lower(coalesce(asset_tag, '') || ' ' || coalesce(name, '') || ' ' || coalesce(subtype, '') || ' ' || coalesce(description, '') || ' ' || coalesce(owner_group, '') || ' ' || coalesce(department, '') || ' ' || coalesce(classification, '') || ' ' || coalesce(serial_number, '') || ' ' || coalesce(hostname, '') || ' ' || coalesce(manufacturer, '') || ' ' || coalesce(model, '') || ' ' || coalesce(os_name, '') || ' ' || coalesce(os_version, '') || ' ' || coalesce(purchase_order, '') || ' ' || coalesce(disposal_evidence, '') || ' ' || coalesce(notes, '') || ' ' || coalesce(entra_device_id, '') || ' ' || coalesce(jsonb_path_query_array(tags::jsonb, '$[*]')::text, '') || ' ' || coalesce(jsonb_path_query_array(mac_addresses::jsonb, '$[*]')::text, '') || ' ' || coalesce(jsonb_path_query_array(ip_addresses::jsonb, '$[*]')::text, '') || ' ' || coalesce(jsonb_path_query_array(attributes::jsonb -> 'details', '$.*')::text, '') || ' ' || coalesce(jsonb_path_query_array(attributes::jsonb -> 'custom', '$.*')::text, ''))"), 'ix_search_users': ('users', "lower(coalesce(display_name, '') || ' ' || coalesce(email, '') || ' ' || coalesce(department, ''))"), 'ix_search_teams': ('teams', "lower(coalesce(name, ''))"), 'ix_search_contracts': ('contracts', "lower(coalesce(name, '') || ' ' || coalesce(reference, '') || ' ' || coalesce(notes, ''))"), 'ix_search_suppliers': ('suppliers', "lower(coalesce(name, '') || ' ' || coalesce(website, '') || ' ' || coalesce(contact_name, '') || ' ' || coalesce(contact_email, '') || ' ' || coalesce(notes, '') || ' ' || coalesce(country, '') || ' ' || coalesce(company_number, '') || ' ' || coalesce(grc_reference, '') || ' ' || coalesce(jsonb_path_query_array(certifications::jsonb, '$[*]')::text, ''))"), 'ix_search_software_requests': ('software_requests', "lower(coalesce(fs_ticket, '') || ' ' || coalesce(application_name, '') || ' ' || coalesce(version_required, '') || ' ' || coalesce(description, '') || ' ' || coalesce(purpose, '') || ' ' || coalesce(requester_email, '') || ' ' || coalesce(application_owner, '') || ' ' || coalesce(deployment, '') || ' ' || coalesce(contract_term, '') || ' ' || coalesce(data_types_processed, '') || ' ' || coalesce(data_storage, '') || ' ' || coalesce(data_location, '') || ' ' || coalesce(data_retention, '') || ' ' || coalesce(grc_reference, '') || ' ' || coalesce(decided_by, '') || ' ' || coalesce(conditions, ''))"), 'ix_search_locations': ('locations', "lower(coalesce(name, '') || ' ' || coalesce(kind, '') || ' ' || coalesce(address, ''))"), 'ix_search_licence_products': ('licence_products', "lower(coalesce(product_name, '') || ' ' || coalesce(sku_part_number, ''))")}

FIRST_COMPANY_ID_SQL = (
    "CREATE OR REPLACE FUNCTION first_company_id() RETURNS integer LANGUAGE sql STABLE AS "
    "$$ SELECT id FROM companies ORDER BY id LIMIT 1 $$"
)

_SAME_CONTENT = """
        NEW.id = OLD.id AND NEW.at IS NOT DISTINCT FROM OLD.at AND NEW.action IS NOT DISTINCT FROM OLD.action
        AND NEW.entity_type IS NOT DISTINCT FROM OLD.entity_type AND NEW.entity_id IS NOT DISTINCT FROM OLD.entity_id"""

AUDIT_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION audit_events_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- (a) Sealing: an unsealed row gains its three seal values and nothing else changes.
        IF OLD.seal_seq IS NULL AND OLD.prev_hash IS NULL AND OLD.row_hash IS NULL
           AND NEW.seal_seq IS NOT NULL AND NEW.prev_hash IS NOT NULL AND NEW.row_hash IS NOT NULL
           AND {_SAME_CONTENT}
           AND NEW.actor IS NOT DISTINCT FROM OLD.actor AND NEW.summary IS NOT DISTINCT FROM OLD.summary
           AND NEW.changes::text IS NOT DISTINCT FROM OLD.changes::text
           AND NEW.erased_at IS NOT DISTINCT FROM OLD.erased_at THEN
            RETURN NEW;
        END IF;
        -- (b) Person erasure (#498): only while this transaction says so, only actor, summary and changes, never the seal.
        IF coalesce(current_setting('assizio.audit_erasure', true), '') = 'on'
           AND {_SAME_CONTENT}
           AND NEW.seal_seq IS NOT DISTINCT FROM OLD.seal_seq AND NEW.prev_hash IS NOT DISTINCT FROM OLD.prev_hash
           AND NEW.row_hash IS NOT DISTINCT FROM OLD.row_hash THEN
            IF NEW.actor IS DISTINCT FROM OLD.actor OR NEW.summary IS DISTINCT FROM OLD.summary
               OR NEW.changes::text IS DISTINCT FROM OLD.changes::text THEN
                NEW.erased_at := coalesce(NEW.erased_at, OLD.erased_at, timezone('utc', now()));
                RETURN NEW;
            ELSIF NEW.erased_at IS NOT DISTINCT FROM OLD.erased_at THEN
                RETURN NEW;  -- nothing changed
            END IF;
        END IF;
    END IF;
    RAISE EXCEPTION USING ERRCODE = '55000',
        MESSAGE = 'audit_events is append-only: ' || TG_OP || ' is not allowed (#541)';
END;
$$
"""

AUDIT_TRUNCATE_TRIGGER = (
    "CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events "
    "FOR EACH STATEMENT EXECUTE FUNCTION audit_events_guard()"
)

ENTITY_LINKS_FORGET_SQL = """
CREATE OR REPLACE FUNCTION entity_links_forget() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM entity_links
    WHERE (source_type = ANY (TG_ARGV) AND source_id = OLD.id)
       OR (target_type = ANY (TG_ARGV) AND target_id = OLD.id);
    RETURN OLD;
END;
$$
"""

ENTITY_LINKS_RETYPE_SQL = """
CREATE OR REPLACE FUNCTION entity_links_retype_asset() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    old_type text := CASE WHEN OLD.category = 'certificate' THEN 'certificate' ELSE 'asset' END;
    new_type text := CASE WHEN NEW.category = 'certificate' THEN 'certificate' ELSE 'asset' END;
BEGIN
    IF old_type = new_type THEN
        RETURN NEW;
    END IF;
    UPDATE entity_links e SET source_type = new_type
    WHERE e.source_type = old_type AND e.source_id = NEW.id
      AND NOT EXISTS (SELECT 1 FROM entity_links o
                      WHERE o.company_id = e.company_id AND o.source_type = new_type AND o.source_id = NEW.id
                        AND o.target_type = e.target_type AND o.target_id = e.target_id
                        AND o.relationship_type = e.relationship_type AND o.origin = e.origin);
    UPDATE entity_links e SET target_type = new_type
    WHERE e.target_type = old_type AND e.target_id = NEW.id
      AND NOT EXISTS (SELECT 1 FROM entity_links o
                      WHERE o.company_id = e.company_id AND o.target_type = new_type AND o.target_id = NEW.id
                        AND o.source_type = e.source_type AND o.source_id = e.source_id
                        AND o.relationship_type = e.relationship_type AND o.origin = e.origin);
    DELETE FROM entity_links
    WHERE (source_type = old_type AND source_id = NEW.id) OR (target_type = old_type AND target_id = NEW.id);
    RETURN NEW;
END;
$$
"""

ENTITY_LINK_FORGET_TRIGGERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("assets", ("asset", "certificate")),
    ("business_applications", ("business_app",)),
    ("business_services", ("business_service",)),
    ("contracts", ("contract",)),
    ("licence_products", ("licence",)),
    ("locations", ("location",)),
    ("suppliers", ("supplier",)),
    ("teams", ("team",)),
    ("users", ("person",)),
)

SEED_COMPANIES = [{'name': 'Our organisation', 'name_key': 'our organisation'}]
SEED_TAG_COUNTERS = [{'prefix': 'CLD', 'last': 0}, {'prefix': 'CRT', 'last': 0}, {'prefix': 'FAC', 'last': 0}, {'prefix': 'HW', 'last': 0}, {'prefix': 'INF', 'last': 0}, {'prefix': 'INT', 'last': 0}, {'prefix': 'PER', 'last': 0}, {'prefix': 'REC', 'last': 0}, {'prefix': 'SUP', 'last': 0}, {'prefix': 'SW', 'last': 0}, {'prefix': 'VM', 'last': 0}]
SEED_CLASSIFICATIONS = [{'name': 'Public', 'rank': 10, 'description': '', 'is_active': True}, {'name': 'Internal', 'rank': 20, 'description': '', 'is_active': True}, {'name': 'Confidential', 'rank': 30, 'description': '', 'is_active': True}, {'name': 'Highly Confidential', 'rank': 40, 'description': '', 'is_active': True}]
SEED_CATEGORIES = [{'key': 'ai_agent', 'label': 'AI agent', 'tag_prefix': 'AGT', 'subtypes': ['Agent', 'Other'], 'hidden_fields': ['warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'location_id'], 'field_labels': {}, 'detail_fields': [], 'built_in': True, 'is_active': True, 'rank': 130, 'confirm_every_months': None, 'icon': 'crystal', 'area': None}, {'key': 'certificate', 'label': 'Certificate / domain / key', 'tag_prefix': 'CRT', 'subtypes': ['TLS certificate', 'Domain name', 'Code-signing certificate', 'Encryption key'], 'hidden_fields': ['purchase_date', 'purchase_cost', 'currency', 'purchase_order', 'warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'deployed_date', 'assigned_user_id', 'location_id'], 'field_labels': {'end_of_life': 'Expiry date', 'hostname': 'Domain / common name'}, 'detail_fields': [['issuer', 'Issuer / registrar', 'text', None, ''], ['auto_renew', 'Renews automatically', 'select', {'yes': 'Yes', 'no': 'No', 'unknown': 'Unknown'}, '']], 'built_in': True, 'is_active': True, 'rank': 100, 'confirm_every_months': None, 'icon': 'cert', 'area': None}, {'key': 'cloud_service', 'label': 'Cloud / SaaS service', 'tag_prefix': 'CLD', 'subtypes': ['SaaS', 'IaaS / PaaS', 'Managed service', 'Subscription'], 'hidden_fields': ['warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'location_id'], 'field_labels': {'deployed_date': 'Go-live date', 'end_of_life': 'Planned retirement'}, 'detail_fields': [['application_type', 'Application type', 'select', {'api': 'API', 'app_extension': 'Application extension', 'browser_extension': 'Browser extension', 'mobile': 'Mobile application', 'office_addin': 'Office add-in', 'self_developed': 'Self-developed application', 'teams': 'Teams application', 'web_saas': 'Web application / SaaS', 'windows': 'Windows application (desktop / server)', 'macos': 'macOS application', 'not_sure': 'Not sure'}, 'Same choices as the Freshservice request form.'], ['service_url', 'Service URL', 'url', None, 'Sign-in or admin address.'], ['tenant', 'Tenant / instance', 'text', None, 'Tenant name, instance ID or account number.'], ['hosting_region', 'Data hosting region', 'text', None, "Where the provider stores your organisation's data, for example UK South."], ['sso', 'Single sign-on (Entra ID)', 'select', {'yes': 'Yes', 'no': 'No', 'unknown': 'Unknown'}, ''], ['mfa', 'MFA enforced', 'select', {'yes': 'Yes', 'no': 'No', 'unknown': 'Unknown'}, ''], ['ai_used', 'Uses AI', 'select', {'yes': 'Yes', 'no': 'No', 'unknown': 'Unknown'}, 'As answered on the Freshservice request.']], 'built_in': True, 'is_active': True, 'rank': 50, 'confirm_every_months': None, 'icon': 'cloud', 'area': None}, {'key': 'enterprise_app', 'label': 'Enterprise app', 'tag_prefix': 'EAP', 'subtypes': ['Single sign-on app', 'Integration', 'Other'], 'hidden_fields': ['warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'location_id'], 'field_labels': {}, 'detail_fields': [], 'built_in': True, 'is_active': True, 'rank': 120, 'confirm_every_months': None, 'icon': 'app', 'area': None}, {'key': 'facility', 'label': 'Facility', 'tag_prefix': 'FAC', 'subtypes': ['Office', 'Data centre', 'Comms room', 'Secure storage'], 'hidden_fields': ['warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'deployed_date', 'assigned_user_id'], 'field_labels': {}, 'detail_fields': [['access_control', 'Access control', 'text', None, 'Badge, key, alarm, CCTV.']], 'built_in': True, 'is_active': True, 'rank': 60, 'confirm_every_months': None, 'icon': 'building', 'area': None}, {'key': 'hardware', 'label': 'Hardware', 'tag_prefix': 'HW', 'subtypes': ['Laptop', 'Desktop', 'Server', 'Network device', 'Mobile device', 'Tablet', 'Peripheral', 'Removable media', 'Specialist equipment', 'Authentication hardware', 'IoT / OT device'], 'hidden_fields': [], 'field_labels': {}, 'detail_fields': [['disk_encryption', 'Disk encryption', 'select', {'yes': 'Yes', 'no': 'No', 'unknown': 'Unknown'}, 'BitLocker, FileVault or equivalent enabled.']], 'built_in': True, 'is_active': True, 'rank': 20, 'confirm_every_months': None, 'icon': 'chip', 'area': None}, {'key': 'information', 'label': 'Information', 'tag_prefix': 'INF', 'subtypes': ['Dataset', 'Database', 'Document repository', 'Intellectual property', 'Customer data', 'HR data', 'Financial data'], 'hidden_fields': ['purchase_date', 'purchase_cost', 'currency', 'purchase_order', 'warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'end_of_life', 'deployed_date', 'assigned_user_id', 'supplier_id'], 'field_labels': {'location_id': 'Storage location', 'disposal_date': 'Deletion date'}, 'detail_fields': [['storage_system', 'Stored in', 'text', None, 'System or repository holding the information.'], ['retention_period', 'Retention period', 'text', None, 'From the retention schedule.']], 'built_in': True, 'is_active': True, 'rank': 10, 'confirm_every_months': None, 'icon': 'database', 'area': None}, {'key': 'intangible', 'label': 'Intangible', 'tag_prefix': 'INT', 'subtypes': ['Reputation', 'Brand', 'Goodwill', 'Other'], 'hidden_fields': ['purchase_date', 'purchase_cost', 'currency', 'purchase_order', 'warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'end_of_life', 'deployed_date', 'assigned_user_id', 'location_id', 'supplier_id'], 'field_labels': {}, 'detail_fields': [], 'built_in': True, 'is_active': True, 'rank': 110, 'confirm_every_months': None, 'icon': 'crystal', 'area': None}, {'key': 'mailbox', 'label': 'Mailbox', 'tag_prefix': 'MBX', 'subtypes': ['User', 'Shared', 'Room', 'Equipment', 'Other'], 'hidden_fields': ['warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'location_id'], 'field_labels': {}, 'detail_fields': [], 'built_in': True, 'is_active': True, 'rank': 160, 'confirm_every_months': None, 'icon': 'mail', 'area': None}, {'key': 'personnel', 'label': 'Personnel / capability', 'tag_prefix': 'PER', 'subtypes': ['Role', 'Team', 'Competence', 'Capability'], 'hidden_fields': ['purchase_date', 'purchase_cost', 'currency', 'purchase_order', 'warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'end_of_life', 'deployed_date', 'assigned_user_id', 'location_id', 'supplier_id'], 'field_labels': {}, 'detail_fields': [['evidence', 'Competence evidence', 'text', None, 'Certification, training record or role profile.']], 'built_in': True, 'is_active': True, 'rank': 70, 'confirm_every_months': None, 'icon': 'person', 'area': None}, {'key': 'record', 'label': 'Record / document', 'tag_prefix': 'REC', 'subtypes': ['Policy', 'Procedure', 'Audit record', 'Contract record', 'Log source'], 'hidden_fields': ['purchase_date', 'purchase_cost', 'currency', 'purchase_order', 'warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'end_of_life', 'deployed_date', 'assigned_user_id', 'supplier_id'], 'field_labels': {'location_id': 'Storage location', 'disposal_date': 'Destruction date'}, 'detail_fields': [['storage_system', 'Stored in', 'text', None, 'System or repository holding the record.'], ['retention_period', 'Retention period', 'text', None, 'From the retention schedule.']], 'built_in': True, 'is_active': True, 'rank': 80, 'confirm_every_months': None, 'icon': 'file', 'area': None}, {'key': 'service_account', 'label': 'Service account', 'tag_prefix': 'SVC', 'subtypes': ['Service account', 'Managed identity', 'Other'], 'hidden_fields': ['warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'location_id'], 'field_labels': {}, 'detail_fields': [], 'built_in': True, 'is_active': True, 'rank': 150, 'confirm_every_months': None, 'icon': 'key', 'area': None}, {'key': 'sharepoint_site', 'label': 'SharePoint site', 'tag_prefix': 'SPS', 'subtypes': ['Team site', 'Communication site', 'Other'], 'hidden_fields': ['warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'location_id'], 'field_labels': {}, 'detail_fields': [], 'built_in': True, 'is_active': True, 'rank': 140, 'confirm_every_months': None, 'icon': 'sharepoint', 'area': None}, {'key': 'software', 'label': 'Software', 'tag_prefix': 'SW', 'subtypes': ['Application', 'Operating system', 'Utility', 'Development tool', 'Firmware', 'Security tool'], 'hidden_fields': ['warranty_start', 'warranty_end', 'serial_number', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'disposal_method', 'disposal_evidence', 'location_id'], 'field_labels': {'end_of_life': 'Vendor end of life', 'support_end': 'Vendor support end', 'manufacturer': 'Vendor'}, 'detail_fields': [['application_type', 'Application type', 'select', {'api': 'API', 'app_extension': 'Application extension', 'browser_extension': 'Browser extension', 'mobile': 'Mobile application', 'office_addin': 'Office add-in', 'self_developed': 'Self-developed application', 'teams': 'Teams application', 'web_saas': 'Web application / SaaS', 'windows': 'Windows application (desktop / server)', 'macos': 'macOS application', 'not_sure': 'Not sure'}, 'Same choices as the Freshservice request form.'], ['version', 'Version', 'text', None, 'Version or release in use.'], ['licence_type', 'Licence type', 'select', {'subscription': 'Subscription', 'perpetual': 'Perpetual', 'open_source': 'Open source', 'freeware': 'Freeware', 'internal': 'Internally developed'}, ''], ['licence_metric', 'Licence metric', 'text', None, 'Per user, per device, per core, site licence.']], 'built_in': True, 'is_active': True, 'rank': 30, 'confirm_every_months': None, 'icon': 'app', 'area': None}, {'key': 'supplier', 'label': 'Supplier / service provider', 'tag_prefix': 'SUP', 'subtypes': ['Supplier', 'Service provider', 'Outsourced function'], 'hidden_fields': ['purchase_date', 'purchase_cost', 'currency', 'purchase_order', 'warranty_start', 'warranty_end', 'serial_number', 'manufacturer', 'model', 'hostname', 'mac_addresses', 'ip_addresses', 'entra_device_id', 'os_name', 'os_version', 'support_end', 'disposal_method', 'disposal_evidence', 'end_of_life', 'deployed_date', 'assigned_user_id', 'location_id'], 'field_labels': {}, 'detail_fields': [], 'built_in': True, 'is_active': True, 'rank': 90, 'confirm_every_months': None, 'icon': 'orgs', 'area': None}, {'key': 'virtual', 'label': 'Virtual machine / container', 'tag_prefix': 'VM', 'subtypes': ['Virtual machine', 'Container', 'Virtual appliance'], 'hidden_fields': ['purchase_date', 'purchase_cost', 'currency', 'purchase_order', 'warranty_start', 'warranty_end'], 'field_labels': {'location_id': 'Hosting location'}, 'detail_fields': [['platform', 'Platform', 'text', None, 'Hyper-V, VMware, Azure, AWS and so on.'], ['size', 'Size / SKU', 'text', None, 'vCPU and memory, or the cloud instance size.']], 'built_in': True, 'is_active': True, 'rank': 40, 'confirm_every_months': None, 'icon': 'vm', 'area': None}]
SEED_SAVED_FILTERS = [{'name': 'vCenter machines not in Tenable', 'name_key': 'vcenter machines not in tenable', 'query': 'seen_by=vcenter&not_seen_by=tenable', 'shared_key': 'gap-vcenter-tenable'}, {'name': 'Configuration Manager devices not in Tenable', 'name_key': 'configuration manager devices not in tenable', 'query': 'seen_by=configmgr&not_seen_by=tenable', 'shared_key': 'gap-configmgr-tenable'}, {'name': 'Azure machines not in Defender', 'name_key': 'azure machines not in defender', 'query': 'seen_by=azure&not_seen_by=defender', 'shared_key': 'gap-azure-defender'}, {'name': 'Intune devices not in Defender', 'name_key': 'intune devices not in defender', 'query': 'seen_by=intune&not_seen_by=defender', 'shared_key': 'gap-intune-defender'}, {'name': 'Defender devices not in Tenable', 'name_key': 'defender devices not in tenable', 'query': 'seen_by=defender&not_seen_by=tenable', 'shared_key': 'gap-defender-tenable'}]


SHARED: tuple[tuple[str, str, str], ...] = tuple(
    (row["shared_key"], row["name"], row["query"]) for row in SEED_SAVED_FILTERS
)


def _classification_seed_rows() -> list[dict[str, object]]:
    raw = os.environ.get("CLASSIFICATION_LEVELS", "")
    if not raw.strip():
        return SEED_CLASSIFICATIONS
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for part in raw.split(","):
        name = part.strip()
        if not name:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        rows.append({"name": name, "rank": (len(rows) + 1) * 10, "description": "", "is_active": True})
    return rows or SEED_CLASSIFICATIONS


def seed(bind) -> int:
    """Populate built-in companies, tag counters, classification levels, categories, and shared filters."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if bind.execute(sa.text("SELECT count(*) FROM companies")).scalar_one() == 0:
        for company in SEED_COMPANIES:
            bind.execute(
                sa.text("INSERT INTO companies (name, name_key, created_at) VALUES (:name, :name_key, :created_at)"),
                {**company, "created_at": now},
            )
    for counter in SEED_TAG_COUNTERS:
        bind.execute(
            sa.text("INSERT INTO tag_counters (prefix, last) VALUES (:prefix, :last) ON CONFLICT (prefix) DO NOTHING"),
            counter,
        )
    if bind.execute(sa.text("SELECT count(*) FROM classification_levels")).scalar_one() == 0:
        for level in _classification_seed_rows():
            bind.execute(
                sa.text(
                    "INSERT INTO classification_levels (name, rank, description, is_active) "
                    "VALUES (:name, :rank, :description, :is_active)"
                ),
                level,
            )
    for cat in SEED_CATEGORIES:
        bind.execute(
            sa.text(
                "INSERT INTO categories (key, label, tag_prefix, subtypes, hidden_fields, field_labels, detail_fields, "
                "built_in, is_active, rank, confirm_every_months, icon, area) "
                "VALUES (:key, :label, :tag_prefix, CAST(:subtypes AS json), CAST(:hidden_fields AS json), "
                "CAST(:field_labels AS json), CAST(:detail_fields AS json), :built_in, :is_active, :rank, "
                ":confirm_every_months, :icon, :area) ON CONFLICT (key) DO NOTHING"
            ),
            {
                **cat,
                "subtypes": _json.dumps(cat["subtypes"]),
                "hidden_fields": _json.dumps(cat["hidden_fields"]),
                "field_labels": _json.dumps(cat["field_labels"]),
                "detail_fields": _json.dumps(cat["detail_fields"]),
            },
        )
    added_shared = 0
    for row in SEED_SAVED_FILTERS:
        if not bind.execute(
            sa.text("SELECT 1 FROM saved_filters WHERE shared_key = :shared_key"),
            {"shared_key": row["shared_key"]},
        ).scalar():
            bind.execute(
                sa.text(
                    "INSERT INTO saved_filters (user_id, name, name_key, query, created_at, updated_at, shared_key) "
                    "VALUES (NULL, :name, :name_key, :query, :now, :now, :shared_key)"
                ),
                {**row, "now": now},
            )
            added_shared += 1
    return added_shared


# The assistant and quick answer tables belong to Assizio Intelligence (#1007), whose own migration history creates them
# or keeps the ones an earlier release of this baseline made. They reference users and problem_reports, so going back to
# an empty database takes them and that history's version table away first.
INTELLIGENCE_TABLES = ("coverage_policy_exceptions", "coverage_policy_versions", "coverage_policies",
                       "intelligence_saved_queries", "adapter_field_schemas",
                       "quick_answer_lookups", "quick_answer_drafts", "assistant_previews", "assistant_calls",
                       "assistant_grants", "assistant_codes", "assistant_clients")


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    # ### commands auto generated by Alembic - please adjust! ###
    op.create_table('alert_lists',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=100), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('kinds', sa.JSON(), nullable=False),
    sa.Column('asset_filter', sa.String(length=1000), nullable=False),
    sa.Column('frequency', sa.String(length=10), nullable=False),
    sa.Column('weekday', sa.Integer(), nullable=True),
    sa.Column('month_day', sa.Integer(), nullable=True),
    sa.Column('recipients', sa.JSON(), nullable=False),
    sa.Column('send_to_owners', sa.Boolean(), nullable=False),
    sa.Column('schedule_done_on', sa.Date(), nullable=True),
    sa.Column('last_run', sa.JSON(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('created_by', sa.String(length=254), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.Column('updated_by', sa.String(length=254), nullable=False),
    sa.CheckConstraint("frequency IN ('daily', 'weekly', 'monthly')", name='ck_alert_lists_frequency'),
    sa.CheckConstraint('month_day IS NULL OR month_day BETWEEN 1 AND 28', name='ck_alert_lists_month_day'),
    sa.CheckConstraint('weekday IS NULL OR weekday BETWEEN 0 AND 6', name='ck_alert_lists_weekday'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name_key')
    )
    op.create_table('alert_sends',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('source_id', sa.Integer(), nullable=False),
    sa.Column('run_key', sa.String(length=80), nullable=False),
    sa.Column('address', sa.String(length=254), nullable=False),
    sa.Column('sent_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('kind', 'source_id', 'run_key', 'address', name='uq_alert_sends_once')
    )
    op.create_index(op.f('ix_alert_sends_sent_at'), 'alert_sends', ['sent_at'], unique=False)
    op.create_table('app_settings',
    sa.Column('key', sa.String(length=100), nullable=False),
    sa.Column('value', sa.JSON(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.Column('updated_by', sa.String(length=254), nullable=True),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_table('audit_events',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(), nullable=False),
    sa.Column('actor', sa.String(length=254), nullable=False),
    sa.Column('action', sa.String(length=40), nullable=False),
    sa.Column('entity_type', sa.String(length=40), nullable=False),
    sa.Column('entity_id', sa.Integer(), nullable=True),
    sa.Column('summary', sa.String(length=500), nullable=False),
    sa.Column('changes', sa.JSON(), nullable=True),
    sa.Column('seal_seq', sa.BigInteger(), nullable=True),
    sa.Column('prev_hash', sa.String(length=64), nullable=True),
    sa.Column('row_hash', sa.String(length=64), nullable=True),
    sa.Column('erased_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('seal_seq', name='uq_audit_events_seal_seq')
    )
    op.create_index(op.f('ix_audit_events_at'), 'audit_events', ['at'], unique=False)
    op.create_index(op.f('ix_audit_events_entity_id'), 'audit_events', ['entity_id'], unique=False)
    op.create_index(op.f('ix_audit_events_entity_type'), 'audit_events', ['entity_type'], unique=False)
    op.create_table('backup_runs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('finished_at', sa.DateTime(), nullable=False),
    sa.Column('ok', sa.Boolean(), nullable=False),
    sa.Column('size_bytes', sa.BigInteger(), nullable=True),
    sa.Column('message', sa.String(length=300), nullable=False),
    sa.CheckConstraint("kind IN ('nightly', 'monthly', 'server', 'restore_test')", name='ck_backup_runs_kind'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_backup_runs_kind'), 'backup_runs', ['kind'], unique=False)
    op.create_index(op.f('ix_backup_runs_started_at'), 'backup_runs', ['started_at'], unique=False)
    op.create_table('categories',
    sa.Column('key', sa.String(length=30), nullable=False),
    sa.Column('label', sa.String(length=100), nullable=False),
    sa.Column('tag_prefix', sa.String(length=10), nullable=False),
    sa.Column('subtypes', sa.JSON(), nullable=False),
    sa.Column('hidden_fields', sa.JSON(), nullable=False),
    sa.Column('field_labels', sa.JSON(), nullable=False),
    sa.Column('detail_fields', sa.JSON(), nullable=False),
    sa.Column('built_in', sa.Boolean(), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('rank', sa.Integer(), nullable=False),
    sa.Column('area', sa.String(length=20), nullable=True),
    sa.Column('confirm_every_months', sa.Integer(), nullable=True),
    sa.Column('icon', sa.String(length=30), server_default='tag', nullable=False),
    sa.PrimaryKeyConstraint('key'),
    sa.UniqueConstraint('tag_prefix')
    )
    op.create_table('checkout_terms',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('created_by', sa.String(length=254), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('classification_levels',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=60), nullable=False),
    sa.Column('rank', sa.Integer(), nullable=False),
    sa.Column('description', sa.String(length=500), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('companies',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('name_key', sa.String(length=200), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name_key')
    )
    op.execute(FIRST_COMPANY_ID_SQL)
    op.create_table('coverage_alerts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=100), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('pairs', sa.JSON(), nullable=False),
    sa.Column('asset_filter', sa.String(length=1000), nullable=False),
    sa.Column('grace_days', sa.Integer(), nullable=False),
    sa.Column('recipients', sa.JSON(), nullable=False),
    sa.Column('last_run', sa.JSON(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('created_by', sa.String(length=254), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.Column('updated_by', sa.String(length=254), nullable=False),
    sa.CheckConstraint('grace_days BETWEEN 0 AND 90', name='ck_coverage_alerts_grace_days'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name_key')
    )
    op.create_table('custom_fields',
    sa.Column('key', sa.String(length=40), nullable=False),
    sa.Column('label', sa.String(length=100), nullable=False),
    sa.Column('type', sa.String(length=20), nullable=False),
    sa.Column('categories', sa.JSON(), nullable=False),
    sa.Column('required', sa.Boolean(), nullable=False),
    sa.Column('help_text', sa.String(length=300), nullable=False),
    sa.Column('choices', sa.JSON(), nullable=False),
    sa.Column('rank', sa.Integer(), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_table('custom_roles',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=100), nullable=False),
    sa.Column('permissions', sa.JSON(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name_key')
    )
    op.create_table('directory_role_assignments',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.String(length=36), nullable=False),
    sa.Column('principal_object_id', sa.String(length=36), nullable=False),
    sa.Column('role_definition_id', sa.String(length=64), nullable=False),
    sa.Column('role_name', sa.String(length=200), nullable=False),
    sa.Column('scope', sa.String(length=300), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_directory_role_assignments_principal_object_id'), 'directory_role_assignments', ['principal_object_id'], unique=False)
    op.create_table('email_log',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('template_key', sa.String(length=40), nullable=False),
    sa.Column('recipient', sa.String(length=254), nullable=False),
    sa.Column('subject', sa.String(length=300), nullable=False),
    sa.Column('transport', sa.String(length=10), nullable=False),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('error', sa.String(length=500), nullable=True),
    sa.Column('actor', sa.String(length=254), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_email_log_created_at'), 'email_log', ['created_at'], unique=False)
    op.create_table('ended_sessions',
    sa.Column('sid', sa.String(length=64), nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('sid')
    )
    op.create_index(op.f('ix_ended_sessions_expires_at'), 'ended_sessions', ['expires_at'], unique=False)
    op.create_table('exchange_worker_jobs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.String(length=36), nullable=False),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('result_key_hash', sa.String(length=64), nullable=True),
    sa.Column('requested_by', sa.String(length=254), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('claimed_at', sa.DateTime(), nullable=True),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('message', sa.String(length=500), nullable=False),
    sa.Column('counts', sa.JSON(), nullable=False),
    sa.CheckConstraint("status IN ('queued', 'claimed', 'done', 'failed', 'expired')", name='ck_exchange_worker_jobs_status'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_exchange_worker_jobs_status'), 'exchange_worker_jobs', ['status'], unique=False)
    op.create_table('job_runs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('job', sa.String(length=40), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('ok', sa.Boolean(), nullable=False),
    sa.Column('exit_code', sa.Integer(), nullable=False),
    sa.Column('duration_ms', sa.Integer(), nullable=False),
    sa.Column('message', sa.String(length=500), nullable=False),
    sa.Column('notified', sa.Boolean(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_job_runs_job'), 'job_runs', ['job'], unique=False)
    op.create_index(op.f('ix_job_runs_started_at'), 'job_runs', ['started_at'], unique=False)
    op.create_table('job_workers',
    sa.Column('id', sa.String(length=80), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(), nullable=False),
    sa.Column('version', sa.String(length=20), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_job_workers_last_seen_at'), 'job_workers', ['last_seen_at'], unique=False)
    op.create_table('jobs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=40), nullable=False),
    sa.Column('payload', sa.JSON(), nullable=True),
    sa.Column('actor', sa.String(length=254), nullable=False),
    sa.Column('state', sa.String(length=12), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('max_attempts', sa.Integer(), nullable=False),
    sa.Column('run_at', sa.DateTime(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=True),
    sa.Column('heartbeat_at', sa.DateTime(), nullable=True),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('locked_by', sa.String(length=80), nullable=True),
    sa.Column('slot_key', sa.String(length=120), nullable=True),
    sa.Column('active_key', sa.String(length=120), nullable=True),
    sa.Column('message', sa.String(length=500), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('active_key'),
    sa.UniqueConstraint('slot_key')
    )
    op.create_index('ix_jobs_claim', 'jobs', ['state', 'run_at'], unique=False)
    op.create_index(op.f('ix_jobs_kind'), 'jobs', ['kind'], unique=False)
    op.create_table('licence_products',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.String(length=36), nullable=False),
    sa.Column('sku_id', sa.String(length=36), nullable=False),
    sa.Column('sku_part_number', sa.String(length=120), nullable=False),
    sa.Column('product_name', sa.String(length=200), nullable=False),
    sa.Column('applies_to', sa.String(length=20), nullable=False),
    sa.Column('capability_status', sa.String(length=20), nullable=False),
    sa.Column('description', sa.Text(), server_default='', nullable=False),
    sa.Column('notes', sa.Text(), server_default='', nullable=False),
    sa.Column('first_seen_at', sa.DateTime(), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(), nullable=False),
    sa.Column('gone_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'sku_id', name='uq_licence_products_tenant_sku')
    )
    op.create_table('locations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('kind', sa.String(length=80), nullable=True),
    sa.Column('address', sa.Text(), nullable=True),
    sa.Column('is_stockroom', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('rate_limits',
    sa.Column('scope', sa.String(length=32), nullable=False),
    sa.Column('key', sa.String(length=130), nullable=False),
    sa.Column('hits', postgresql.ARRAY(sa.DateTime()), nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('scope', 'key')
    )
    op.create_index(op.f('ix_rate_limits_expires_at'), 'rate_limits', ['expires_at'], unique=False)
    op.create_table('send_templates',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('subject', sa.String(length=200), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.Column('updated_by', sa.String(length=254), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('service_desk_addresses',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('address', sa.String(length=254), nullable=False),
    sa.Column('label', sa.String(length=100), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('created_by', sa.String(length=254), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('address')
    )
    op.create_table('suppliers',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('website', sa.String(length=300), nullable=True),
    sa.Column('contact_name', sa.String(length=200), nullable=True),
    sa.Column('contact_email', sa.String(length=254), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('privacy_url', sa.String(length=300), nullable=True),
    sa.Column('trust_url', sa.String(length=300), nullable=True),
    sa.Column('country', sa.String(length=100), nullable=True),
    sa.Column('company_number', sa.String(length=40), nullable=True),
    sa.Column('criticality', sa.Integer(), nullable=True),
    sa.Column('processes_personal_data', sa.Boolean(), nullable=False),
    sa.Column('dpa_in_place', sa.Boolean(), nullable=False),
    sa.Column('certifications', sa.JSON(), nullable=True),
    sa.Column('review_outcome', sa.String(length=30), nullable=True),
    sa.Column('last_review_date', sa.Date(), nullable=True),
    sa.Column('next_review_date', sa.Date(), nullable=True),
    sa.Column('grc_reference', sa.String(length=120), nullable=True),
    sa.Column('catalogue_key', sa.String(length=60), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_index(op.f('ix_suppliers_next_review_date'), 'suppliers', ['next_review_date'], unique=False)
    op.create_table('support_operators',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('email', sa.String(length=254), nullable=False),
    sa.Column('display_name', sa.String(length=200), nullable=False),
    sa.Column('password_hash', sa.String(length=300), nullable=False),
    sa.Column('mfa_secret', sa.Text(), nullable=False),
    sa.Column('mfa_last_step', sa.BigInteger(), nullable=True),
    sa.Column('mfa_counter', sa.Integer(), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('failed_logins', sa.Integer(), nullable=False),
    sa.Column('locked_until', sa.DateTime(), nullable=True),
    sa.Column('last_sign_in_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('email')
    )
    op.create_table('tag_counters',
    sa.Column('prefix', sa.String(length=10), nullable=False),
    sa.Column('last', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('prefix')
    )
    op.create_table('tags',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=100), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name_key')
    )
    op.create_table('teams',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('name_key', sa.String(length=200), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('description', sa.Text(), server_default='', nullable=False),
    sa.Column('notes', sa.Text(), server_default='', nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name_key')
    )
    op.create_table('telemetry_daily',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('feature', sa.String(length=60), nullable=False),
    sa.Column('action', sa.String(length=80), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('outcome', sa.String(length=10), nullable=False),
    sa.Column('version', sa.String(length=20), nullable=False),
    sa.Column('count', sa.Integer(), nullable=False),
    sa.Column('total_ms', sa.BigInteger(), nullable=False),
    sa.Column('max_ms', sa.Integer(), nullable=False),
    sa.Column('people', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('day', 'feature', 'action', 'role', 'outcome', 'version', name='uq_telemetry_daily_key')
    )
    op.create_index(op.f('ix_telemetry_daily_day'), 'telemetry_daily', ['day'], unique=False)
    op.create_table('telemetry_errors',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('at', sa.DateTime(), nullable=False),
    sa.Column('feature', sa.String(length=60), nullable=False),
    sa.Column('action', sa.String(length=80), nullable=False),
    sa.Column('version', sa.String(length=20), nullable=False),
    sa.Column('error_type', sa.String(length=100), nullable=False),
    sa.Column('stack', sa.JSON(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_telemetry_errors_at'), 'telemetry_errors', ['at'], unique=False)
    op.create_table('telemetry_events',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('at', sa.DateTime(), nullable=False),
    sa.Column('feature', sa.String(length=60), nullable=False),
    sa.Column('action', sa.String(length=80), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('outcome', sa.String(length=10), nullable=False),
    sa.Column('duration_ms', sa.Integer(), nullable=False),
    sa.Column('version', sa.String(length=20), nullable=False),
    sa.Column('person', sa.String(length=32), nullable=True),
    sa.CheckConstraint("outcome IN ('ok', 'denied', 'error')", name='ck_telemetry_events_outcome'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_telemetry_events_at'), 'telemetry_events', ['at'], unique=False)
    op.create_table('telemetry_warnings',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('rule', sa.String(length=80), nullable=False),
    sa.Column('week', sa.String(length=10), nullable=False),
    sa.Column('raised_at', sa.DateTime(), nullable=False),
    sa.Column('numbers', sa.JSON(), nullable=True),
    sa.Column('sent_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('rule', 'week', name='uq_telemetry_warnings_once_a_week')
    )
    op.create_table('company_tenants',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.String(length=36), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id')
    )
    op.create_index(op.f('ix_company_tenants_company_id'), 'company_tenants', ['company_id'], unique=False)
    op.create_table('coverage_alert_teams',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('alert_id', sa.Integer(), nullable=False),
    sa.Column('team_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['alert_id'], ['coverage_alerts.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('alert_id', 'team_id', name='uq_coverage_alert_teams_alert_team')
    )
    op.create_index(op.f('ix_coverage_alert_teams_team_id'), 'coverage_alert_teams', ['team_id'], unique=False)
    op.create_table('disposal_batches',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), server_default=sa.text('first_company_id()'), nullable=False),
    sa.Column('reference', sa.String(length=120), nullable=False),
    sa.Column('status', sa.String(length=10), server_default='open', nullable=False),
    sa.Column('disposal_date', sa.Date(), nullable=True),
    sa.Column('disposal_method', sa.String(length=40), nullable=True),
    sa.Column('sanitisation_level', sa.String(length=10), nullable=True),
    sa.Column('performed_by', sa.String(length=200), nullable=True),
    sa.Column('destination', sa.String(length=200), nullable=True),
    sa.Column('carrier', sa.String(length=200), nullable=True),
    sa.Column('recycler', sa.String(length=200), nullable=True),
    sa.Column('notes', sa.Text(), server_default='', nullable=False),
    sa.Column('created_by', sa.String(length=254), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('closed_by', sa.String(length=254), nullable=True),
    sa.Column('closed_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint("sanitisation_level IS NULL OR sanitisation_level IN ('clear', 'purge', 'destroy')", name='ck_disposal_batches_sanitisation_level'),
    sa.CheckConstraint("status IN ('open', 'closed')", name='ck_disposal_batches_status'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_disposal_batches_company_id'), 'disposal_batches', ['company_id'], unique=False)
    op.create_table('entity_links',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), server_default=sa.text('first_company_id()'), nullable=False),
    sa.Column('source_type', sa.String(length=20), nullable=False),
    sa.Column('source_id', sa.Integer(), nullable=False),
    sa.Column('target_type', sa.String(length=20), nullable=False),
    sa.Column('target_id', sa.Integer(), nullable=False),
    sa.Column('relationship_type', sa.String(length=30), nullable=False),
    sa.Column('origin', sa.String(length=60), server_default='manual', nullable=False),
    sa.Column('confidence', sa.Float(), server_default=sa.text('1.0'), nullable=False),
    sa.Column('metadata_json', sa.JSON(), nullable=True),
    sa.Column('first_seen_at', sa.DateTime(), server_default=sa.text("timezone('utc', now())"), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(), server_default=sa.text("timezone('utc', now())"), nullable=False),
    sa.Column('status', sa.String(length=10), server_default='active', nullable=False),
    sa.Column('miss_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.CheckConstraint("origin = 'manual' OR origin ~ '^(connector|observed):[a-z0-9_]+$'", name='ck_entity_links_origin'),
    sa.CheckConstraint("relationship_type IN ('hosted_on', 'depends_on', 'owned_by', 'used_by', 'administers', 'supplied_by', 'governed_by', 'secures', 'authenticates_via', 'member_of', 'located_at', 'supports')", name='ck_entity_links_relationship_type'),
    sa.CheckConstraint("source_type IN ('asset', 'business_app', 'person', 'supplier', 'contract', 'team', 'location', 'certificate', 'licence', 'business_service')", name='ck_entity_links_source_type'),
    sa.CheckConstraint("status IN ('active', 'stale')", name='ck_entity_links_status'),
    sa.CheckConstraint("target_type IN ('asset', 'business_app', 'person', 'supplier', 'contract', 'team', 'location', 'certificate', 'licence', 'business_service')", name='ck_entity_links_target_type'),
    sa.CheckConstraint('confidence >= 0 AND confidence <= 1', name='ck_entity_links_confidence'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'source_type', 'source_id', 'target_type', 'target_id', 'relationship_type', 'origin', name='uq_entity_links_edge')
    )
    op.create_index(op.f('ix_entity_links_company_id'), 'entity_links', ['company_id'], unique=False)
    op.create_index('ix_entity_links_company_source_status', 'entity_links', ['company_id', 'source_type', 'source_id', 'status'], unique=False)
    op.create_index('ix_entity_links_company_target_status', 'entity_links', ['company_id', 'target_type', 'target_id', 'status'], unique=False)
    op.create_index(op.f('ix_entity_links_origin'), 'entity_links', ['origin'], unique=False)
    op.create_index(op.f('ix_entity_links_source_id'), 'entity_links', ['source_id'], unique=False)
    op.create_index(op.f('ix_entity_links_target_id'), 'entity_links', ['target_id'], unique=False)
    op.create_table('licence_daily_facts',
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('to_reclaim', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.ForeignKeyConstraint(['product_id'], ['licence_products.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('day', 'product_id')
    )
    op.create_table('portfolio_revisions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('context', sa.Text(), nullable=False),
    sa.Column('delivery', sa.Text(), nullable=False),
    sa.Column('profile', sa.Text(), nullable=False),
    sa.Column('mode', sa.Text(), nullable=False),
    sa.Column('outcome', sa.Text(), nullable=True),
    sa.Column('products', sa.JSON(), nullable=False),
    sa.Column('product_labels', sa.JSON(), nullable=True),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('conditions', sa.Text(), nullable=True),
    sa.Column('owner', sa.Text(), nullable=True),
    sa.Column('review_date', sa.Date(), nullable=True),
    sa.Column('audit_id', sa.Integer(), nullable=False),
    sa.Column('mapping_revision', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['audit_id'], ['audit_events.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_portfolio_scope', 'portfolio_revisions', ['company_id', 'context', 'delivery', 'id'], unique=False)
    op.create_table('publisher_links',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('publisher', sa.Text(), nullable=False),
    sa.Column('role', sa.Text(), nullable=False),
    sa.Column('supplier_id', sa.Integer(), nullable=False),
    sa.Column('audit_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['audit_id'], ['audit_events.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['supplier_id'], ['suppliers.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'publisher', 'role', name='uq_publisher_role')
    )
    op.create_index(op.f('ix_publisher_links_supplier_id'), 'publisher_links', ['supplier_id'], unique=False)
    op.create_table('relationship_decisions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('client_id', sa.Integer(), nullable=False),
    sa.Column('server_id', sa.Integer(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('actor_id', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(), nullable=False),
    sa.Column('state', sa.Text(), nullable=False),
    sa.Column('action', sa.Text(), nullable=False),
    sa.Column('evidence_ids', sa.JSON(), nullable=False),
    sa.Column('threshold', sa.Integer(), nullable=False),
    sa.Column('window_days', sa.Integer(), nullable=False),
    sa.Column('reset_id', sa.Text(), nullable=True),
    sa.Column('snapshot', sa.JSON(), nullable=False),
    sa.CheckConstraint('client_id <> server_id', name='ck_decision_direction'),
    sa.CheckConstraint('revision > 0 AND threshold > 0 AND window_days >= threshold', name='ck_decision_threshold'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'client_id', 'server_id', 'revision')
    )
    op.create_table('relationship_feeds',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('origin', sa.Text(), nullable=False),
    sa.Column('instance_id', sa.Integer(), nullable=False),
    sa.Column('mapping_version', sa.Text(), nullable=False),
    sa.Column('state', sa.Text(), nullable=False),
    sa.Column('generation', sa.Integer(), nullable=False),
    sa.Column('coverage', sa.Text(), nullable=False),
    sa.Column('last_good_at', sa.DateTime(), nullable=True),
    sa.Column('clean_from', sa.Date(), nullable=True),
    sa.Column('changed_at', sa.DateTime(), nullable=False),
    sa.Column('policy', sa.JSON(), nullable=False),
    sa.CheckConstraint("origin IN ('defender','collector','darktrace')", name='ck_relationship_feeds_0'),
    sa.CheckConstraint("state IN ('observing','enabled','paused','quarantined')", name='ck_relationship_feeds_1'),
    sa.CheckConstraint('instance_id > 0', name='ck_relationship_feeds_2'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'origin', 'instance_id', name='uq_relationship_feeds')
    )
    op.create_table('relationship_identities',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('origin', sa.Text(), nullable=False),
    sa.Column('instance_id', sa.Integer(), nullable=False),
    sa.Column('device_ref', sa.Text(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('valid_from', sa.DateTime(), nullable=False),
    sa.Column('valid_until', sa.DateTime(), nullable=False),
    sa.Column('hostname', sa.Text(), nullable=True),
    sa.Column('mac', sa.Text(), nullable=True),
    sa.Column('address', sa.Text(), nullable=True),
    sa.Column('basis', sa.Text(), nullable=False),
    sa.CheckConstraint("origin IN ('defender','collector','darktrace')", name='ck_relationship_identities_1'),
    sa.CheckConstraint('valid_from < valid_until', name='ck_relationship_identities_0'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'origin', 'instance_id', 'device_ref', 'valid_from', name='uq_relationship_identities')
    )
    op.create_index('ix_relationship_identities_0', 'relationship_identities', ['company_id', 'origin', 'instance_id', 'asset_id'], unique=False)
    op.create_table('relationship_resets',
    sa.Column('reset_id', sa.Text(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('actor_id', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('selection', sa.JSON(), nullable=False),
    sa.Column('revision', sa.Text(), nullable=False),
    sa.Column('counts', sa.JSON(), nullable=False),
    sa.Column('changes', sa.JSON(), nullable=False),
    sa.Column('undo_until', sa.DateTime(), nullable=False),
    sa.Column('undone_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('reset_id'),
    sa.UniqueConstraint('company_id', 'revision', name='uq_relationship_resets')
    )
    op.create_table('software_decisions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('product', sa.Text(), nullable=False),
    sa.Column('decision', sa.Text(), nullable=False),
    sa.Column('needs_review', sa.Boolean(), nullable=False),
    sa.Column('next_review', sa.Date(), nullable=True),
    sa.Column('personal_data', sa.Text(), nullable=True),
    sa.Column('ai_use', sa.Text(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('decided_by', sa.Text(), nullable=True),
    sa.Column('decided_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint("ai_use IN ('none','feature','service')", name='ck_software_decisions_ai_use'),
    sa.CheckConstraint("personal_data IN ('yes','no')", name='ck_software_decisions_personal_data'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_software_decisions_scope', 'software_decisions', ['company_id', 'product'], unique=True)
    op.create_table('software_mappings',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('lookup', sa.Text(), nullable=False),
    sa.Column('target', sa.Text(), nullable=True),
    sa.Column('actor', sa.Text(), nullable=False),
    sa.Column('changed_at', sa.DateTime(), nullable=False),
    sa.Column('previous', sa.Text(), nullable=True),
    sa.Column('detail', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_software_mappings_scope', 'software_mappings', ['company_id', 'kind', 'lookup'], unique=False)
    op.create_table('stock_levels',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('location_id', sa.Integer(), nullable=False),
    sa.Column('category', sa.String(length=30), nullable=False),
    sa.Column('model', sa.String(length=200), server_default='', nullable=False),
    sa.Column('minimum', sa.Integer(), nullable=False),
    sa.CheckConstraint('minimum >= 0', name='ck_stock_levels_minimum'),
    sa.ForeignKeyConstraint(['location_id'], ['locations.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('location_id', 'category', 'model', name='uq_stock_levels_location_item')
    )
    op.create_index(op.f('ix_stock_levels_location_id'), 'stock_levels', ['location_id'], unique=False)
    op.create_table('stock_takes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('location_id', sa.Integer(), nullable=True),
    sa.Column('location_name', sa.String(length=200), nullable=False),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('started_by', sa.String(length=254), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('finished_by', sa.String(length=254), nullable=False),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('snapshot_at', sa.DateTime(), nullable=True),
    sa.Column('snapshot_from_upgrade', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.CheckConstraint("status IN ('open', 'paused', 'finished')", name='ck_stock_takes_status'),
    sa.ForeignKeyConstraint(['location_id'], ['locations.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_stock_takes_location_id'), 'stock_takes', ['location_id'], unique=False)
    op.create_table('tag_rules',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=100), nullable=False),
    sa.Column('tag_id', sa.Integer(), nullable=False),
    sa.Column('query', sa.String(length=1000), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['tag_id'], ['tags.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name_key')
    )
    op.create_index(op.f('ix_tag_rules_tag_id'), 'tag_rules', ['tag_id'], unique=False)
    op.create_table('users',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('email', sa.String(length=254), nullable=False),
    sa.Column('display_name', sa.String(length=200), nullable=False),
    sa.Column('department', sa.String(length=200), nullable=True),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('description', sa.Text(), server_default='', nullable=False),
    sa.Column('notes', sa.Text(), server_default='', nullable=False),
    sa.Column('entra_account_state', sa.String(length=20), nullable=True),
    sa.Column('entra_state_since', sa.DateTime(), nullable=True),
    sa.Column('entra_checked_at', sa.DateTime(), nullable=True),
    sa.Column('company_id', sa.Integer(), server_default=sa.text('first_company_id()'), nullable=False),
    sa.CheckConstraint("entra_account_state IS NULL OR entra_account_state IN ('enabled', 'disabled', 'not_found')", name='ck_users_entra_account_state'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_users_company_id'), 'users', ['company_id'], unique=False)
    op.create_index(op.f('ix_users_email'), 'users', ['email'], unique=True)
    op.create_table('access_limits',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tag_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('team_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('(user_id IS NULL) <> (team_id IS NULL)', name='ck_access_limits_person_or_team'),
    sa.ForeignKeyConstraint(['tag_id'], ['tags.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_access_limits_tag_id'), 'access_limits', ['tag_id'], unique=False)
    op.create_index(op.f('ix_access_limits_team_id'), 'access_limits', ['team_id'], unique=False)
    op.create_index(op.f('ix_access_limits_user_id'), 'access_limits', ['user_id'], unique=False)
    op.create_index('uq_access_limits_team_tag', 'access_limits', ['team_id', 'tag_id'], unique=True, postgresql_where=sa.text('team_id IS NOT NULL'))
    op.create_index('uq_access_limits_user_tag', 'access_limits', ['user_id', 'tag_id'], unique=True, postgresql_where=sa.text('user_id IS NOT NULL'))
    op.create_table('access_reviews',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('subject_id', sa.Integer(), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.Column('purpose', sa.String(length=500), nullable=False),
    sa.Column('next_review', sa.Date(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.CheckConstraint("kind IN ('person', 'service', 'integration', 'assistant')", name='ck_access_review_kind'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'kind', 'subject_id', name='uq_access_review_subject')
    )
    op.create_index(op.f('ix_access_reviews_owner_id'), 'access_reviews', ['owner_id'], unique=False)
    op.create_table('alert_list_people',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('alert_list_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['alert_list_id'], ['alert_lists.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('alert_list_id', 'user_id', name='uq_alert_list_people_list_user')
    )
    op.create_index(op.f('ix_alert_list_people_user_id'), 'alert_list_people', ['user_id'], unique=False)
    op.create_table('assets',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_tag', sa.String(length=40), nullable=False),
    sa.Column('name', sa.String(length=300), nullable=False),
    sa.Column('category', sa.String(length=30), nullable=False),
    sa.Column('subtype', sa.String(length=100), nullable=True),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.Column('owner_group', sa.String(length=200), nullable=True),
    sa.Column('custodian_id', sa.Integer(), nullable=True),
    sa.Column('assigned_user_id', sa.Integer(), nullable=True),
    sa.Column('department', sa.String(length=200), nullable=True),
    sa.Column('company_id', sa.Integer(), server_default=sa.text('first_company_id()'), nullable=False),
    sa.Column('classification', sa.String(length=60), nullable=True),
    sa.Column('criticality', sa.Integer(), nullable=True),
    sa.Column('confidentiality', sa.Integer(), nullable=True),
    sa.Column('integrity', sa.Integer(), nullable=True),
    sa.Column('availability', sa.Integer(), nullable=True),
    sa.Column('contains_personal_data', sa.Boolean(), nullable=False),
    sa.Column('lifecycle_stage', sa.String(length=20), nullable=False),
    sa.Column('location_id', sa.Integer(), nullable=True),
    sa.Column('supplier_id', sa.Integer(), nullable=True),
    sa.Column('purchase_date', sa.Date(), nullable=True),
    sa.Column('purchase_cost', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('purchase_order', sa.String(length=100), nullable=True),
    sa.Column('deployed_date', sa.Date(), nullable=True),
    sa.Column('warranty_start', sa.Date(), nullable=True),
    sa.Column('warranty_end', sa.Date(), nullable=True),
    sa.Column('support_end', sa.Date(), nullable=True),
    sa.Column('end_of_life', sa.Date(), nullable=True),
    sa.Column('next_review', sa.Date(), nullable=True),
    sa.Column('last_reviewed', sa.Date(), nullable=True),
    sa.Column('confirm_every_months', sa.Integer(), nullable=True),
    sa.Column('disposal_date', sa.Date(), nullable=True),
    sa.Column('disposal_method', sa.String(length=40), nullable=True),
    sa.Column('disposal_evidence', sa.String(length=500), nullable=True),
    sa.Column('disposal_performed_by', sa.String(length=200), nullable=True),
    sa.Column('sanitisation_level', sa.String(length=10), nullable=True),
    sa.Column('disposal_destination', sa.String(length=200), nullable=True),
    sa.Column('disposal_carrier', sa.String(length=200), nullable=True),
    sa.Column('disposal_recycler', sa.String(length=200), nullable=True),
    sa.Column('disposal_batch_id', sa.Integer(), nullable=True),
    sa.Column('stage_changed_at', sa.DateTime(), nullable=True),
    sa.Column('serial_number', sa.String(length=120), nullable=True),
    sa.Column('hostname', sa.String(length=255), nullable=True),
    sa.Column('entra_device_id', sa.String(length=64), nullable=True),
    sa.Column('mac_addresses', sa.JSON(), nullable=True),
    sa.Column('ip_addresses', sa.JSON(), nullable=True),
    sa.Column('manufacturer', sa.String(length=200), nullable=True),
    sa.Column('model', sa.String(length=200), nullable=True),
    sa.Column('os_name', sa.String(length=200), nullable=True),
    sa.Column('os_version', sa.String(length=100), nullable=True),
    sa.Column('attributes', sa.JSON(), nullable=True),
    sa.Column('tags', sa.JSON(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('discovered', sa.Boolean(), nullable=False),
    sa.Column('last_seen', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.Column('missing_since', sa.Date(), nullable=True),
    sa.Column('missing_stock_take_id', sa.Integer(), nullable=True),
    sa.Column('merged_into_asset_id', sa.Integer(), nullable=True),
    sa.CheckConstraint("sanitisation_level IS NULL OR sanitisation_level IN ('clear', 'purge', 'destroy')", name='ck_assets_sanitisation_level'),
    sa.ForeignKeyConstraint(['assigned_user_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['custodian_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['disposal_batch_id'], ['disposal_batches.id'], name='fk_assets_disposal_batch_id', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['location_id'], ['locations.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['merged_into_asset_id'], ['assets.id'], name='fk_assets_merged_into_asset_id', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['missing_stock_take_id'], ['stock_takes.id'], name='fk_assets_missing_stock_take_id', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['supplier_id'], ['suppliers.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_assets_asset_tag'), 'assets', ['asset_tag'], unique=True)
    op.create_index(op.f('ix_assets_assigned_user_id'), 'assets', ['assigned_user_id'], unique=False)
    op.create_index(op.f('ix_assets_category'), 'assets', ['category'], unique=False)
    op.create_index('ix_assets_category_stage', 'assets', ['category', 'lifecycle_stage'], unique=False)
    op.create_index(op.f('ix_assets_company_id'), 'assets', ['company_id'], unique=False)
    op.create_index(op.f('ix_assets_custodian_id'), 'assets', ['custodian_id'], unique=False)
    op.create_index(op.f('ix_assets_department'), 'assets', ['department'], unique=False)
    op.create_index(op.f('ix_assets_disposal_batch_id'), 'assets', ['disposal_batch_id'], unique=False)
    op.create_index(op.f('ix_assets_end_of_life'), 'assets', ['end_of_life'], unique=False)
    op.create_index(op.f('ix_assets_entra_device_id'), 'assets', ['entra_device_id'], unique=False)
    op.create_index('ix_assets_hostname', 'assets', ['hostname'], unique=False)
    op.create_index(op.f('ix_assets_lifecycle_stage'), 'assets', ['lifecycle_stage'], unique=False)
    op.create_index(op.f('ix_assets_location_id'), 'assets', ['location_id'], unique=False)
    op.create_index(op.f('ix_assets_merged_into_asset_id'), 'assets', ['merged_into_asset_id'], unique=False)
    op.create_index(op.f('ix_assets_name'), 'assets', ['name'], unique=False)
    op.create_index(op.f('ix_assets_next_review'), 'assets', ['next_review'], unique=False)
    op.create_index('ix_assets_owner_group_key', 'assets', [sa.literal_column('lower(btrim(owner_group))')], unique=False)
    op.create_index(op.f('ix_assets_owner_id'), 'assets', ['owner_id'], unique=False)
    op.create_index('ix_assets_serial', 'assets', ['serial_number'], unique=False)
    op.create_index(op.f('ix_assets_supplier_id'), 'assets', ['supplier_id'], unique=False)
    op.create_index(op.f('ix_assets_support_end'), 'assets', ['support_end'], unique=False)
    op.create_index(op.f('ix_assets_warranty_end'), 'assets', ['warranty_end'], unique=False)
    op.create_table('business_applications',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), server_default=sa.text('first_company_id()'), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('name_key', sa.String(length=200), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=20), server_default='active', nullable=False),
    sa.Column('hosting_type', sa.String(length=20), nullable=True),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.Column('owner_team_id', sa.Integer(), nullable=True),
    sa.Column('criticality', sa.Integer(), nullable=True),
    sa.Column('confidentiality', sa.Integer(), nullable=True),
    sa.Column('integrity', sa.Integer(), nullable=True),
    sa.Column('availability', sa.Integer(), nullable=True),
    sa.Column('processes_pii', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('data_classification', sa.String(length=60), nullable=True),
    sa.Column('entra_app_id', sa.String(length=64), nullable=True),
    sa.Column('supplier_id', sa.Integer(), nullable=True),
    sa.Column('last_owner_confirmed_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['owner_team_id'], ['teams.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['supplier_id'], ['suppliers.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'name_key', name='uq_business_applications_company_name')
    )
    op.create_index(op.f('ix_business_applications_company_id'), 'business_applications', ['company_id'], unique=False)
    op.create_index(op.f('ix_business_applications_owner_id'), 'business_applications', ['owner_id'], unique=False)
    op.create_index(op.f('ix_business_applications_owner_team_id'), 'business_applications', ['owner_team_id'], unique=False)
    op.create_index(op.f('ix_business_applications_supplier_id'), 'business_applications', ['supplier_id'], unique=False)
    op.create_index('uq_business_applications_company_entra', 'business_applications', ['company_id', 'entra_app_id'], unique=True, postgresql_where=sa.text('entra_app_id IS NOT NULL'))
    op.create_table('business_services',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), server_default=sa.text('first_company_id()'), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('name_key', sa.String(length=200), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=10), server_default='live', nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.Column('owner_team_id', sa.Integer(), nullable=True),
    sa.Column('criticality', sa.Integer(), nullable=True),
    sa.Column('rto_minutes', sa.Integer(), nullable=True),
    sa.Column('rpo_minutes', sa.Integer(), nullable=True),
    sa.Column('mtd_minutes', sa.Integer(), nullable=True),
    sa.Column('bia_reviewed_on', sa.Date(), nullable=True),
    sa.Column('bia_next_review', sa.Date(), nullable=True),
    sa.Column('continuity_plan_url', sa.String(length=500), nullable=True),
    sa.Column('last_recovery_test', sa.Date(), nullable=True),
    sa.Column('last_owner_confirmed_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("continuity_plan_url IS NULL OR continuity_plan_url LIKE 'https://%%'", name='ck_business_services_plan_url'),
    sa.CheckConstraint("status IN ('live', 'planned', 'retired')", name='ck_business_services_status'),
    sa.CheckConstraint('(rto_minutes IS NULL OR rto_minutes >= 0) AND (rpo_minutes IS NULL OR rpo_minutes >= 0) AND (mtd_minutes IS NULL OR mtd_minutes >= 0)', name='ck_business_services_minutes'),
    sa.CheckConstraint('criticality IS NULL OR criticality BETWEEN 1 AND 4', name='ck_business_services_criticality'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['owner_team_id'], ['teams.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'name_key', name='uq_business_services_company_name')
    )
    op.create_index(op.f('ix_business_services_bia_next_review'), 'business_services', ['bia_next_review'], unique=False)
    op.create_index(op.f('ix_business_services_company_id'), 'business_services', ['company_id'], unique=False)
    op.create_index(op.f('ix_business_services_owner_id'), 'business_services', ['owner_id'], unique=False)
    op.create_index(op.f('ix_business_services_owner_team_id'), 'business_services', ['owner_team_id'], unique=False)
    op.create_table('collectors',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=100), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=20), server_default='pending', nullable=False),
    sa.Column('code_sha256', sa.String(length=64), nullable=True),
    sa.Column('code_expires_at', sa.DateTime(), nullable=True),
    sa.Column('public_key', sa.String(length=200), nullable=True),
    sa.Column('key_id', sa.String(length=16), nullable=True),
    sa.Column('token_sha256', sa.String(length=64), nullable=True),
    sa.Column('token_issued_at', sa.DateTime(), nullable=True),
    sa.Column('token_expires_at', sa.DateTime(), nullable=True),
    sa.Column('old_token_sha256', sa.String(length=64), nullable=True),
    sa.Column('old_token_until', sa.DateTime(), nullable=True),
    sa.Column('version', sa.String(length=20), nullable=True),
    sa.Column('platform', sa.String(length=20), nullable=True),
    sa.Column('last_contact_at', sa.DateTime(), nullable=True),
    sa.Column('update_state', sa.String(length=20), nullable=True),
    sa.Column('update_detail', sa.String(length=200), nullable=True),
    sa.Column('window_start', sa.SmallInteger(), server_default=sa.text('1'), nullable=False),
    sa.Column('window_hours', sa.SmallInteger(), server_default=sa.text('4'), nullable=False),
    sa.Column('delayed_version', sa.String(length=20), nullable=True),
    sa.Column('settings_version', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('quiet_alerted_at', sa.DateTime(), nullable=True),
    sa.Column('behind_alerted_version', sa.String(length=20), nullable=True),
    sa.Column('behind_since', sa.DateTime(), nullable=True),
    sa.Column('connection_sampling_until', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('created_by', sa.Integer(), nullable=True),
    sa.Column('revoked_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('code_sha256'),
    sa.UniqueConstraint('name_key'),
    sa.UniqueConstraint('old_token_sha256'),
    sa.UniqueConstraint('token_sha256')
    )
    op.create_index(op.f('ix_collectors_company_id'), 'collectors', ['company_id'], unique=False)
    op.create_table('contracts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=300), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('reference', sa.String(length=120), nullable=True),
    sa.Column('supplier_id', sa.Integer(), nullable=True),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.Column('start_date', sa.Date(), nullable=True),
    sa.Column('end_date', sa.Date(), nullable=True),
    sa.Column('notice_days', sa.Integer(), nullable=True),
    sa.Column('auto_renew', sa.Boolean(), nullable=False),
    sa.Column('annual_cost', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('quantity', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.Column('company_id', sa.Integer(), server_default=sa.text('first_company_id()'), nullable=False),
    sa.Column('source_system', sa.String(length=30), server_default='manual', nullable=False),
    sa.Column('external_id', sa.String(length=100), nullable=True),
    sa.Column('external_url', sa.String(length=500), nullable=True),
    sa.Column('external_vendor_id', sa.String(length=100), nullable=True),
    sa.Column('raw_vendor_name', sa.String(length=200), nullable=True),
    sa.Column('sync_status', sa.String(length=20), server_default='active', nullable=False),
    sa.Column('last_synced_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['supplier_id'], ['suppliers.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_contracts_company_id'), 'contracts', ['company_id'], unique=False)
    op.create_index(op.f('ix_contracts_end_date'), 'contracts', ['end_date'], unique=False)
    op.create_index(op.f('ix_contracts_external_id'), 'contracts', ['external_id'], unique=False)
    op.create_index(op.f('ix_contracts_name'), 'contracts', ['name'], unique=False)
    op.create_index(op.f('ix_contracts_owner_id'), 'contracts', ['owner_id'], unique=False)
    op.create_index(op.f('ix_contracts_source_system'), 'contracts', ['source_system'], unique=False)
    op.create_index(op.f('ix_contracts_supplier_id'), 'contracts', ['supplier_id'], unique=False)
    op.create_index('uq_contracts_company_source_external', 'contracts', ['company_id', 'source_system', 'external_id'], unique=True, postgresql_where=sa.text('external_id IS NOT NULL'))
    op.create_table('coverage_alert_people',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('alert_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['alert_id'], ['coverage_alerts.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('alert_id', 'user_id', name='uq_coverage_alert_people_alert_user')
    )
    op.create_index(op.f('ix_coverage_alert_people_user_id'), 'coverage_alert_people', ['user_id'], unique=False)
    op.create_table('dashboards',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.Column('tiles', sa.JSON(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.Column('updated_by', sa.String(length=254), server_default='', nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('owner_id')
    )
    op.create_index('uq_dashboards_default', 'dashboards', [sa.literal_column('(owner_id IS NULL)')], unique=True, postgresql_where=sa.text('owner_id IS NULL'))
    op.create_table('directory_accounts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.String(length=36), nullable=False),
    sa.Column('entra_object_id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('display_name', sa.String(length=200), nullable=False),
    sa.Column('email', sa.String(length=254), nullable=False),
    sa.Column('is_guest', sa.Boolean(), nullable=False),
    sa.Column('account_enabled', sa.Boolean(), nullable=False),
    sa.Column('seen_at', sa.DateTime(), nullable=False),
    sa.Column('created_in_source', sa.DateTime(), nullable=True),
    sa.Column('last_sign_in_at', sa.DateTime(), nullable=True),
    sa.Column('last_non_interactive_sign_in_at', sa.DateTime(), nullable=True),
    sa.Column('last_successful_sign_in_at', sa.DateTime(), nullable=True),
    sa.Column('sign_in_known', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'entra_object_id', name='uq_directory_accounts_tenant_object')
    )
    op.create_index(op.f('ix_directory_accounts_user_id'), 'directory_accounts', ['user_id'], unique=False)
    op.create_table('label_preferences',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('preset', sa.String(length=30), nullable=False),
    sa.Column('fields', sa.JSON(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id')
    )
    op.create_table('licence_holders',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('entra_object_id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('display_name', sa.String(length=200), nullable=False),
    sa.Column('email', sa.String(length=254), nullable=False),
    sa.Column('is_guest', sa.Boolean(), nullable=False),
    sa.Column('account_enabled', sa.Boolean(), nullable=False),
    sa.Column('via_group', sa.Boolean(), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['product_id'], ['licence_products.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('product_id', 'entra_object_id', name='uq_licence_holders_product_account')
    )
    op.create_index(op.f('ix_licence_holders_product_id'), 'licence_holders', ['product_id'], unique=False)
    op.create_index(op.f('ix_licence_holders_user_id'), 'licence_holders', ['user_id'], unique=False)
    op.create_table('list_views',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('team_id', sa.Integer(), nullable=True),
    sa.Column('list_key', sa.String(length=100), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=100), nullable=False),
    sa.Column('query', sa.Text(), nullable=False),
    sa.Column('is_default', sa.Boolean(), nullable=False),
    sa.CheckConstraint("name_key <> '' OR (team_id IS NULL AND NOT is_default)", name='ck_list_views_private_order'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'user_id', 'list_key', 'name_key', name='uq_list_views_name')
    )
    op.create_index('ix_list_views_team', 'list_views', ['company_id', 'team_id', 'list_key'], unique=False)
    op.create_index('uq_list_views_default', 'list_views', ['company_id', 'user_id', 'list_key'], unique=True, postgresql_where=sa.text('is_default'))
    op.create_table('notification_preferences',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=30), nullable=False),
    sa.Column('channel', sa.String(length=10), nullable=False),
    sa.CheckConstraint("channel IN ('app', 'email', 'both', 'off', 'digest')", name='ck_notification_preferences_channel'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', 'kind', name='uq_notification_preferences')
    )
    op.create_table('password_resets',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('token_sha256', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('used_at', sa.DateTime(), nullable=True),
    sa.Column('cancelled_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('token_sha256')
    )
    op.create_index('ix_password_resets_user_created', 'password_resets', ['user_id', 'created_at'], unique=False)
    op.create_table('person_directory_links',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('person_id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.String(length=36), nullable=False),
    sa.Column('entra_object_id', sa.String(length=36), nullable=False),
    sa.Column('created_by', sa.String(length=254), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['person_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'entra_object_id', name='uq_person_directory_links_tenant_object')
    )
    op.create_index(op.f('ix_person_directory_links_person_id'), 'person_directory_links', ['person_id'], unique=False)
    op.create_table('problem_reports',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('uid', sa.String(length=32), nullable=False),
    sa.Column('kind', sa.String(length=10), nullable=False),
    sa.Column('title', sa.String(length=120), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('page_path', sa.String(length=200), nullable=False),
    sa.Column('app_version', sa.String(length=20), nullable=False),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.Column('created_by_id', sa.Integer(), nullable=True),
    sa.Column('reporter_email', sa.String(length=254), nullable=False),
    sa.Column('reporter_name', sa.String(length=200), nullable=False),
    sa.Column('delivery_state', sa.String(length=12), nullable=False),
    sa.Column('delivery_attempts', sa.Integer(), nullable=False),
    sa.Column('delivery_next_at', sa.DateTime(), nullable=True),
    sa.Column('delivery_last_code', sa.Integer(), nullable=True),
    sa.Column('delivered_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint("delivery_state IN ('pending', 'sent', 'not_set')", name='ck_problem_reports_delivery_state'),
    sa.CheckConstraint("kind IN ('problem', 'feature')", name='ck_problem_reports_kind'),
    sa.CheckConstraint("status IN ('open', 'answered', 'closed')", name='ck_problem_reports_status'),
    sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('uid')
    )
    op.create_index('ix_problem_reports_delivery', 'problem_reports', ['delivery_state', 'delivery_next_at'], unique=False)
    op.create_index('ix_problem_reports_kind_created', 'problem_reports', ['kind', 'created_at'], unique=False)
    op.create_index('ix_problem_reports_reporter_kind_created', 'problem_reports', ['created_by_id', 'kind', 'created_at'], unique=False)
    op.create_table('relationship_runs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('feed_id', sa.Integer(), nullable=False),
    sa.Column('run_id', sa.Text(), nullable=False),
    sa.Column('mapping_version', sa.Text(), nullable=False),
    sa.Column('generation', sa.Integer(), nullable=False),
    sa.Column('imported_at', sa.DateTime(), nullable=False),
    sa.Column('coverage', sa.Text(), nullable=False),
    sa.Column('window_start', sa.Date(), nullable=False),
    sa.Column('window_end', sa.Date(), nullable=False),
    sa.Column('fingerprint', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('pair_count', sa.Integer(), nullable=False),
    sa.CheckConstraint('window_start <= window_end', name='ck_relationship_runs_0'),
    sa.ForeignKeyConstraint(['feed_id'], ['relationship_feeds.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('feed_id', 'run_id', name='uq_relationship_runs')
    )
    op.create_table('reports',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('record_type', sa.String(length=20), nullable=False),
    sa.Column('definition', sa.JSON(), nullable=True),
    sa.Column('shared', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.Column('template_key', sa.String(length=60), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('owner_id IS NOT NULL OR shared', name='ck_reports_ownerless_is_shared'),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('template_key')
    )
    op.create_index(op.f('ix_reports_owner_id'), 'reports', ['owner_id'], unique=False)
    op.create_table('saved_filters',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('shared_key', sa.String(length=60), nullable=True),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=100), nullable=False),
    sa.Column('query', sa.String(length=1000), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('(user_id IS NULL) = (shared_key IS NOT NULL)', name='ck_saved_filters_owner_or_shared'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', 'name_key', name='uq_saved_filters_user_name')
    )
    op.create_index(op.f('ix_saved_filters_user_id'), 'saved_filters', ['user_id'], unique=False)
    op.create_index('uq_saved_filters_shared_key', 'saved_filters', ['shared_key'], unique=True)
    op.create_index('uq_saved_filters_shared_name', 'saved_filters', ['name_key'], unique=True, postgresql_where=sa.text('user_id IS NULL'))
    op.create_table('service_accounts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=True),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('description', sa.String(length=500), server_default='', nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_by', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('disabled_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint("role IN ('viewer', 'editor')", name='ck_service_accounts_role'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name', name='uq_service_accounts_name')
    )
    op.create_index(op.f('ix_service_accounts_company_id'), 'service_accounts', ['company_id'], unique=False)
    op.create_index(op.f('ix_service_accounts_created_by'), 'service_accounts', ['created_by'], unique=False)
    op.create_table('service_requests',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('sender_id', sa.Integer(), nullable=True),
    sa.Column('sender_email', sa.String(length=254), nullable=False),
    sa.Column('template', sa.String(length=100), nullable=False),
    sa.Column('subject', sa.String(length=200), nullable=False),
    sa.Column('recipients', sa.JSON(), nullable=False),
    sa.Column('per_record', sa.Boolean(), nullable=False),
    sa.Column('ticket_reference', sa.String(length=100), nullable=False),
    sa.Column('sent_at', sa.DateTime(), nullable=False),
    sa.Column('closed_at', sa.DateTime(), nullable=True),
    sa.Column('closed_by', sa.String(length=254), nullable=False),
    sa.Column('kind', sa.String(length=30), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('base_url', sa.String(length=300), nullable=False),
    sa.Column('nonce', sa.String(length=64), nullable=True),
    sa.ForeignKeyConstraint(['sender_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('nonce', name='uq_service_requests_nonce')
    )
    op.create_table('sign_in_accounts',
    sa.Column('person_id', sa.Integer(), nullable=False),
    sa.Column('password_hash', sa.String(length=300), nullable=True),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('is_owner', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('is_break_glass', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('failed_logins', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('locked_until', sa.DateTime(), nullable=True),
    sa.Column('entra_tenant_id', sa.String(length=36), nullable=True),
    sa.Column('entra_object_id', sa.String(length=36), nullable=True),
    sa.Column('last_sign_in_at', sa.DateTime(), nullable=True),
    sa.Column('mfa_secret', sa.String(length=300), nullable=True),
    sa.Column('mfa_enabled_at', sa.DateTime(), nullable=True),
    sa.Column('mfa_counter', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('mfa_last_step', sa.BigInteger(), nullable=True),
    sa.Column('mfa_failures', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('custom_role_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("(role = 'custom') = (custom_role_id IS NOT NULL)", name='ck_sign_in_accounts_custom_role_pair'),
    sa.CheckConstraint("NOT is_owner OR role = 'admin'", name='ck_sign_in_accounts_owner_is_admin'),
    sa.CheckConstraint("role IN ('staff', 'viewer', 'editor', 'admin', 'custom')", name='ck_sign_in_accounts_role'),
    sa.CheckConstraint('(entra_tenant_id IS NULL) = (entra_object_id IS NULL)', name='ck_sign_in_accounts_entra_identity_pair'),
    sa.CheckConstraint('(mfa_secret IS NULL) = (mfa_enabled_at IS NULL)', name='ck_sign_in_accounts_mfa_secret_pair'),
    sa.ForeignKeyConstraint(['custom_role_id'], ['custom_roles.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['person_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('person_id'),
    sa.UniqueConstraint('entra_tenant_id', 'entra_object_id', name='uq_sign_in_accounts_entra_identity')
    )
    op.create_index(op.f('ix_sign_in_accounts_custom_role_id'), 'sign_in_accounts', ['custom_role_id'], unique=False)
    op.create_table('suggestions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), server_default=sa.text('first_company_id()'), nullable=False),
    sa.Column('tier', sa.String(length=20), server_default='deterministic', nullable=False),
    sa.Column('rule_key', sa.String(length=40), nullable=False),
    sa.Column('fingerprint', sa.String(length=200), nullable=False),
    sa.Column('case_owner_id', sa.Integer(), nullable=True),
    sa.Column('case_revision', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('investigating', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('severity', sa.String(length=10), server_default='medium', nullable=False),
    sa.Column('entity_type', sa.String(length=20), nullable=True),
    sa.Column('entity_id', sa.Integer(), nullable=True),
    sa.Column('subject_key', sa.String(length=120), nullable=True),
    sa.Column('title', sa.String(length=300), nullable=False),
    sa.Column('rationale', sa.Text(), nullable=False),
    sa.Column('evidence_json', sa.JSON(), nullable=True),
    sa.Column('proposed_changes_json', sa.JSON(), nullable=True),
    sa.Column('confidence', sa.Float(), nullable=True),
    sa.Column('status', sa.String(length=15), server_default='pending', nullable=False),
    sa.Column('snoozed_until', sa.Date(), nullable=True),
    sa.Column('resolved_by', sa.String(length=254), nullable=True),
    sa.Column('resolved_at', sa.DateTime(), nullable=True),
    sa.Column('dismiss_reason', sa.String(length=300), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("severity IN ('critical', 'high', 'medium', 'low', 'info')", name='ck_suggestions_severity'),
    sa.CheckConstraint("status IN ('pending', 'accepted', 'dismissed', 'snoozed', 'auto_resolved')", name='ck_suggestions_status'),
    sa.CheckConstraint("tier IN ('deterministic', 'ai_enrichment')", name='ck_suggestions_tier'),
    sa.CheckConstraint('(entity_type IS NOT NULL AND entity_id IS NOT NULL) OR subject_key IS NOT NULL', name='ck_suggestions_target'),
    sa.CheckConstraint('confidence IS NULL OR (confidence >= 0 AND confidence <= 1)', name='ck_suggestions_confidence'),
    sa.ForeignKeyConstraint(['case_owner_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_suggestions_company_id'), 'suggestions', ['company_id'], unique=False)
    op.create_index('ix_suggestions_company_status', 'suggestions', ['company_id', 'status'], unique=False)
    op.create_index('ix_suggestions_entity', 'suggestions', ['entity_type', 'entity_id'], unique=False)
    op.create_index(op.f('ix_suggestions_rule_key'), 'suggestions', ['rule_key'], unique=False)
    op.create_index(op.f('ix_suggestions_severity'), 'suggestions', ['severity'], unique=False)
    op.create_index(op.f('ix_suggestions_status'), 'suggestions', ['status'], unique=False)
    op.create_index(op.f('ix_suggestions_tier'), 'suggestions', ['tier'], unique=False)
    op.create_index('uq_suggestions_company_fingerprint_open', 'suggestions', ['company_id', 'fingerprint'], unique=True, postgresql_where=sa.text("status IN ('pending', 'snoozed')"))
    op.create_table('team_members',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('team_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('added_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('team_id', 'user_id', name='uq_team_members_team_user')
    )
    op.create_index(op.f('ix_team_members_team_id'), 'team_members', ['team_id'], unique=False)
    op.create_index(op.f('ix_team_members_user_id'), 'team_members', ['user_id'], unique=False)
    op.create_table('user_invitations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('token_sha256', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('created_by', sa.String(length=254), nullable=False),
    sa.Column('used_at', sa.DateTime(), nullable=True),
    sa.Column('cancelled_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('token_sha256')
    )
    op.create_index(op.f('ix_user_invitations_user_id'), 'user_invitations', ['user_id'], unique=False)
    op.create_table('user_recovery_codes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('code_index', sa.String(length=4), nullable=False),
    sa.Column('code_hash', sa.String(length=300), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('used_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', 'code_index', name='uq_user_recovery_codes_user_index')
    )
    op.create_table('access_decisions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('review_id', sa.Integer(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('reviewer_id', sa.Integer(), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=False),
    sa.Column('purpose', sa.String(length=500), nullable=False),
    sa.Column('outcome', sa.String(length=10), nullable=False),
    sa.Column('reason', sa.String(length=500), nullable=False),
    sa.Column('reviewed_at', sa.DateTime(), nullable=False),
    sa.Column('next_review', sa.Date(), nullable=False),
    sa.Column('permissions', sa.JSON(), nullable=False),
    sa.CheckConstraint("outcome IN ('retain', 'change', 'remove')", name='ck_access_decision_outcome'),
    sa.CheckConstraint('length(trim(reason)) > 0', name='ck_access_decision_reason'),
    sa.ForeignKeyConstraint(['review_id'], ['access_reviews.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('review_id', 'revision', name='uq_access_decision_revision')
    )
    op.create_table('api_tokens',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('token_sha256', sa.String(length=64), nullable=False),
    sa.Column('created_by', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('last_used_at', sa.DateTime(), nullable=True),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('scopes', sa.JSON(), server_default=sa.text("""'["read"]'::json"""), nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('expiry_recorded_at', sa.DateTime(), nullable=True),
    sa.Column('service_account_id', sa.Integer(), nullable=True),
    sa.Column('issued_by', sa.Integer(), nullable=True),
    sa.Column('warned_days', sa.Integer(), nullable=True),
    sa.CheckConstraint('(created_by IS NULL) <> (service_account_id IS NULL)', name='ck_api_tokens_one_owner'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['issued_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['service_account_id'], ['service_accounts.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_api_tokens_created_by'), 'api_tokens', ['created_by'], unique=False)
    op.create_index(op.f('ix_api_tokens_service_account_id'), 'api_tokens', ['service_account_id'], unique=False)
    op.create_index(op.f('ix_api_tokens_token_sha256'), 'api_tokens', ['token_sha256'], unique=True)
    op.create_table('asset_checkouts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('recipient_email', sa.String(length=254), nullable=False),
    sa.Column('recipient_name', sa.String(length=200), nullable=False),
    sa.Column('checked_out_at', sa.DateTime(), nullable=False),
    sa.Column('checked_out_by', sa.String(length=254), nullable=False),
    sa.Column('notes', sa.String(length=1000), nullable=False),
    sa.Column('acceptance_required', sa.Boolean(), nullable=False),
    sa.Column('accepted_at', sa.DateTime(), nullable=True),
    sa.Column('accepted_via', sa.String(length=20), nullable=True),
    sa.Column('terms_id', sa.Integer(), nullable=True),
    sa.Column('returned_at', sa.DateTime(), nullable=True),
    sa.Column('returned_by', sa.String(length=254), nullable=True),
    sa.Column('return_notes', sa.String(length=1000), nullable=False),
    sa.Column('expected_return_date', sa.Date(), nullable=True),
    sa.Column('reminder_sent_at', sa.DateTime(), nullable=True),
    sa.Column('overdue_notified_at', sa.DateTime(), nullable=True),
    sa.Column('return_condition', sa.String(length=20), nullable=True),
    sa.CheckConstraint("return_condition IS NULL OR return_condition IN ('good', 'damaged', 'missing_parts', 'not_working')", name='ck_asset_checkouts_return_condition'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['terms_id'], ['checkout_terms.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_asset_checkouts_asset_id'), 'asset_checkouts', ['asset_id'], unique=False)
    op.create_index(op.f('ix_asset_checkouts_expected_return_date'), 'asset_checkouts', ['expected_return_date'], unique=False)
    op.create_index(op.f('ix_asset_checkouts_user_id'), 'asset_checkouts', ['user_id'], unique=False)
    op.create_index('uq_asset_checkouts_open', 'asset_checkouts', ['asset_id'], unique=True, postgresql_where=sa.text('returned_at IS NULL'))
    op.create_table('asset_confirmations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('confirmed_at', sa.DateTime(), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('team_id', sa.Integer(), nullable=True),
    sa.Column('actor', sa.String(length=254), nullable=False),
    sa.Column('tool', sa.String(length=20), nullable=True),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_asset_confirmations_asset_at', 'asset_confirmations', ['asset_id', 'confirmed_at'], unique=False)
    op.create_index(op.f('ix_asset_confirmations_team_id'), 'asset_confirmations', ['team_id'], unique=False)
    op.create_index(op.f('ix_asset_confirmations_user_id'), 'asset_confirmations', ['user_id'], unique=False)
    op.create_table('asset_daily_facts',
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('backfilled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('lifecycle_stage', sa.String(length=20), nullable=True),
    sa.Column('active', sa.Boolean(), nullable=True),
    sa.Column('missing_defender', sa.Boolean(), nullable=True),
    sa.Column('missing_intune', sa.Boolean(), nullable=True),
    sa.Column('critical', sa.Integer(), nullable=True),
    sa.Column('high', sa.Integer(), nullable=True),
    sa.Column('medium', sa.Integer(), nullable=True),
    sa.Column('low', sa.Integer(), nullable=True),
    sa.Column('eos', sa.Integer(), nullable=True),
    sa.Column('warranty_ending', sa.Boolean(), nullable=True),
    sa.Column('confirmation_missed', sa.Boolean(), nullable=True),
    sa.Column('seen_mask', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('day', 'asset_id')
    )
    op.create_index('ix_asset_daily_facts_asset_day', 'asset_daily_facts', ['asset_id', 'day'], unique=False)
    op.create_table('asset_links',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('from_asset_id', sa.Integer(), nullable=False),
    sa.Column('to_asset_id', sa.Integer(), nullable=False),
    sa.Column('relation', sa.String(length=30), nullable=False),
    sa.Column('made_by', sa.String(length=20), nullable=True),
    sa.CheckConstraint('from_asset_id <> to_asset_id', name='ck_asset_links_not_self'),
    sa.ForeignKeyConstraint(['from_asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['to_asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('from_asset_id', 'to_asset_id', 'relation')
    )
    op.create_index(op.f('ix_asset_links_from_asset_id'), 'asset_links', ['from_asset_id'], unique=False)
    op.create_index(op.f('ix_asset_links_made_by'), 'asset_links', ['made_by'], unique=False)
    op.create_index(op.f('ix_asset_links_to_asset_id'), 'asset_links', ['to_asset_id'], unique=False)
    op.create_table('asset_moves',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('from_location_id', sa.Integer(), nullable=True),
    sa.Column('to_location_id', sa.Integer(), nullable=True),
    sa.Column('from_location_name', sa.String(length=200), server_default='', nullable=False),
    sa.Column('to_location_name', sa.String(length=200), server_default='', nullable=False),
    sa.Column('from_user_id', sa.Integer(), nullable=True),
    sa.Column('to_user_id', sa.Integer(), nullable=True),
    sa.Column('from_user_name', sa.String(length=200), server_default='', nullable=False),
    sa.Column('to_user_name', sa.String(length=200), server_default='', nullable=False),
    sa.Column('reason', sa.String(length=300), server_default='', nullable=False),
    sa.Column('moved_on', sa.Date(), nullable=False),
    sa.Column('status', sa.String(length=12), server_default='done', nullable=False),
    sa.Column('stage_before', sa.String(length=20), nullable=True),
    sa.Column('moved_by', sa.String(length=254), nullable=False),
    sa.Column('received_by', sa.String(length=254), nullable=True),
    sa.Column('received_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("status IN ('in_transit', 'received', 'done')", name='ck_asset_moves_status'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['from_location_id'], ['locations.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['from_user_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['to_location_id'], ['locations.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['to_user_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_asset_moves_asset_id'), 'asset_moves', ['asset_id'], unique=False)
    op.create_index(op.f('ix_asset_moves_to_location_id'), 'asset_moves', ['to_location_id'], unique=False)
    op.create_index('uq_asset_moves_open', 'asset_moves', ['asset_id'], unique=True, postgresql_where=sa.text("status = 'in_transit'"))
    op.create_table('asset_repairs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('fault', sa.Text(), server_default='', nullable=False),
    sa.Column('repaired_by', sa.String(length=200), server_default='', nullable=False),
    sa.Column('supplier_id', sa.Integer(), nullable=True),
    sa.Column('rma_reference', sa.String(length=120), nullable=True),
    sa.Column('sent_on', sa.Date(), nullable=True),
    sa.Column('returned_on', sa.Date(), nullable=True),
    sa.Column('cost', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('currency', sa.String(length=3), server_default='GBP', nullable=False),
    sa.Column('warranty_claim', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('outcome', sa.String(length=15), nullable=True),
    sa.Column('data_check', sa.String(length=15), nullable=True),
    sa.Column('data_checked_by', sa.String(length=254), nullable=True),
    sa.Column('data_checked_at', sa.DateTime(), nullable=True),
    sa.Column('notes', sa.Text(), server_default='', nullable=False),
    sa.Column('opened_by', sa.String(length=254), nullable=False),
    sa.Column('opened_at', sa.DateTime(), nullable=False),
    sa.Column('closed_by', sa.String(length=254), nullable=True),
    sa.Column('closed_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint("data_check IS NULL OR data_check IN ('wiped', 'encrypted', 'removed', 'not_needed')", name='ck_asset_repairs_data_check'),
    sa.CheckConstraint("outcome IS NULL OR outcome IN ('repaired', 'replaced', 'unrepairable')", name='ck_asset_repairs_outcome'),
    sa.CheckConstraint('(closed_at IS NULL) = (outcome IS NULL)', name='ck_asset_repairs_closed_outcome'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['supplier_id'], ['suppliers.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_asset_repairs_asset_id'), 'asset_repairs', ['asset_id'], unique=False)
    op.create_index(op.f('ix_asset_repairs_supplier_id'), 'asset_repairs', ['supplier_id'], unique=False)
    op.create_index('uq_asset_repairs_open', 'asset_repairs', ['asset_id'], unique=True, postgresql_where=sa.text('closed_at IS NULL'))
    op.create_table('asset_stage_changes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('from_stage', sa.String(length=20), nullable=True),
    sa.Column('to_stage', sa.String(length=20), nullable=False),
    sa.Column('reason', sa.String(length=300), server_default='', nullable=False),
    sa.Column('changed_at', sa.DateTime(), nullable=False),
    sa.Column('changed_by', sa.String(length=254), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_asset_stage_changes_asset_at', 'asset_stage_changes', ['asset_id', 'changed_at'], unique=False)
    op.create_table('asset_tags',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('tag_id', sa.Integer(), nullable=False),
    sa.Column('rule_id', sa.Integer(), nullable=True),
    sa.Column('added_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['rule_id'], ['tag_rules.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tag_id'], ['tags.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_asset_tags_asset_id'), 'asset_tags', ['asset_id'], unique=False)
    op.create_index(op.f('ix_asset_tags_rule_id'), 'asset_tags', ['rule_id'], unique=False)
    op.create_index(op.f('ix_asset_tags_tag_id'), 'asset_tags', ['tag_id'], unique=False)
    op.create_index('uq_asset_tags_hand', 'asset_tags', ['asset_id', 'tag_id'], unique=True, postgresql_where=sa.text('rule_id IS NULL'))
    op.create_index('uq_asset_tags_rule', 'asset_tags', ['asset_id', 'tag_id', 'rule_id'], unique=True, postgresql_where=sa.text('rule_id IS NOT NULL'))
    op.create_table('business_application_assets',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('application_id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['application_id'], ['business_applications.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('application_id', 'asset_id', name='uq_business_application_assets')
    )
    op.create_index(op.f('ix_business_application_assets_application_id'), 'business_application_assets', ['application_id'], unique=False)
    op.create_index(op.f('ix_business_application_assets_asset_id'), 'business_application_assets', ['asset_id'], unique=False)
    op.create_table('business_application_contracts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('application_id', sa.Integer(), nullable=False),
    sa.Column('contract_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['application_id'], ['business_applications.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['contract_id'], ['contracts.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('application_id', 'contract_id', name='uq_business_application_contracts')
    )
    op.create_index(op.f('ix_business_application_contracts_application_id'), 'business_application_contracts', ['application_id'], unique=False)
    op.create_index(op.f('ix_business_application_contracts_contract_id'), 'business_application_contracts', ['contract_id'], unique=False)
    op.create_table('case_events',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('suggestion_id', sa.Integer(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(), nullable=False),
    sa.Column('actor', sa.Text(), nullable=False),
    sa.Column('action', sa.Text(), nullable=False),
    sa.Column('state', sa.Text(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.Column('ticket', sa.JSON(), nullable=True),
    sa.ForeignKeyConstraint(['suggestion_id'], ['suggestions.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('suggestion_id', 'revision')
    )
    op.create_table('comments',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('person_id', sa.Integer(), nullable=True),
    sa.Column('contract_id', sa.Integer(), nullable=True),
    sa.Column('licence_product_id', sa.Integer(), nullable=True),
    sa.Column('team_id', sa.Integer(), nullable=True),
    sa.Column('author_id', sa.Integer(), nullable=True),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('edited_at', sa.DateTime(), nullable=True),
    sa.Column('deleted_at', sa.DateTime(), nullable=True),
    sa.Column('resolved_at', sa.DateTime(), nullable=True),
    sa.Column('pinned', sa.Boolean(), nullable=False),
    sa.CheckConstraint('(asset_id IS NOT NULL)::int + (person_id IS NOT NULL)::int + (contract_id IS NOT NULL)::int + (licence_product_id IS NOT NULL)::int + (team_id IS NOT NULL)::int = 1', name='ck_comments_one_record'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['author_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['contract_id'], ['contracts.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['licence_product_id'], ['licence_products.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['person_id'], ['users.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_comments_asset_id'), 'comments', ['asset_id'], unique=False)
    op.create_index(op.f('ix_comments_contract_id'), 'comments', ['contract_id'], unique=False)
    op.create_index(op.f('ix_comments_licence_product_id'), 'comments', ['licence_product_id'], unique=False)
    op.create_index(op.f('ix_comments_person_id'), 'comments', ['person_id'], unique=False)
    op.create_index(op.f('ix_comments_team_id'), 'comments', ['team_id'], unique=False)
    op.create_table('contract_assets',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('contract_id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['contract_id'], ['contracts.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('contract_id', 'asset_id')
    )
    op.create_index(op.f('ix_contract_assets_asset_id'), 'contract_assets', ['asset_id'], unique=False)
    op.create_index(op.f('ix_contract_assets_contract_id'), 'contract_assets', ['contract_id'], unique=False)
    op.create_table('coverage_alert_exclusions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('tool', sa.String(length=20), nullable=False),
    sa.Column('review_on', sa.Date(), nullable=True),
    sa.Column('reason', sa.String(length=300), nullable=False),
    sa.Column('created_by', sa.String(length=254), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("tool IN ('defender', 'intune', 'tenable', 'snow', 'vcenter', 'configmgr', 'azure')", name='ck_coverage_alert_exclusions_tool'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('asset_id', 'tool', name='uq_coverage_alert_exclusions_asset_tool')
    )
    op.create_table('coverage_gaps',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('alert_id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('seen_kind', sa.String(length=20), nullable=False),
    sa.Column('missing_kind', sa.String(length=20), nullable=False),
    sa.Column('found_at', sa.DateTime(), nullable=False),
    sa.Column('alerted_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['alert_id'], ['coverage_alerts.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('alert_id', 'asset_id', 'seen_kind', 'missing_kind', name='uq_coverage_gaps_alert_asset_pair')
    )
    op.create_index(op.f('ix_coverage_gaps_alert_id'), 'coverage_gaps', ['alert_id'], unique=False)
    op.create_index(op.f('ix_coverage_gaps_asset_id'), 'coverage_gaps', ['asset_id'], unique=False)
    op.create_table('device_security',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('synced_at', sa.DateTime(), nullable=False),
    sa.Column('critical', sa.Integer(), nullable=True),
    sa.Column('high', sa.Integer(), nullable=True),
    sa.Column('medium', sa.Integer(), nullable=True),
    sa.Column('low', sa.Integer(), nullable=True),
    sa.Column('eos', sa.Integer(), nullable=True),
    sa.Column('eos_upcoming', sa.Integer(), nullable=True),
    sa.Column('weaknesses', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('asset_id', 'source', name='uq_device_security_asset_source')
    )
    op.create_index(op.f('ix_device_security_asset_id'), 'device_security', ['asset_id'], unique=False)
    op.create_table('device_security_history',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('synced_at', sa.DateTime(), nullable=False),
    sa.Column('critical', sa.Integer(), nullable=True),
    sa.Column('high', sa.Integer(), nullable=True),
    sa.Column('medium', sa.Integer(), nullable=True),
    sa.Column('low', sa.Integer(), nullable=True),
    sa.Column('eos', sa.Integer(), nullable=True),
    sa.Column('eos_upcoming', sa.Integer(), nullable=True),
    sa.Column('weaknesses', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_device_security_history_asset_at', 'device_security_history', ['asset_id', 'synced_at'], unique=False)
    op.create_index(op.f('ix_device_security_history_synced_at'), 'device_security_history', ['synced_at'], unique=False)
    op.create_table('device_software_posture',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('source_system', sa.String(length=20), nullable=False),
    sa.Column('external_id', sa.String(length=200), nullable=True),
    sa.Column('external_url', sa.String(length=500), nullable=True),
    sa.Column('installed_app_count', sa.Integer(), nullable=True),
    sa.Column('eos_software_count', sa.Integer(), nullable=True),
    sa.Column('unapproved_software_count', sa.Integer(), nullable=True),
    sa.Column('top_risky_software', sa.JSON(), nullable=True),
    sa.Column('source_links', sa.JSON(), nullable=True),
    sa.Column('sync_status', sa.String(length=20), server_default='active', nullable=False),
    sa.Column('last_synced_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'asset_id', 'source_system', name='uq_device_software_posture_asset_source')
    )
    op.create_index(op.f('ix_device_software_posture_asset_id'), 'device_software_posture', ['asset_id'], unique=False)
    op.create_index(op.f('ix_device_software_posture_company_id'), 'device_software_posture', ['company_id'], unique=False)
    op.create_index('ix_device_software_posture_company_source_external', 'device_software_posture', ['company_id', 'source_system', 'external_id'], unique=False)
    op.create_table('device_software_posture_history',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('source_system', sa.String(length=20), nullable=False),
    sa.Column('last_synced_at', sa.DateTime(), nullable=False),
    sa.Column('installed_app_count', sa.Integer(), nullable=True),
    sa.Column('eos_software_count', sa.Integer(), nullable=True),
    sa.Column('unapproved_software_count', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_device_software_posture_history_asset_at', 'device_software_posture_history', ['asset_id', 'last_synced_at'], unique=False)
    op.create_index(op.f('ix_device_software_posture_history_company_id'), 'device_software_posture_history', ['company_id'], unique=False)
    op.create_index(op.f('ix_device_software_posture_history_last_synced_at'), 'device_software_posture_history', ['last_synced_at'], unique=False)
    op.create_table('directory_apps',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.String(length=36), nullable=False),
    sa.Column('object_id', sa.String(length=36), nullable=False),
    sa.Column('kind', sa.String(length=10), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('app_id', sa.String(length=36), nullable=False),
    sa.Column('display_name', sa.String(length=300), nullable=False),
    sa.Column('publisher', sa.String(length=200), nullable=False),
    sa.Column('account_enabled', sa.Boolean(), nullable=False),
    sa.Column('owner_object_ids', sa.JSON(), nullable=False),
    sa.Column('assigned_users', sa.Integer(), nullable=False),
    sa.Column('assigned_groups', sa.Integer(), nullable=False),
    sa.Column('assigned_apps', sa.Integer(), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(), nullable=False),
    sa.Column('gone_at', sa.DateTime(), nullable=True),
    sa.Column('owner_tenant_id', sa.String(length=36), server_default='', nullable=False),
    sa.Column('assignments_known', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.CheckConstraint("kind IN ('app', 'agent')", name='ck_directory_apps_kind'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('asset_id'),
    sa.UniqueConstraint('tenant_id', 'object_id', name='uq_directory_apps_tenant_object')
    )
    op.create_table('disposal_evidence_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('batch_id', sa.Integer(), nullable=True),
    sa.Column('kind', sa.String(length=30), nullable=False),
    sa.Column('reference', sa.String(length=300), nullable=False),
    sa.Column('url', sa.String(length=500), nullable=True),
    sa.Column('added_by', sa.String(length=254), nullable=False),
    sa.Column('added_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("kind IN ('certificate', 'waste_transfer_note', 'sanitisation_report', 'photo', 'other')", name='ck_disposal_evidence_items_kind'),
    sa.CheckConstraint("url IS NULL OR url LIKE 'https://%%'", name='ck_disposal_evidence_items_url'),
    sa.CheckConstraint('(asset_id IS NOT NULL)::int + (batch_id IS NOT NULL)::int = 1', name='ck_disposal_evidence_items_one_owner'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['batch_id'], ['disposal_batches.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_disposal_evidence_items_asset_id'), 'disposal_evidence_items', ['asset_id'], unique=False)
    op.create_index(op.f('ix_disposal_evidence_items_batch_id'), 'disposal_evidence_items', ['batch_id'], unique=False)
    op.create_table('feature_request_supporters',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('report_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('added_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['report_id'], ['problem_reports.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('report_id', 'user_id', name='uq_feature_request_supporters_report_user')
    )
    op.create_index(op.f('ix_feature_request_supporters_report_id'), 'feature_request_supporters', ['report_id'], unique=False)
    op.create_index(op.f('ix_feature_request_supporters_user_id'), 'feature_request_supporters', ['user_id'], unique=False)
    op.create_table('integrations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=100), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('settings', sa.JSON(), nullable=True),
    sa.Column('secrets_encrypted', sa.Text(), nullable=True),
    sa.Column('last_run_at', sa.DateTime(), nullable=True),
    sa.Column('last_status', sa.String(length=20), nullable=True),
    sa.Column('collector_id', sa.Integer(), nullable=True),
    sa.Column('collector_secrets', sa.Text(), nullable=True),
    sa.Column('sync_requested_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['collector_id'], ['collectors.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name_key')
    )
    op.create_index(op.f('ix_integrations_collector_id'), 'integrations', ['collector_id'], unique=False)
    op.create_index(op.f('ix_integrations_company_id'), 'integrations', ['company_id'], unique=False)
    op.create_index(op.f('ix_integrations_kind'), 'integrations', ['kind'], unique=False)
    op.create_table('mailboxes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.String(length=36), nullable=False),
    sa.Column('object_id', sa.String(length=36), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('person_id', sa.Integer(), nullable=True),
    sa.Column('display_name', sa.String(length=300), nullable=False),
    sa.Column('user_principal_name', sa.String(length=320), nullable=False),
    sa.Column('primary_smtp', sa.String(length=320), nullable=False),
    sa.Column('kind', sa.String(length=12), nullable=False),
    sa.Column('recipient_type', sa.String(length=80), nullable=False),
    sa.Column('created_in_source', sa.Date(), nullable=True),
    sa.Column('last_activity_on', sa.Date(), nullable=True),
    sa.Column('item_count', sa.BigInteger(), nullable=True),
    sa.Column('storage_bytes', sa.BigInteger(), nullable=True),
    sa.Column('warning_quota_bytes', sa.BigInteger(), nullable=True),
    sa.Column('send_quota_bytes', sa.BigInteger(), nullable=True),
    sa.Column('send_receive_quota_bytes', sa.BigInteger(), nullable=True),
    sa.Column('has_archive', sa.Boolean(), nullable=True),
    sa.Column('usage_on', sa.Date(), nullable=True),
    sa.Column('full_access', sa.JSON(), nullable=False),
    sa.Column('send_as', sa.JSON(), nullable=False),
    sa.Column('send_on_behalf', sa.JSON(), nullable=False),
    sa.Column('permissions_read_at', sa.DateTime(), nullable=True),
    sa.Column('send_on_behalf_read_at', sa.DateTime(), nullable=True),
    sa.Column('first_seen_at', sa.DateTime(), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(), nullable=False),
    sa.Column('gone_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint("kind IN ('user', 'shared', 'room', 'equipment', 'other')", name='ck_mailboxes_kind'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['person_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('asset_id'),
    sa.UniqueConstraint('tenant_id', 'object_id', name='uq_mailboxes_tenant_object')
    )
    op.create_table('observed_connections',
    sa.Column('legacy_review', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), server_default=sa.text('first_company_id()'), nullable=False),
    sa.Column('source_asset_id', sa.Integer(), nullable=False),
    sa.Column('target_asset_id', sa.Integer(), nullable=False),
    sa.Column('port', sa.Integer(), nullable=False),
    sa.Column('protocol', sa.String(length=5), server_default='tcp', nullable=False),
    sa.Column('process_name', sa.String(length=200), server_default='', nullable=False),
    sa.Column('origin', sa.String(length=20), nullable=False),
    sa.Column('first_seen', sa.Date(), nullable=False),
    sa.Column('last_seen', sa.Date(), nullable=False),
    sa.Column('seen_dates', sa.JSON(), nullable=True),
    sa.Column('days_seen', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('connection_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("origin IN ('defender', 'collector', 'darktrace')", name='ck_observed_connections_origin'),
    sa.CheckConstraint('port BETWEEN 0 AND 65535', name='ck_observed_connections_port'),
    sa.CheckConstraint('source_asset_id <> target_asset_id', name='ck_observed_connections_not_self'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['source_asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['target_asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'source_asset_id', 'target_asset_id', 'port', 'origin', name='uq_observed_connections_edge')
    )
    op.create_index(op.f('ix_observed_connections_company_id'), 'observed_connections', ['company_id'], unique=False)
    op.create_index(op.f('ix_observed_connections_last_seen'), 'observed_connections', ['last_seen'], unique=False)
    op.create_index(op.f('ix_observed_connections_source_asset_id'), 'observed_connections', ['source_asset_id'], unique=False)
    op.create_index(op.f('ix_observed_connections_target_asset_id'), 'observed_connections', ['target_asset_id'], unique=False)
    op.create_table('problem_report_replies',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('report_id', sa.Integer(), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('operator_id', sa.Integer(), nullable=True),
    sa.Column('author_label', sa.String(length=200), nullable=False),
    sa.ForeignKeyConstraint(['operator_id'], ['support_operators.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['report_id'], ['problem_reports.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_problem_report_replies_report_id'), 'problem_report_replies', ['report_id'], unique=False)
    op.create_table('record_follows',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('person_id', sa.Integer(), nullable=True),
    sa.Column('contract_id', sa.Integer(), nullable=True),
    sa.Column('licence_product_id', sa.Integer(), nullable=True),
    sa.Column('team_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('(asset_id IS NOT NULL)::int + (person_id IS NOT NULL)::int + (contract_id IS NOT NULL)::int + (licence_product_id IS NOT NULL)::int + (team_id IS NOT NULL)::int = 1', name='ck_record_follows_one_record'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['contract_id'], ['contracts.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['licence_product_id'], ['licence_products.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['person_id'], ['users.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_record_follows_asset_id'), 'record_follows', ['asset_id'], unique=False)
    op.create_index(op.f('ix_record_follows_contract_id'), 'record_follows', ['contract_id'], unique=False)
    op.create_index(op.f('ix_record_follows_licence_product_id'), 'record_follows', ['licence_product_id'], unique=False)
    op.create_index(op.f('ix_record_follows_person_id'), 'record_follows', ['person_id'], unique=False)
    op.create_index(op.f('ix_record_follows_team_id'), 'record_follows', ['team_id'], unique=False)
    op.create_index(op.f('ix_record_follows_user_id'), 'record_follows', ['user_id'], unique=False)
    op.create_table('relationship_facts',
    sa.Column('evidence_id', sa.Text(), nullable=False),
    sa.Column('run_pk', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('client_id', sa.Integer(), nullable=False),
    sa.Column('server_id', sa.Integer(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('port', sa.Integer(), nullable=False),
    sa.Column('count', sa.Integer(), nullable=False),
    sa.Column('client_basis', sa.Text(), nullable=False),
    sa.Column('server_basis', sa.Text(), nullable=False),
    sa.Column('confidence', sa.Text(), nullable=False),
    sa.Column('observed_at', sa.DateTime(), nullable=False),
    sa.Column('replay_key', sa.Text(), nullable=False),
    sa.Column('staged', sa.Boolean(), nullable=False),
    sa.Column('reset_id', sa.Text(), nullable=True),
    sa.CheckConstraint('client_id <> server_id', name='ck_relationship_facts_0'),
    sa.CheckConstraint('count > 0', name='ck_relationship_facts_2'),
    sa.CheckConstraint('port BETWEEN 1 AND 65535', name='ck_relationship_facts_1'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['run_pk'], ['relationship_runs.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('evidence_id'),
    sa.UniqueConstraint('run_pk', 'day', 'client_id', 'server_id', 'port', name='uq_relationship_facts')
    )
    op.create_index('ix_relationship_facts_0', 'relationship_facts', ['company_id', 'client_id', 'server_id'], unique=False)
    op.create_index('ix_relationship_facts_1', 'relationship_facts', ['company_id', 'reset_id'], unique=False)
    op.create_table('saas_services',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('product', sa.Text(), nullable=False),
    sa.Column('service_key', sa.Text(), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('family', sa.Text(), nullable=False),
    sa.Column('operator_id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Text(), nullable=True),
    sa.Column('workspace_id', sa.Text(), nullable=True),
    sa.Column('contract_id', sa.Integer(), nullable=True),
    sa.Column('audit_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['audit_id'], ['audit_events.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['contract_id'], ['contracts.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['operator_id'], ['suppliers.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'product', name='uq_saas_services')
    )
    op.create_table('service_request_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('request_id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('person_id', sa.Integer(), nullable=True),
    sa.Column('contract_id', sa.Integer(), nullable=True),
    sa.Column('licence_product_id', sa.Integer(), nullable=True),
    sa.Column('team_id', sa.Integer(), nullable=True),
    sa.Column('outcome', sa.String(length=10), nullable=False),
    sa.Column('checked_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint("outcome IN ('open', 'confirmed', 'present')", name='ck_service_request_items_outcome'),
    sa.CheckConstraint('(asset_id IS NOT NULL)::int + (person_id IS NOT NULL)::int + (contract_id IS NOT NULL)::int + (licence_product_id IS NOT NULL)::int + (team_id IS NOT NULL)::int = 1', name='ck_service_request_items_one_record'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['contract_id'], ['contracts.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['licence_product_id'], ['licence_products.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['person_id'], ['users.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['request_id'], ['service_requests.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_service_request_items_asset_id'), 'service_request_items', ['asset_id'], unique=False)
    op.create_index(op.f('ix_service_request_items_contract_id'), 'service_request_items', ['contract_id'], unique=False)
    op.create_index(op.f('ix_service_request_items_licence_product_id'), 'service_request_items', ['licence_product_id'], unique=False)
    op.create_index(op.f('ix_service_request_items_person_id'), 'service_request_items', ['person_id'], unique=False)
    op.create_index(op.f('ix_service_request_items_request_id'), 'service_request_items', ['request_id'], unique=False)
    op.create_index(op.f('ix_service_request_items_team_id'), 'service_request_items', ['team_id'], unique=False)
    op.create_table('service_request_mails',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('request_id', sa.Integer(), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('recipient', sa.String(length=254), nullable=False),
    sa.Column('subject', sa.String(length=200), nullable=False),
    sa.Column('record_ids', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('error', sa.String(length=300), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('attempted_at', sa.DateTime(), nullable=True),
    sa.Column('sent_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint("status IN ('pending', 'sent', 'failed')", name='ck_service_request_mails_status'),
    sa.ForeignKeyConstraint(['request_id'], ['service_requests.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('request_id', 'position', name='uq_service_request_mails_position')
    )
    op.create_index(op.f('ix_service_request_mails_request_id'), 'service_request_mails', ['request_id'], unique=False)
    op.create_table('sharepoint_sites',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.String(length=36), nullable=False),
    sa.Column('site_id', sa.String(length=300), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('display_name', sa.String(length=300), nullable=False),
    sa.Column('web_url', sa.String(length=1000), nullable=False),
    sa.Column('group_id', sa.String(length=36), nullable=True),
    sa.Column('group_name', sa.String(length=300), nullable=False),
    sa.Column('owner_object_ids', sa.JSON(), nullable=False),
    sa.Column('owners_known', sa.Boolean(), nullable=False),
    sa.Column('created_in_source', sa.DateTime(), nullable=True),
    sa.Column('modified_in_source', sa.DateTime(), nullable=True),
    sa.Column('first_seen_at', sa.DateTime(), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(), nullable=False),
    sa.Column('gone_at', sa.DateTime(), nullable=True),
    sa.Column('members_known', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('asset_id'),
    sa.UniqueConstraint('tenant_id', 'site_id', name='uq_sharepoint_sites_tenant_site')
    )
    op.create_table('software_application_links',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('product', sa.Text(), nullable=False),
    sa.Column('application_id', sa.Integer(), nullable=False),
    sa.Column('audit_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['application_id'], ['business_applications.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['audit_id'], ['audit_events.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'product', 'application_id', name='uq_software_app_link')
    )
    op.create_index(op.f('ix_software_application_links_application_id'), 'software_application_links', ['application_id'], unique=False)
    op.create_table('software_requests',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('fs_ticket', sa.String(length=40), nullable=True),
    sa.Column('fs_url', sa.String(length=500), nullable=True),
    sa.Column('application_name', sa.String(length=300), nullable=False),
    sa.Column('application_type', sa.String(length=30), nullable=True),
    sa.Column('version_required', sa.String(length=100), nullable=True),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('purpose', sa.Text(), nullable=True),
    sa.Column('requester_email', sa.String(length=254), nullable=True),
    sa.Column('application_owner', sa.String(length=200), nullable=True),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.Column('deployment', sa.Text(), nullable=True),
    sa.Column('cost', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('needed_by', sa.Date(), nullable=True),
    sa.Column('contract_term', sa.String(length=100), nullable=True),
    sa.Column('supplier_id', sa.Integer(), nullable=True),
    sa.Column('company_is_supplier', sa.String(length=10), nullable=True),
    sa.Column('data_types_processed', sa.String(length=300), nullable=True),
    sa.Column('data_types_collected', sa.JSON(), nullable=True),
    sa.Column('contains_personal_data', sa.String(length=10), nullable=True),
    sa.Column('data_storage', sa.String(length=200), nullable=True),
    sa.Column('data_location', sa.String(length=200), nullable=True),
    sa.Column('retained_for_contract', sa.String(length=10), nullable=True),
    sa.Column('data_retention', sa.String(length=300), nullable=True),
    sa.Column('ai_used', sa.String(length=10), nullable=True),
    sa.Column('dpia_required', sa.String(length=10), nullable=True),
    sa.Column('grc_reference', sa.String(length=120), nullable=True),
    sa.Column('decision', sa.String(length=30), nullable=False),
    sa.Column('decision_date', sa.Date(), nullable=True),
    sa.Column('decided_by', sa.String(length=200), nullable=True),
    sa.Column('conditions', sa.Text(), nullable=True),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('created_by', sa.String(length=254), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['supplier_id'], ['suppliers.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('fs_ticket')
    )
    op.create_index(op.f('ix_software_requests_application_name'), 'software_requests', ['application_name'], unique=False)
    op.create_index(op.f('ix_software_requests_asset_id'), 'software_requests', ['asset_id'], unique=False)
    op.create_index(op.f('ix_software_requests_decision'), 'software_requests', ['decision'], unique=False)
    op.create_index(op.f('ix_software_requests_owner_id'), 'software_requests', ['owner_id'], unique=False)
    op.create_index(op.f('ix_software_requests_supplier_id'), 'software_requests', ['supplier_id'], unique=False)
    op.create_table('stock_take_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('stock_take_id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('asset_tag', sa.String(length=40), nullable=False),
    sa.Column('seen_at', sa.DateTime(), nullable=False),
    sa.Column('seen_by', sa.String(length=254), nullable=False),
    sa.Column('how', sa.String(length=8), nullable=False),
    sa.CheckConstraint("how IN ('scan', 'typed')", name='ck_stock_take_items_how'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['stock_take_id'], ['stock_takes.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('stock_take_id', 'asset_id', name='uq_stock_take_items_asset')
    )
    op.create_index(op.f('ix_stock_take_items_asset_id'), 'stock_take_items', ['asset_id'], unique=False)
    op.create_index(op.f('ix_stock_take_items_stock_take_id'), 'stock_take_items', ['stock_take_id'], unique=False)
    op.create_table('stock_take_results',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('stock_take_id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('outcome', sa.String(length=12), nullable=False),
    sa.Column('asset_tag', sa.String(length=40), nullable=False),
    sa.Column('asset_name', sa.String(length=300), nullable=False),
    sa.Column('location_name', sa.String(length=200), nullable=False),
    sa.Column('seen_at', sa.DateTime(), nullable=True),
    sa.Column('seen_by', sa.String(length=254), nullable=False),
    sa.Column('how', sa.String(length=8), nullable=False),
    sa.CheckConstraint("outcome IN ('found', 'wrong_place', 'missing', 'removed')", name='ck_stock_take_results_outcome'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['stock_take_id'], ['stock_takes.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('stock_take_id', 'asset_id', name='uq_stock_take_results_asset')
    )
    op.create_index(op.f('ix_stock_take_results_asset_id'), 'stock_take_results', ['asset_id'], unique=False)
    op.create_index(op.f('ix_stock_take_results_stock_take_id'), 'stock_take_results', ['stock_take_id'], unique=False)
    op.create_table('suggestion_dismissals',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('check_key', sa.String(length=30), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('licence_product_id', sa.Integer(), nullable=True),
    sa.Column('subject_key', sa.String(length=120), nullable=True),
    sa.Column('fingerprint', sa.String(length=200), nullable=False),
    sa.Column('until', sa.Date(), nullable=True),
    sa.Column('reason', sa.String(length=300), nullable=False),
    sa.Column('dismissed_by', sa.String(length=254), nullable=False),
    sa.Column('dismissed_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('(asset_id IS NOT NULL)::int + (licence_product_id IS NOT NULL)::int + (subject_key IS NOT NULL)::int = 1', name='ck_suggestion_dismissals_one_record'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['licence_product_id'], ['licence_products.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_suggestion_dismissals_asset_id'), 'suggestion_dismissals', ['asset_id'], unique=False)
    op.create_index(op.f('ix_suggestion_dismissals_licence_product_id'), 'suggestion_dismissals', ['licence_product_id'], unique=False)
    op.create_index(op.f('ix_suggestion_dismissals_subject_key'), 'suggestion_dismissals', ['subject_key'], unique=False)
    op.create_table('warranty_lookups',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('maker', sa.String(length=20), nullable=False),
    sa.Column('status', sa.String(length=12), nullable=False),
    sa.Column('checked_at', sa.DateTime(), nullable=False),
    sa.Column('warranty_start', sa.Date(), nullable=True),
    sa.Column('warranty_end', sa.Date(), nullable=True),
    sa.Column('cover', sa.JSON(), nullable=False),
    sa.Column('applied', sa.Boolean(), nullable=False),
    sa.Column('note', sa.String(length=300), nullable=False),
    sa.CheckConstraint("status IN ('found', 'not_found', 'ambiguous', 'error')", name='ck_warranty_lookups_status'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('asset_id')
    )
    op.create_table('comment_mentions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('comment_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['comment_id'], ['comments.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('comment_id', 'user_id', name='uq_comment_mentions')
    )
    op.create_index(op.f('ix_comment_mentions_comment_id'), 'comment_mentions', ['comment_id'], unique=False)
    op.create_index(op.f('ix_comment_mentions_user_id'), 'comment_mentions', ['user_id'], unique=False)
    op.create_table('directory_app_assignments',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('directory_app_id', sa.Integer(), nullable=False),
    sa.Column('principal_object_id', sa.String(length=36), nullable=False),
    sa.ForeignKeyConstraint(['directory_app_id'], ['directory_apps.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('directory_app_id', 'principal_object_id', name='uq_directory_app_assignments_app_principal')
    )
    op.create_index(op.f('ix_directory_app_assignments_directory_app_id'), 'directory_app_assignments', ['directory_app_id'], unique=False)
    op.create_index(op.f('ix_directory_app_assignments_principal_object_id'), 'directory_app_assignments', ['principal_object_id'], unique=False)
    op.create_table('directory_app_permissions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('directory_app_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=12), nullable=False),
    sa.Column('resource', sa.String(length=200), nullable=False),
    sa.Column('permission', sa.String(length=200), nullable=False),
    sa.Column('consent', sa.String(length=10), nullable=False),
    sa.Column('user_count', sa.Integer(), nullable=False),
    sa.CheckConstraint("consent IN ('admin', 'user')", name='ck_directory_app_permissions_consent'),
    sa.CheckConstraint("kind IN ('application', 'delegated')", name='ck_directory_app_permissions_kind'),
    sa.ForeignKeyConstraint(['directory_app_id'], ['directory_apps.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_directory_app_permissions_directory_app_id'), 'directory_app_permissions', ['directory_app_id'], unique=False)
    op.create_table('freshservice_references',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('integration_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('external_id', sa.Text(), nullable=False),
    sa.Column('local_id', sa.Integer(), nullable=False),
    sa.Column('detail', sa.JSON(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("kind IN ('asset','mapping','ticket','request')", name='ck_freshservice_reference_kind'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['integration_id'], ['integrations.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'integration_id', 'kind', 'external_id'),
    sa.UniqueConstraint('company_id', 'integration_id', 'kind', 'local_id')
    )
    op.create_table('integration_runs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('integration_id', sa.Integer(), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('fetched', sa.Integer(), nullable=False),
    sa.Column('created', sa.Integer(), nullable=False),
    sa.Column('updated', sa.Integer(), nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['integration_id'], ['integrations.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_integration_runs_integration_id'), 'integration_runs', ['integration_id'], unique=False)
    op.create_table('notifications',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=30), nullable=False),
    sa.Column('event', sa.String(length=40), nullable=False),
    sa.Column('actor_id', sa.Integer(), nullable=True),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('person_id', sa.Integer(), nullable=True),
    sa.Column('contract_id', sa.Integer(), nullable=True),
    sa.Column('licence_product_id', sa.Integer(), nullable=True),
    sa.Column('team_id', sa.Integer(), nullable=True),
    sa.Column('comment_id', sa.Integer(), nullable=True),
    sa.Column('request_id', sa.Integer(), nullable=True),
    sa.Column('digest', sa.Boolean(), nullable=False),
    sa.Column('release_version', sa.String(length=20), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('read_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['actor_id'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['comment_id'], ['comments.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['contract_id'], ['contracts.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['licence_product_id'], ['licence_products.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['person_id'], ['users.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['request_id'], ['service_requests.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_notifications_asset_id'), 'notifications', ['asset_id'], unique=False)
    op.create_index(op.f('ix_notifications_contract_id'), 'notifications', ['contract_id'], unique=False)
    op.create_index(op.f('ix_notifications_created_at'), 'notifications', ['created_at'], unique=False)
    op.create_index(op.f('ix_notifications_licence_product_id'), 'notifications', ['licence_product_id'], unique=False)
    op.create_index(op.f('ix_notifications_person_id'), 'notifications', ['person_id'], unique=False)
    op.create_index(op.f('ix_notifications_team_id'), 'notifications', ['team_id'], unique=False)
    op.create_index(op.f('ix_notifications_user_id'), 'notifications', ['user_id'], unique=False)
    op.create_table('sharepoint_site_members',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('sharepoint_site_id', sa.Integer(), nullable=False),
    sa.Column('entra_object_id', sa.String(length=36), nullable=False),
    sa.ForeignKeyConstraint(['sharepoint_site_id'], ['sharepoint_sites.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('sharepoint_site_id', 'entra_object_id', name='uq_sharepoint_site_members_site_object')
    )
    op.create_index(op.f('ix_sharepoint_site_members_entra_object_id'), 'sharepoint_site_members', ['entra_object_id'], unique=False)
    op.create_table('software_activity',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('integration_id', sa.Integer(), nullable=True),
    sa.Column('record_id', sa.Text(), nullable=False),
    sa.Column('delivery', sa.Text(), nullable=False),
    sa.Column('metadata_fields', sa.JSON(), nullable=False),
    sa.Column('imported_at', sa.DateTime(), nullable=False),
    sa.Column('audit_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['audit_id'], ['audit_events.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['integration_id'], ['integrations.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'integration_id', 'record_id', name='uq_software_activity')
    )
    op.create_table('software_evidence_links',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('lookup', sa.Text(), nullable=False),
    sa.Column('product', sa.Text(), nullable=False),
    sa.Column('integration_id', sa.Integer(), nullable=True),
    sa.Column('product_ref', sa.Text(), nullable=True),
    sa.Column('application_id', sa.Text(), nullable=True),
    sa.Column('object_id', sa.Text(), nullable=True),
    sa.Column('sso', sa.Text(), nullable=True),
    sa.Column('delivery', sa.Text(), nullable=False),
    sa.Column('audit_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['audit_id'], ['audit_events.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['integration_id'], ['integrations.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'lookup', name='uq_software_evidence_links')
    )
    op.create_table('software_reviews',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('request_id', sa.Integer(), nullable=False),
    sa.Column('stage', sa.String(length=30), nullable=False),
    sa.Column('outcome', sa.String(length=30), nullable=False),
    sa.Column('reviewer', sa.String(length=200), nullable=True),
    sa.Column('review_date', sa.Date(), nullable=True),
    sa.Column('reference', sa.String(length=200), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['request_id'], ['software_requests.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('request_id', 'stage')
    )
    op.create_index(op.f('ix_software_reviews_request_id'), 'software_reviews', ['request_id'], unique=False)
    op.create_table('software_snapshots',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('integration_id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('run_id', sa.Integer(), nullable=True),
    sa.Column('imported_at', sa.DateTime(), nullable=False),
    sa.Column('complete', sa.Boolean(), nullable=False),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['integration_id'], ['integrations.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_software_snapshots_scope', 'software_snapshots', ['integration_id'], unique=False)
    op.create_table('source_records',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('integration_id', sa.Integer(), nullable=True),
    sa.Column('external_id', sa.String(length=200), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('payload', sa.JSON(), nullable=True),
    sa.Column('last_seen', sa.DateTime(), nullable=True),
    sa.Column('synced_at', sa.DateTime(), nullable=False),
    sa.Column('retired_in_source', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('first_listed_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.Column('matched_on', sa.String(length=20), nullable=True),
    sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['integration_id'], ['integrations.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('integration_id', 'external_id', name='uq_source_records_integration_external')
    )
    op.create_index(op.f('ix_source_records_asset_id'), 'source_records', ['asset_id'], unique=False)
    op.create_index('ix_source_records_asset_source_synced', 'source_records', ['asset_id', 'source', 'synced_at'], unique=False)
    op.create_index(op.f('ix_source_records_integration_id'), 'source_records', ['integration_id'], unique=False)
    op.create_index(op.f('ix_source_records_source'), 'source_records', ['source'], unique=False)
    op.create_table('collector_uploads',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('run_key', sa.String(length=32), nullable=False),
    sa.Column('collector_id', sa.Integer(), nullable=False),
    sa.Column('integration_id', sa.Integer(), nullable=False),
    sa.Column('state', sa.String(length=20), server_default='open', nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('last_page_at', sa.DateTime(), nullable=False),
    sa.Column('pages', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('records', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('run_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['collector_id'], ['collectors.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['integration_id'], ['integrations.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['run_id'], ['integration_runs.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('run_key')
    )
    op.create_index(op.f('ix_collector_uploads_collector_id'), 'collector_uploads', ['collector_id'], unique=False)
    op.create_index(op.f('ix_collector_uploads_integration_id'), 'collector_uploads', ['integration_id'], unique=False)
    op.create_table('software_observations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('integration_id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('device', sa.Text(), nullable=False),
    sa.Column('fingerprint', sa.Text(), nullable=False),
    sa.Column('application_id', sa.Text(), nullable=True),
    sa.Column('publisher', sa.Text(), nullable=True),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('version', sa.Text(), nullable=True),
    sa.Column('edition', sa.Text(), nullable=True),
    sa.Column('platform', sa.Text(), nullable=True),
    sa.Column('first_seen', sa.DateTime(), nullable=True),
    sa.Column('observed_at', sa.DateTime(), nullable=True),
    sa.Column('opened_at', sa.DateTime(), nullable=False),
    sa.Column('imported_at', sa.DateTime(), nullable=False),
    sa.Column('closed_at', sa.DateTime(), nullable=True),
    sa.Column('snapshot_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['integration_id'], ['integrations.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['snapshot_id'], ['software_snapshots.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_software_observations_scope', 'software_observations', ['company_id', 'integration_id', 'device'], unique=False)
    op.create_index('uq_software_observations_current', 'software_observations', ['integration_id', 'fingerprint'], unique=True, postgresql_where=sa.text('closed_at IS NULL'))
    op.create_table('collector_upload_pages',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('upload_id', sa.Integer(), nullable=False),
    sa.Column('page_no', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('sha256', sa.String(length=64), nullable=False),
    sa.Column('items', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['upload_id'], ['collector_uploads.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('upload_id', 'page_no', name='uq_collector_upload_pages_page')
    )
    # ### end Alembic commands ###
    for idx_name, (tbl_name, expr) in SEARCH_INDEXES.items():
        op.execute(f"CREATE INDEX {idx_name} ON {tbl_name} USING gin (({expr}) gin_trgm_ops)")
    op.execute(AUDIT_GUARD_SQL)
    op.execute(
        "CREATE TRIGGER audit_events_append_only BEFORE UPDATE OR DELETE ON audit_events "
        "FOR EACH ROW EXECUTE FUNCTION audit_events_guard()"
    )
    op.execute(AUDIT_TRUNCATE_TRIGGER)
    op.execute(ENTITY_LINKS_FORGET_SQL)
    for tbl_name, kinds in ENTITY_LINK_FORGET_TRIGGERS:
        args = ", ".join(f"'{k}'" for k in kinds)
        op.execute(
            f"CREATE TRIGGER entity_links_forget_{tbl_name} AFTER DELETE ON {tbl_name} "
            f"FOR EACH ROW EXECUTE FUNCTION entity_links_forget({args})"
        )
    op.execute(ENTITY_LINKS_RETYPE_SQL)
    op.execute(
        "CREATE TRIGGER entity_links_retype_assets AFTER UPDATE OF category ON assets "
        "FOR EACH ROW EXECUTE FUNCTION entity_links_retype_asset()"
    )
    seed(op.get_bind())


def downgrade() -> None:
    for tbl_name in (*INTELLIGENCE_TABLES, "alembic_version_ee_intelligence"):
        op.execute(f"DROP TABLE IF EXISTS {tbl_name}")
    op.execute("DROP TRIGGER IF EXISTS entity_links_retype_assets ON assets")
    op.execute("DROP FUNCTION IF EXISTS entity_links_retype_asset()")
    for tbl_name, _kinds in ENTITY_LINK_FORGET_TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS entity_links_forget_{tbl_name} ON {tbl_name}")
    op.execute("DROP FUNCTION IF EXISTS entity_links_forget()")
    op.execute("DROP TRIGGER IF EXISTS audit_events_no_truncate ON audit_events")
    op.execute("DROP TRIGGER IF EXISTS audit_events_append_only ON audit_events")
    op.execute("DROP FUNCTION IF EXISTS audit_events_guard()")
    for idx_name in SEARCH_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {idx_name}")
    # ### commands auto generated by Alembic - please adjust! ###
    op.drop_table('collector_upload_pages')
    op.drop_index('uq_software_observations_current', table_name='software_observations', postgresql_where=sa.text('closed_at IS NULL'))
    op.drop_index('ix_software_observations_scope', table_name='software_observations')
    op.drop_table('software_observations')
    op.drop_index(op.f('ix_collector_uploads_integration_id'), table_name='collector_uploads')
    op.drop_index(op.f('ix_collector_uploads_collector_id'), table_name='collector_uploads')
    op.drop_table('collector_uploads')
    op.drop_index(op.f('ix_source_records_source'), table_name='source_records')
    op.drop_index(op.f('ix_source_records_integration_id'), table_name='source_records')
    op.drop_index('ix_source_records_asset_source_synced', table_name='source_records')
    op.drop_index(op.f('ix_source_records_asset_id'), table_name='source_records')
    op.drop_table('source_records')
    op.drop_index('ix_software_snapshots_scope', table_name='software_snapshots')
    op.drop_table('software_snapshots')
    op.drop_index(op.f('ix_software_reviews_request_id'), table_name='software_reviews')
    op.drop_table('software_reviews')
    op.drop_table('software_evidence_links')
    op.drop_table('software_activity')
    op.drop_index(op.f('ix_sharepoint_site_members_entra_object_id'), table_name='sharepoint_site_members')
    op.drop_table('sharepoint_site_members')
    op.drop_index(op.f('ix_notifications_user_id'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_team_id'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_person_id'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_licence_product_id'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_created_at'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_contract_id'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_asset_id'), table_name='notifications')
    op.drop_table('notifications')
    op.drop_index(op.f('ix_integration_runs_integration_id'), table_name='integration_runs')
    op.drop_table('integration_runs')
    op.drop_table('freshservice_references')
    op.drop_index(op.f('ix_directory_app_permissions_directory_app_id'), table_name='directory_app_permissions')
    op.drop_table('directory_app_permissions')
    op.drop_index(op.f('ix_directory_app_assignments_principal_object_id'), table_name='directory_app_assignments')
    op.drop_index(op.f('ix_directory_app_assignments_directory_app_id'), table_name='directory_app_assignments')
    op.drop_table('directory_app_assignments')
    op.drop_index(op.f('ix_comment_mentions_user_id'), table_name='comment_mentions')
    op.drop_index(op.f('ix_comment_mentions_comment_id'), table_name='comment_mentions')
    op.drop_table('comment_mentions')
    op.drop_table('warranty_lookups')
    op.drop_index(op.f('ix_suggestion_dismissals_subject_key'), table_name='suggestion_dismissals')
    op.drop_index(op.f('ix_suggestion_dismissals_licence_product_id'), table_name='suggestion_dismissals')
    op.drop_index(op.f('ix_suggestion_dismissals_asset_id'), table_name='suggestion_dismissals')
    op.drop_table('suggestion_dismissals')
    op.drop_index(op.f('ix_stock_take_results_stock_take_id'), table_name='stock_take_results')
    op.drop_index(op.f('ix_stock_take_results_asset_id'), table_name='stock_take_results')
    op.drop_table('stock_take_results')
    op.drop_index(op.f('ix_stock_take_items_stock_take_id'), table_name='stock_take_items')
    op.drop_index(op.f('ix_stock_take_items_asset_id'), table_name='stock_take_items')
    op.drop_table('stock_take_items')
    op.drop_index(op.f('ix_software_requests_supplier_id'), table_name='software_requests')
    op.drop_index(op.f('ix_software_requests_owner_id'), table_name='software_requests')
    op.drop_index(op.f('ix_software_requests_decision'), table_name='software_requests')
    op.drop_index(op.f('ix_software_requests_asset_id'), table_name='software_requests')
    op.drop_index(op.f('ix_software_requests_application_name'), table_name='software_requests')
    op.drop_table('software_requests')
    op.drop_index(op.f('ix_software_application_links_application_id'), table_name='software_application_links')
    op.drop_table('software_application_links')
    op.drop_table('sharepoint_sites')
    op.drop_index(op.f('ix_service_request_mails_request_id'), table_name='service_request_mails')
    op.drop_table('service_request_mails')
    op.drop_index(op.f('ix_service_request_items_team_id'), table_name='service_request_items')
    op.drop_index(op.f('ix_service_request_items_request_id'), table_name='service_request_items')
    op.drop_index(op.f('ix_service_request_items_person_id'), table_name='service_request_items')
    op.drop_index(op.f('ix_service_request_items_licence_product_id'), table_name='service_request_items')
    op.drop_index(op.f('ix_service_request_items_contract_id'), table_name='service_request_items')
    op.drop_index(op.f('ix_service_request_items_asset_id'), table_name='service_request_items')
    op.drop_table('service_request_items')
    op.drop_table('saas_services')
    op.drop_index('ix_relationship_facts_1', table_name='relationship_facts')
    op.drop_index('ix_relationship_facts_0', table_name='relationship_facts')
    op.drop_table('relationship_facts')
    op.drop_index(op.f('ix_record_follows_user_id'), table_name='record_follows')
    op.drop_index(op.f('ix_record_follows_team_id'), table_name='record_follows')
    op.drop_index(op.f('ix_record_follows_person_id'), table_name='record_follows')
    op.drop_index(op.f('ix_record_follows_licence_product_id'), table_name='record_follows')
    op.drop_index(op.f('ix_record_follows_contract_id'), table_name='record_follows')
    op.drop_index(op.f('ix_record_follows_asset_id'), table_name='record_follows')
    op.drop_table('record_follows')
    op.drop_index(op.f('ix_problem_report_replies_report_id'), table_name='problem_report_replies')
    op.drop_table('problem_report_replies')
    op.drop_index(op.f('ix_observed_connections_target_asset_id'), table_name='observed_connections')
    op.drop_index(op.f('ix_observed_connections_source_asset_id'), table_name='observed_connections')
    op.drop_index(op.f('ix_observed_connections_last_seen'), table_name='observed_connections')
    op.drop_index(op.f('ix_observed_connections_company_id'), table_name='observed_connections')
    op.drop_table('observed_connections')
    op.drop_table('mailboxes')
    op.drop_index(op.f('ix_integrations_kind'), table_name='integrations')
    op.drop_index(op.f('ix_integrations_company_id'), table_name='integrations')
    op.drop_index(op.f('ix_integrations_collector_id'), table_name='integrations')
    op.drop_table('integrations')
    op.drop_index(op.f('ix_feature_request_supporters_user_id'), table_name='feature_request_supporters')
    op.drop_index(op.f('ix_feature_request_supporters_report_id'), table_name='feature_request_supporters')
    op.drop_table('feature_request_supporters')
    op.drop_index(op.f('ix_disposal_evidence_items_batch_id'), table_name='disposal_evidence_items')
    op.drop_index(op.f('ix_disposal_evidence_items_asset_id'), table_name='disposal_evidence_items')
    op.drop_table('disposal_evidence_items')
    op.drop_table('directory_apps')
    op.drop_index(op.f('ix_device_software_posture_history_last_synced_at'), table_name='device_software_posture_history')
    op.drop_index(op.f('ix_device_software_posture_history_company_id'), table_name='device_software_posture_history')
    op.drop_index('ix_device_software_posture_history_asset_at', table_name='device_software_posture_history')
    op.drop_table('device_software_posture_history')
    op.drop_index('ix_device_software_posture_company_source_external', table_name='device_software_posture')
    op.drop_index(op.f('ix_device_software_posture_company_id'), table_name='device_software_posture')
    op.drop_index(op.f('ix_device_software_posture_asset_id'), table_name='device_software_posture')
    op.drop_table('device_software_posture')
    op.drop_index(op.f('ix_device_security_history_synced_at'), table_name='device_security_history')
    op.drop_index('ix_device_security_history_asset_at', table_name='device_security_history')
    op.drop_table('device_security_history')
    op.drop_index(op.f('ix_device_security_asset_id'), table_name='device_security')
    op.drop_table('device_security')
    op.drop_index(op.f('ix_coverage_gaps_asset_id'), table_name='coverage_gaps')
    op.drop_index(op.f('ix_coverage_gaps_alert_id'), table_name='coverage_gaps')
    op.drop_table('coverage_gaps')
    op.drop_table('coverage_alert_exclusions')
    op.drop_index(op.f('ix_contract_assets_contract_id'), table_name='contract_assets')
    op.drop_index(op.f('ix_contract_assets_asset_id'), table_name='contract_assets')
    op.drop_table('contract_assets')
    op.drop_index(op.f('ix_comments_team_id'), table_name='comments')
    op.drop_index(op.f('ix_comments_person_id'), table_name='comments')
    op.drop_index(op.f('ix_comments_licence_product_id'), table_name='comments')
    op.drop_index(op.f('ix_comments_contract_id'), table_name='comments')
    op.drop_index(op.f('ix_comments_asset_id'), table_name='comments')
    op.drop_table('comments')
    op.drop_table('case_events')
    op.drop_index(op.f('ix_business_application_contracts_contract_id'), table_name='business_application_contracts')
    op.drop_index(op.f('ix_business_application_contracts_application_id'), table_name='business_application_contracts')
    op.drop_table('business_application_contracts')
    op.drop_index(op.f('ix_business_application_assets_asset_id'), table_name='business_application_assets')
    op.drop_index(op.f('ix_business_application_assets_application_id'), table_name='business_application_assets')
    op.drop_table('business_application_assets')
    op.drop_index('uq_asset_tags_rule', table_name='asset_tags', postgresql_where=sa.text('rule_id IS NOT NULL'))
    op.drop_index('uq_asset_tags_hand', table_name='asset_tags', postgresql_where=sa.text('rule_id IS NULL'))
    op.drop_index(op.f('ix_asset_tags_tag_id'), table_name='asset_tags')
    op.drop_index(op.f('ix_asset_tags_rule_id'), table_name='asset_tags')
    op.drop_index(op.f('ix_asset_tags_asset_id'), table_name='asset_tags')
    op.drop_table('asset_tags')
    op.drop_index('ix_asset_stage_changes_asset_at', table_name='asset_stage_changes')
    op.drop_table('asset_stage_changes')
    op.drop_index('uq_asset_repairs_open', table_name='asset_repairs', postgresql_where=sa.text('closed_at IS NULL'))
    op.drop_index(op.f('ix_asset_repairs_supplier_id'), table_name='asset_repairs')
    op.drop_index(op.f('ix_asset_repairs_asset_id'), table_name='asset_repairs')
    op.drop_table('asset_repairs')
    op.drop_index('uq_asset_moves_open', table_name='asset_moves', postgresql_where=sa.text("status = 'in_transit'"))
    op.drop_index(op.f('ix_asset_moves_to_location_id'), table_name='asset_moves')
    op.drop_index(op.f('ix_asset_moves_asset_id'), table_name='asset_moves')
    op.drop_table('asset_moves')
    op.drop_index(op.f('ix_asset_links_to_asset_id'), table_name='asset_links')
    op.drop_index(op.f('ix_asset_links_made_by'), table_name='asset_links')
    op.drop_index(op.f('ix_asset_links_from_asset_id'), table_name='asset_links')
    op.drop_table('asset_links')
    op.drop_index('ix_asset_daily_facts_asset_day', table_name='asset_daily_facts')
    op.drop_table('asset_daily_facts')
    op.drop_index(op.f('ix_asset_confirmations_user_id'), table_name='asset_confirmations')
    op.drop_index(op.f('ix_asset_confirmations_team_id'), table_name='asset_confirmations')
    op.drop_index('ix_asset_confirmations_asset_at', table_name='asset_confirmations')
    op.drop_table('asset_confirmations')
    op.drop_index('uq_asset_checkouts_open', table_name='asset_checkouts', postgresql_where=sa.text('returned_at IS NULL'))
    op.drop_index(op.f('ix_asset_checkouts_user_id'), table_name='asset_checkouts')
    op.drop_index(op.f('ix_asset_checkouts_expected_return_date'), table_name='asset_checkouts')
    op.drop_index(op.f('ix_asset_checkouts_asset_id'), table_name='asset_checkouts')
    op.drop_table('asset_checkouts')
    op.drop_index(op.f('ix_api_tokens_token_sha256'), table_name='api_tokens')
    op.drop_index(op.f('ix_api_tokens_service_account_id'), table_name='api_tokens')
    op.drop_index(op.f('ix_api_tokens_created_by'), table_name='api_tokens')
    op.drop_table('api_tokens')
    op.drop_table('access_decisions')
    op.drop_table('user_recovery_codes')
    op.drop_index(op.f('ix_user_invitations_user_id'), table_name='user_invitations')
    op.drop_table('user_invitations')
    op.drop_index(op.f('ix_team_members_user_id'), table_name='team_members')
    op.drop_index(op.f('ix_team_members_team_id'), table_name='team_members')
    op.drop_table('team_members')
    op.drop_index('uq_suggestions_company_fingerprint_open', table_name='suggestions', postgresql_where=sa.text("status IN ('pending', 'snoozed')"))
    op.drop_index(op.f('ix_suggestions_tier'), table_name='suggestions')
    op.drop_index(op.f('ix_suggestions_status'), table_name='suggestions')
    op.drop_index(op.f('ix_suggestions_severity'), table_name='suggestions')
    op.drop_index(op.f('ix_suggestions_rule_key'), table_name='suggestions')
    op.drop_index('ix_suggestions_entity', table_name='suggestions')
    op.drop_index('ix_suggestions_company_status', table_name='suggestions')
    op.drop_index(op.f('ix_suggestions_company_id'), table_name='suggestions')
    op.drop_table('suggestions')
    op.drop_index(op.f('ix_sign_in_accounts_custom_role_id'), table_name='sign_in_accounts')
    op.drop_table('sign_in_accounts')
    op.drop_table('service_requests')
    op.drop_index(op.f('ix_service_accounts_created_by'), table_name='service_accounts')
    op.drop_index(op.f('ix_service_accounts_company_id'), table_name='service_accounts')
    op.drop_table('service_accounts')
    op.drop_index('uq_saved_filters_shared_name', table_name='saved_filters', postgresql_where=sa.text('user_id IS NULL'))
    op.drop_index('uq_saved_filters_shared_key', table_name='saved_filters')
    op.drop_index(op.f('ix_saved_filters_user_id'), table_name='saved_filters')
    op.drop_table('saved_filters')
    op.drop_index(op.f('ix_reports_owner_id'), table_name='reports')
    op.drop_table('reports')
    op.drop_table('relationship_runs')
    op.drop_index('ix_problem_reports_reporter_kind_created', table_name='problem_reports')
    op.drop_index('ix_problem_reports_kind_created', table_name='problem_reports')
    op.drop_index('ix_problem_reports_delivery', table_name='problem_reports')
    op.drop_table('problem_reports')
    op.drop_index(op.f('ix_person_directory_links_person_id'), table_name='person_directory_links')
    op.drop_table('person_directory_links')
    op.drop_index('ix_password_resets_user_created', table_name='password_resets')
    op.drop_table('password_resets')
    op.drop_table('notification_preferences')
    op.drop_index('uq_list_views_default', table_name='list_views', postgresql_where=sa.text('is_default'))
    op.drop_index('ix_list_views_team', table_name='list_views')
    op.drop_table('list_views')
    op.drop_index(op.f('ix_licence_holders_user_id'), table_name='licence_holders')
    op.drop_index(op.f('ix_licence_holders_product_id'), table_name='licence_holders')
    op.drop_table('licence_holders')
    op.drop_table('label_preferences')
    op.drop_index(op.f('ix_directory_accounts_user_id'), table_name='directory_accounts')
    op.drop_table('directory_accounts')
    op.drop_index('uq_dashboards_default', table_name='dashboards', postgresql_where=sa.text('owner_id IS NULL'))
    op.drop_table('dashboards')
    op.drop_index(op.f('ix_coverage_alert_people_user_id'), table_name='coverage_alert_people')
    op.drop_table('coverage_alert_people')
    op.drop_index('uq_contracts_company_source_external', table_name='contracts', postgresql_where=sa.text('external_id IS NOT NULL'))
    op.drop_index(op.f('ix_contracts_supplier_id'), table_name='contracts')
    op.drop_index(op.f('ix_contracts_source_system'), table_name='contracts')
    op.drop_index(op.f('ix_contracts_owner_id'), table_name='contracts')
    op.drop_index(op.f('ix_contracts_name'), table_name='contracts')
    op.drop_index(op.f('ix_contracts_external_id'), table_name='contracts')
    op.drop_index(op.f('ix_contracts_end_date'), table_name='contracts')
    op.drop_index(op.f('ix_contracts_company_id'), table_name='contracts')
    op.drop_table('contracts')
    op.drop_index(op.f('ix_collectors_company_id'), table_name='collectors')
    op.drop_table('collectors')
    op.drop_index(op.f('ix_business_services_owner_team_id'), table_name='business_services')
    op.drop_index(op.f('ix_business_services_owner_id'), table_name='business_services')
    op.drop_index(op.f('ix_business_services_company_id'), table_name='business_services')
    op.drop_index(op.f('ix_business_services_bia_next_review'), table_name='business_services')
    op.drop_table('business_services')
    op.drop_index('uq_business_applications_company_entra', table_name='business_applications', postgresql_where=sa.text('entra_app_id IS NOT NULL'))
    op.drop_index(op.f('ix_business_applications_supplier_id'), table_name='business_applications')
    op.drop_index(op.f('ix_business_applications_owner_team_id'), table_name='business_applications')
    op.drop_index(op.f('ix_business_applications_owner_id'), table_name='business_applications')
    op.drop_index(op.f('ix_business_applications_company_id'), table_name='business_applications')
    op.drop_table('business_applications')
    op.drop_index(op.f('ix_assets_warranty_end'), table_name='assets')
    op.drop_index(op.f('ix_assets_support_end'), table_name='assets')
    op.drop_index(op.f('ix_assets_supplier_id'), table_name='assets')
    op.drop_index('ix_assets_serial', table_name='assets')
    op.drop_index(op.f('ix_assets_owner_id'), table_name='assets')
    op.drop_index('ix_assets_owner_group_key', table_name='assets')
    op.drop_index(op.f('ix_assets_next_review'), table_name='assets')
    op.drop_index(op.f('ix_assets_name'), table_name='assets')
    op.drop_index(op.f('ix_assets_merged_into_asset_id'), table_name='assets')
    op.drop_index(op.f('ix_assets_location_id'), table_name='assets')
    op.drop_index(op.f('ix_assets_lifecycle_stage'), table_name='assets')
    op.drop_index('ix_assets_hostname', table_name='assets')
    op.drop_index(op.f('ix_assets_entra_device_id'), table_name='assets')
    op.drop_index(op.f('ix_assets_end_of_life'), table_name='assets')
    op.drop_index(op.f('ix_assets_disposal_batch_id'), table_name='assets')
    op.drop_index(op.f('ix_assets_department'), table_name='assets')
    op.drop_index(op.f('ix_assets_custodian_id'), table_name='assets')
    op.drop_index(op.f('ix_assets_company_id'), table_name='assets')
    op.drop_index('ix_assets_category_stage', table_name='assets')
    op.drop_index(op.f('ix_assets_category'), table_name='assets')
    op.drop_index(op.f('ix_assets_assigned_user_id'), table_name='assets')
    op.drop_index(op.f('ix_assets_asset_tag'), table_name='assets')
    op.drop_table('assets')
    op.drop_index(op.f('ix_alert_list_people_user_id'), table_name='alert_list_people')
    op.drop_table('alert_list_people')
    op.drop_index(op.f('ix_access_reviews_owner_id'), table_name='access_reviews')
    op.drop_table('access_reviews')
    op.drop_index('uq_access_limits_user_tag', table_name='access_limits', postgresql_where=sa.text('user_id IS NOT NULL'))
    op.drop_index('uq_access_limits_team_tag', table_name='access_limits', postgresql_where=sa.text('team_id IS NOT NULL'))
    op.drop_index(op.f('ix_access_limits_user_id'), table_name='access_limits')
    op.drop_index(op.f('ix_access_limits_team_id'), table_name='access_limits')
    op.drop_index(op.f('ix_access_limits_tag_id'), table_name='access_limits')
    op.drop_table('access_limits')
    op.drop_index(op.f('ix_users_email'), table_name='users')
    op.drop_index(op.f('ix_users_company_id'), table_name='users')
    op.drop_table('users')
    op.drop_index(op.f('ix_tag_rules_tag_id'), table_name='tag_rules')
    op.drop_table('tag_rules')
    op.drop_index(op.f('ix_stock_takes_location_id'), table_name='stock_takes')
    op.drop_table('stock_takes')
    op.drop_index(op.f('ix_stock_levels_location_id'), table_name='stock_levels')
    op.drop_table('stock_levels')
    op.drop_index('ix_software_mappings_scope', table_name='software_mappings')
    op.drop_table('software_mappings')
    op.drop_index('ix_software_decisions_scope', table_name='software_decisions')
    op.drop_table('software_decisions')
    op.drop_table('relationship_resets')
    op.drop_index('ix_relationship_identities_0', table_name='relationship_identities')
    op.drop_table('relationship_identities')
    op.drop_table('relationship_feeds')
    op.drop_table('relationship_decisions')
    op.drop_index(op.f('ix_publisher_links_supplier_id'), table_name='publisher_links')
    op.drop_table('publisher_links')
    op.drop_index('ix_portfolio_scope', table_name='portfolio_revisions')
    op.drop_table('portfolio_revisions')
    op.drop_table('licence_daily_facts')
    op.drop_index(op.f('ix_entity_links_target_id'), table_name='entity_links')
    op.drop_index(op.f('ix_entity_links_source_id'), table_name='entity_links')
    op.drop_index(op.f('ix_entity_links_origin'), table_name='entity_links')
    op.drop_index('ix_entity_links_company_target_status', table_name='entity_links')
    op.drop_index('ix_entity_links_company_source_status', table_name='entity_links')
    op.drop_index(op.f('ix_entity_links_company_id'), table_name='entity_links')
    op.drop_table('entity_links')
    op.drop_index(op.f('ix_disposal_batches_company_id'), table_name='disposal_batches')
    op.drop_table('disposal_batches')
    op.drop_index(op.f('ix_coverage_alert_teams_team_id'), table_name='coverage_alert_teams')
    op.drop_table('coverage_alert_teams')
    op.drop_index(op.f('ix_company_tenants_company_id'), table_name='company_tenants')
    op.drop_table('company_tenants')
    op.drop_table('telemetry_warnings')
    op.drop_index(op.f('ix_telemetry_events_at'), table_name='telemetry_events')
    op.drop_table('telemetry_events')
    op.drop_index(op.f('ix_telemetry_errors_at'), table_name='telemetry_errors')
    op.drop_table('telemetry_errors')
    op.drop_index(op.f('ix_telemetry_daily_day'), table_name='telemetry_daily')
    op.drop_table('telemetry_daily')
    op.drop_table('teams')
    op.drop_table('tags')
    op.drop_table('tag_counters')
    op.drop_table('support_operators')
    op.drop_index(op.f('ix_suppliers_next_review_date'), table_name='suppliers')
    op.drop_table('suppliers')
    op.drop_table('service_desk_addresses')
    op.drop_table('send_templates')
    op.drop_index(op.f('ix_rate_limits_expires_at'), table_name='rate_limits')
    op.drop_table('rate_limits')
    op.drop_table('locations')
    op.drop_table('licence_products')
    op.drop_index(op.f('ix_jobs_kind'), table_name='jobs')
    op.drop_index('ix_jobs_claim', table_name='jobs')
    op.drop_table('jobs')
    op.drop_index(op.f('ix_job_workers_last_seen_at'), table_name='job_workers')
    op.drop_table('job_workers')
    op.drop_index(op.f('ix_job_runs_started_at'), table_name='job_runs')
    op.drop_index(op.f('ix_job_runs_job'), table_name='job_runs')
    op.drop_table('job_runs')
    op.drop_index(op.f('ix_exchange_worker_jobs_status'), table_name='exchange_worker_jobs')
    op.drop_table('exchange_worker_jobs')
    op.drop_index(op.f('ix_ended_sessions_expires_at'), table_name='ended_sessions')
    op.drop_table('ended_sessions')
    op.drop_index(op.f('ix_email_log_created_at'), table_name='email_log')
    op.drop_table('email_log')
    op.drop_index(op.f('ix_directory_role_assignments_principal_object_id'), table_name='directory_role_assignments')
    op.drop_table('directory_role_assignments')
    op.drop_table('custom_roles')
    op.drop_table('custom_fields')
    op.drop_table('coverage_alerts')
    op.execute("DROP FUNCTION IF EXISTS first_company_id()")
    op.drop_table('companies')
    op.drop_table('classification_levels')
    op.drop_table('checkout_terms')
    op.drop_table('categories')
    op.drop_index(op.f('ix_backup_runs_started_at'), table_name='backup_runs')
    op.drop_index(op.f('ix_backup_runs_kind'), table_name='backup_runs')
    op.drop_table('backup_runs')
    op.drop_index(op.f('ix_audit_events_entity_type'), table_name='audit_events')
    op.drop_index(op.f('ix_audit_events_entity_id'), table_name='audit_events')
    op.drop_index(op.f('ix_audit_events_at'), table_name='audit_events')
    op.drop_table('audit_events')
    op.drop_table('app_settings')
    op.drop_index(op.f('ix_alert_sends_sent_at'), table_name='alert_sends')
    op.drop_table('alert_sends')
    op.drop_table('alert_lists')
    # ### end Alembic commands ###
    op.execute("DO $$ BEGIN DROP EXTENSION IF EXISTS pg_trgm; "
               "EXCEPTION WHEN dependent_objects_still_exist THEN NULL; END $$")
