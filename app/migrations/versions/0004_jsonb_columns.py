"""Convert flexible Core JSON columns to PostgreSQL JSONB with GIN indexes (#158).

Converts all 58 Core JSON columns (explicitly excluding tamper-evident ``audit_events.changes``)
to ``JSONB``, drops and recreates ``ix_search_assets`` and ``ix_search_suppliers`` without the
redundant ``::jsonb`` casts, updates ``api_tokens.scopes`` server default, and adds GIN indexes
on the six hot asset, source record, and link columns.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

# Core JSON columns to convert: (table_name, column_name, nullable).
# Excludes audit_events.changes (tamper-evident hash chain & append-only immutability trigger)
# and the 3 EE AI tables (migrated in ee/intelligence/migrations/versions/0003_ai_jsonb_columns.py).
JSONB_COLUMNS: tuple[tuple[str, str, bool], ...] = (
    ("access_decisions", "permissions", False),
    ("alert_lists", "kinds", False),
    ("alert_lists", "recipients", False),
    ("alert_lists", "last_run", True),
    ("api_tokens", "scopes", False),
    ("app_settings", "value", True),
    ("assets", "mac_addresses", True),
    ("assets", "ip_addresses", True),
    ("assets", "attributes", True),
    ("assets", "tags", True),
    ("case_events", "ticket", True),
    ("categories", "subtypes", False),
    ("categories", "hidden_fields", False),
    ("categories", "field_labels", False),
    ("categories", "detail_fields", False),
    ("collector_upload_pages", "items", False),
    ("coverage_alerts", "pairs", False),
    ("coverage_alerts", "recipients", False),
    ("coverage_alerts", "last_run", True),
    ("custom_fields", "categories", False),
    ("custom_fields", "choices", False),
    ("custom_roles", "permissions", True),
    ("dashboards", "tiles", True),
    ("device_software_posture", "top_risky_software", True),
    ("device_software_posture", "source_links", True),
    ("directory_apps", "owner_object_ids", False),
    ("entity_links", "metadata_json", True),
    ("exchange_worker_jobs", "counts", False),
    ("freshservice_references", "detail", False),
    ("integrations", "settings", True),
    ("jobs", "payload", True),
    ("label_preferences", "fields", False),
    ("mailboxes", "full_access", False),
    ("mailboxes", "send_as", False),
    ("mailboxes", "send_on_behalf", False),
    ("observed_connections", "seen_dates", True),
    ("portfolio_revisions", "products", False),
    ("portfolio_revisions", "product_labels", True),
    ("relationship_decisions", "evidence_ids", False),
    ("relationship_decisions", "snapshot", False),
    ("relationship_feeds", "policy", False),
    ("relationship_resets", "selection", False),
    ("relationship_resets", "counts", False),
    ("relationship_resets", "changes", False),
    ("reports", "definition", True),
    ("service_request_mails", "record_ids", False),
    ("service_requests", "recipients", False),
    ("sharepoint_sites", "owner_object_ids", False),
    ("software_activity", "metadata_fields", False),
    ("software_mappings", "detail", False),
    ("software_requests", "data_types_collected", True),
    ("source_records", "payload", True),
    ("suggestions", "evidence_json", True),
    ("suggestions", "proposed_changes_json", True),
    ("suppliers", "certifications", True),
    ("telemetry_errors", "stack", True),
    ("telemetry_warnings", "numbers", True),
    ("warranty_lookups", "cover", False),
)

UPDATED_SEARCH_INDEXES: dict[str, tuple[str, str]] = {
    "ix_search_assets": (
        "assets",
        "lower(coalesce(asset_tag, '') || ' ' || coalesce(name, '') || ' ' || coalesce(subtype, '') || ' ' || "
        "coalesce(description, '') || ' ' || coalesce(owner_group, '') || ' ' || coalesce(department, '') || ' ' || "
        "coalesce(classification, '') || ' ' || coalesce(serial_number, '') || ' ' || coalesce(hostname, '') || ' ' || "
        "coalesce(manufacturer, '') || ' ' || coalesce(model, '') || ' ' || coalesce(os_name, '') || ' ' || "
        "coalesce(os_version, '') || ' ' || coalesce(purchase_order, '') || ' ' || coalesce(disposal_evidence, '') || "
        "' ' || coalesce(notes, '') || ' ' || coalesce(entra_device_id, '') || ' ' || "
        "coalesce(jsonb_path_query_array(tags, '$[*]')::text, '') || ' ' || "
        "coalesce(jsonb_path_query_array(mac_addresses, '$[*]')::text, '') || ' ' || "
        "coalesce(jsonb_path_query_array(ip_addresses, '$[*]')::text, '') || ' ' || "
        "coalesce(jsonb_path_query_array(attributes -> 'details', '$.*')::text, '') || ' ' || "
        "coalesce(jsonb_path_query_array(attributes -> 'custom', '$.*')::text, ''))",
    ),
    "ix_search_suppliers": (
        "suppliers",
        "lower(coalesce(name, '') || ' ' || coalesce(website, '') || ' ' || coalesce(contact_name, '') || ' ' || "
        "coalesce(contact_email, '') || ' ' || coalesce(notes, '') || ' ' || coalesce(country, '') || ' ' || "
        "coalesce(company_number, '') || ' ' || coalesce(grc_reference, '') || ' ' || "
        "coalesce(jsonb_path_query_array(certifications, '$[*]')::text, ''))",
    ),
}

PREVIOUS_SEARCH_INDEXES: dict[str, tuple[str, str]] = {
    "ix_search_assets": (
        "assets",
        "lower(coalesce(asset_tag, '') || ' ' || coalesce(name, '') || ' ' || coalesce(subtype, '') || ' ' || "
        "coalesce(description, '') || ' ' || coalesce(owner_group, '') || ' ' || coalesce(department, '') || ' ' || "
        "coalesce(classification, '') || ' ' || coalesce(serial_number, '') || ' ' || coalesce(hostname, '') || ' ' || "
        "coalesce(manufacturer, '') || ' ' || coalesce(model, '') || ' ' || coalesce(os_name, '') || ' ' || "
        "coalesce(os_version, '') || ' ' || coalesce(purchase_order, '') || ' ' || coalesce(disposal_evidence, '') || "
        "' ' || coalesce(notes, '') || ' ' || coalesce(entra_device_id, '') || ' ' || "
        "coalesce(jsonb_path_query_array(tags::jsonb, '$[*]')::text, '') || ' ' || "
        "coalesce(jsonb_path_query_array(mac_addresses::jsonb, '$[*]')::text, '') || ' ' || "
        "coalesce(jsonb_path_query_array(ip_addresses::jsonb, '$[*]')::text, '') || ' ' || "
        "coalesce(jsonb_path_query_array(attributes::jsonb -> 'details', '$.*')::text, '') || ' ' || "
        "coalesce(jsonb_path_query_array(attributes::jsonb -> 'custom', '$.*')::text, ''))",
    ),
    "ix_search_suppliers": (
        "suppliers",
        "lower(coalesce(name, '') || ' ' || coalesce(website, '') || ' ' || coalesce(contact_name, '') || ' ' || "
        "coalesce(contact_email, '') || ' ' || coalesce(notes, '') || ' ' || coalesce(country, '') || ' ' || "
        "coalesce(company_number, '') || ' ' || coalesce(grc_reference, '') || ' ' || "
        "coalesce(jsonb_path_query_array(certifications::jsonb, '$[*]')::text, ''))",
    ),
}

GIN_INDEXES: tuple[tuple[str, str, str, str], ...] = (
    ("ix_assets_attributes_gin", "assets", "attributes", "jsonb_path_ops"),
    ("ix_assets_tags_gin", "assets", "tags", ""),
    ("ix_assets_mac_addresses_gin", "assets", "mac_addresses", ""),
    ("ix_assets_ip_addresses_gin", "assets", "ip_addresses", ""),
    ("ix_source_records_payload_gin", "source_records", "payload", "jsonb_path_ops"),
    ("ix_entity_links_metadata_gin", "entity_links", "metadata_json", "jsonb_path_ops"),
)


def _create_trgm_index(name: str, table: str, expr: str) -> None:
    op.execute(sa.text(f"CREATE INDEX {name} ON {table} USING gin (({expr}) gin_trgm_ops)"))


def upgrade() -> None:
    # Drop expression indexes referencing columns being altered from json to jsonb.
    for idx_name, (table, _expr) in UPDATED_SEARCH_INDEXES.items():
        op.drop_index(idx_name, table_name=table)

    # Drop json server_default on api_tokens.scopes before altering its type.
    op.alter_column("api_tokens", "scopes", existing_type=sa.JSON(), server_default=None, existing_nullable=False)

    for table, column, nullable in JSONB_COLUMNS:
        op.alter_column(
            table,
            column,
            existing_type=sa.JSON(),
            type_=postgresql.JSONB(astext_type=sa.Text()),
            existing_nullable=nullable,
            postgresql_using=f"{column}::jsonb",
        )

    op.alter_column(
        "api_tokens",
        "scopes",
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text("""'["read"]'::jsonb"""),
        existing_nullable=False,
    )

    for idx_name, (table, expr) in UPDATED_SEARCH_INDEXES.items():
        _create_trgm_index(idx_name, table, expr)

    for idx_name, table, column, opclass in GIN_INDEXES:
        if opclass:
            op.create_index(idx_name, table, [column], postgresql_using="gin", postgresql_ops={column: opclass})
        else:
            op.create_index(idx_name, table, [column], postgresql_using="gin")


def downgrade() -> None:
    for idx_name, table, _column, _opclass in reversed(GIN_INDEXES):
        op.drop_index(idx_name, table_name=table)

    for idx_name, (table, _expr) in UPDATED_SEARCH_INDEXES.items():
        op.drop_index(idx_name, table_name=table)

    op.alter_column(
        "api_tokens",
        "scopes",
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        server_default=None,
        existing_nullable=False,
    )

    for table, column, nullable in reversed(JSONB_COLUMNS):
        op.alter_column(
            table,
            column,
            existing_type=postgresql.JSONB(astext_type=sa.Text()),
            type_=sa.JSON(),
            existing_nullable=nullable,
            postgresql_using=f"{column}::json",
        )

    op.alter_column(
        "api_tokens",
        "scopes",
        existing_type=sa.JSON(),
        server_default=sa.text("""'["read"]'::json"""),
        existing_nullable=False,
    )

    for idx_name, (table, expr) in PREVIOUS_SEARCH_INDEXES.items():
        _create_trgm_index(idx_name, table, expr)
