"""The asset form's field names and form values for the write API (2.55.0; docs/COLLECTOR-SPEC.md, design call 19).

``app/platform/routes/api_write.py`` used to import ``_asset_to_form`` from ``app/register/routes/assets.py``. It now takes its field list and
its values from here. ``API_ASSET_FIELDS`` is fixed, and ``form_values`` returns the same dict as
``routes/assets._asset_to_form``: tests/test_asset_api_fields.py checks both against the web form, so the two cannot
drift apart. Keep them in step when the asset form gains a field.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy.orm import Session

from app.models import Asset
from app.register.services import custom_fields

# The asset form's field names, without the asset tag (which the register allocates). Custom fields and the
# per-category detail fields are added per category by routes/api_write.asset_fields, never listed here.
API_ASSET_FIELDS: tuple[str, ...] = (
    "name", "category", "company_id", "subtype", "description", "owner_id", "owner_group", "custodian_id",
    "assigned_user_id", "department", "classification", "criticality", "confidentiality", "integrity",
    "availability", "contains_personal_data", "lifecycle_stage", "location_id", "supplier_id", "purchase_date",
    "purchase_cost", "currency", "purchase_order", "deployed_date", "warranty_start", "warranty_end", "support_end",
    "end_of_life", "next_review", "last_reviewed", "confirm_every_months", "disposal_date", "disposal_method",
    "disposal_performed_by", "sanitisation_level", "disposal_destination", "disposal_carrier", "disposal_recycler",
    "serial_number", "hostname", "entra_device_id", "mac_addresses", "ip_addresses",
    "manufacturer", "model", "os_name", "os_version", "tags", "notes",
)


def form_values(asset: Asset, db: Session) -> dict[str, str]:
    """An asset as the flat string form values the asset form uses (the same dict as routes/assets._asset_to_form)."""
    def s(value: object) -> str:
        return "" if value is None else str(value)

    def d(value: date | None) -> str:
        return "" if value is None else value.isoformat()

    def csv(value: list[str] | None) -> str:
        return "" if not value else ", ".join(value)

    form: dict[str, str] = {
        "name": asset.name or "",
        "category": asset.category or "",
        "company_id": s(asset.company_id),  # 2.47.0: shown only with two companies
        "subtype": s(asset.subtype),
        "description": s(asset.description),
        "owner_id": s(asset.owner_id),
        "owner_group": s(asset.owner_group),
        "custodian_id": s(asset.custodian_id),
        "assigned_user_id": s(asset.assigned_user_id),
        "department": s(asset.department),
        "classification": s(asset.classification),
        "criticality": s(asset.criticality),
        "confidentiality": s(asset.confidentiality),
        "integrity": s(asset.integrity),
        "availability": s(asset.availability),
        "contains_personal_data": "on" if asset.contains_personal_data else "",
        "lifecycle_stage": asset.lifecycle_stage or "",
        "location_id": s(asset.location_id),
        "supplier_id": s(asset.supplier_id),
        "purchase_date": d(asset.purchase_date),
        "purchase_cost": s(asset.purchase_cost),
        "currency": s(asset.currency),
        "purchase_order": s(asset.purchase_order),
        "deployed_date": d(asset.deployed_date),
        "warranty_start": d(asset.warranty_start),
        "warranty_end": d(asset.warranty_end),
        "support_end": d(asset.support_end),
        "end_of_life": d(asset.end_of_life),
        "next_review": d(asset.next_review),
        "last_reviewed": d(asset.last_reviewed),
        "confirm_every_months": s(asset.confirm_every_months),
        "disposal_date": d(asset.disposal_date),
        "disposal_method": s(asset.disposal_method),
        "disposal_performed_by": s(asset.disposal_performed_by),
        "sanitisation_level": s(asset.sanitisation_level),
        "disposal_destination": s(asset.disposal_destination),
        "disposal_carrier": s(asset.disposal_carrier),
        "disposal_recycler": s(asset.disposal_recycler),
        "serial_number": s(asset.serial_number),
        "hostname": s(asset.hostname),
        "entra_device_id": s(asset.entra_device_id),
        "mac_addresses": csv(asset.mac_addresses),
        "ip_addresses": csv(asset.ip_addresses),
        "manufacturer": s(asset.manufacturer),
        "model": s(asset.model),
        "os_name": s(asset.os_name),
        "os_version": s(asset.os_version),
        "tags": csv(asset.tags),
        "notes": s(asset.notes),
    }
    # Per-category detail fields live in attributes["details"] as detail_<key> form values.
    details = (asset.attributes or {}).get("details") or {}
    for key, value in details.items():
        form[f"detail_{key}"] = s(value)
    # Custom fields as custom_<key> form values. Values of fields that no longer exist are skipped.
    for key, value in custom_fields.values_of(asset).items():
        field = custom_fields.get(db, key)
        if field is not None:
            form[field.form_key] = custom_fields.to_form_value(field, value)
    return form
