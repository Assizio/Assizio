"""Per-category asset fields: which fields apply, validation of category details, and connector safety."""

from __future__ import annotations

from datetime import date

import pytest

from app import constants
from app.models import Asset
from app.connectors.reconcile import FILL_FIELDS, REFRESH_FIELDS
from app.register.services.assets import apply_asset_form, field_label, hidden_fields


def _form(**kw) -> dict:
    base = {"name": "Thing", "category": "hardware", "lifecycle_stage": "in_use", "currency": "GBP"}
    base.update(kw)
    return base


def test_connector_written_fields_are_never_hidden_for_connector_categories():
    """Hiding a field a connector writes would wipe it on every manual edit and break matching."""
    written = set(REFRESH_FIELDS) | set(FILL_FIELDS) | {"mac_addresses", "assigned_user_id"}
    for category in constants.DEVICE_CATEGORIES:
        assert not written & set(hidden_fields(category)), category
    # Discovered software is matched on (name, manufacturer).
    assert "manufacturer" not in hidden_fields("software")


def test_every_category_has_rules():
    assert set(constants.CATEGORY_HIDDEN_FIELDS) == set(constants.CATEGORIES)
    assert set(constants.CATEGORY_DETAIL_FIELDS) == set(constants.CATEGORIES)


def test_cloud_service_drops_warranty_and_hardware_fields_without_validating_them(db, settings):
    asset = Asset(asset_tag="CLD-000001")
    errors = apply_asset_form(asset, _form(
        category="cloud_service", warranty_end="not-a-date", warranty_start="2026-01-01",
        serial_number="ABC123", hostname="host1", purchase_cost="120", supplier_id="",
    ), db, settings)
    assert errors == []
    assert asset.warranty_end is None and asset.warranty_start is None
    assert asset.serial_number is None and asset.hostname is None
    assert asset.purchase_cost == 120.0  # purchase still applies to cloud services


def test_changing_category_clears_fields_that_no_longer_apply(db, settings, make_asset):
    asset = make_asset(category="hardware", serial_number="SN1", warranty_end=date(2027, 1, 1))
    errors = apply_asset_form(asset, _form(category="software", serial_number="SN1", warranty_end="2027-01-01",
                                           manufacturer="Tenable"), db, settings)
    assert errors == []
    assert asset.serial_number is None and asset.warranty_end is None
    assert asset.manufacturer == "Tenable"


def test_hardware_keeps_everything(db, settings):
    asset = Asset(asset_tag="HW-000001")
    errors = apply_asset_form(asset, _form(serial_number="SN9", warranty_end="2027-05-01", hostname="pc9"), db, settings)
    assert errors == []
    assert (asset.serial_number, asset.warranty_end, asset.hostname) == ("SN9", date(2027, 5, 1), "pc9")


def test_currency_is_not_validated_when_category_has_no_money_fields(db, settings):
    asset = Asset(asset_tag="PER-000001", currency="GBP")
    errors = apply_asset_form(asset, _form(category="personnel", currency=""), db, settings)
    assert errors == []
    assert asset.currency == "GBP"


def test_disposed_category_without_disposal_method_needs_only_a_date(db, settings):
    asset = Asset(asset_tag="CLD-000002")
    errors = apply_asset_form(asset, _form(category="cloud_service", lifecycle_stage="disposed"), db, settings)
    assert errors[0] == "Disposed assets need a disposal date."
    asset = Asset(asset_tag="CLD-000002")
    errors = apply_asset_form(asset, _form(category="cloud_service", lifecycle_stage="disposed",
                                           disposal_date="2026-11-01", disposal_method="physical_destruction"), db, settings)
    # 3.13.0 (#204): a new asset has no evidence yet, which is the only thing left to refuse; the method is not asked for
    assert len(errors) == 1 and "disposal evidence" in str(errors[0])
    assert asset.disposal_method is None  # hidden for cloud services, so not kept


def test_hardware_disposal_still_needs_a_method(db, settings):
    asset = Asset(asset_tag="HW-000002")
    errors = apply_asset_form(asset, _form(lifecycle_stage="disposed", disposal_date="2026-11-01"), db, settings)
    assert errors[0] == "Disposed assets need a disposal date and a disposal method."


def test_details_are_validated_and_stored_without_losing_connector_attributes(db, settings):
    asset = Asset(asset_tag="CLD-000003", attributes={"field_sources": {"os_name": "intune"}})
    errors = apply_asset_form(asset, _form(
        category="cloud_service", detail_service_url="https://cloud.tenable.com", detail_sso="yes",
        detail_hosting_region="UK", detail_unknown="ignored",
    ), db, settings)
    assert errors == []
    assert asset.attributes == {
        "field_sources": {"os_name": "intune"},
        "details": {"service_url": "https://cloud.tenable.com", "sso": "yes", "hosting_region": "UK"},
    }


@pytest.mark.parametrize(
    "field,value,message",
    [
        ("detail_sso", "maybe", "Single sign-on (Entra ID) must be one of the listed options, or blank."),
        ("detail_service_url", "javascript:alert(1)", "Service URL must be a web address starting with https:// or http://."),
        ("detail_service_url", "ftp://x", "Service URL must be a web address starting with https:// or http://."),
        ("detail_tenant", "x" * 501, "Tenant / instance must be at most 500 characters."),
    ],
)
def test_bad_details_are_rejected(db, settings, field, value, message):
    asset = Asset(asset_tag="CLD-000004")
    errors = apply_asset_form(asset, _form(category="cloud_service", **{field: value}), db, settings)
    assert errors == [message]


def test_details_from_another_category_are_dropped(db, settings):
    asset = Asset(asset_tag="CLD-000005", attributes={"details": {"service_url": "https://a.example"}})
    errors = apply_asset_form(asset, _form(category="hardware", detail_service_url="https://a.example",
                                           detail_disk_encryption="yes"), db, settings)
    assert errors == []
    assert asset.attributes == {"details": {"disk_encryption": "yes"}}


def test_clearing_all_details_removes_the_key(db, settings):
    asset = Asset(asset_tag="HW-000003", attributes={"details": {"disk_encryption": "yes"}})
    assert apply_asset_form(asset, _form(), db, settings) == []
    assert asset.attributes is None


def test_field_labels():
    assert field_label("certificate", "end_of_life", "End of life") == "Expiry date"
    assert field_label("software", "manufacturer", "Manufacturer") == "Vendor"
    assert field_label("hardware", "end_of_life", "End of life") == "End of life"
