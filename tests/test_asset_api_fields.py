"""The write API's asset fields and form values (2.55.0; docs/COLLECTOR-SPEC.md, design call 19). FINAL.

Pins: the fixed field list matches the web form's, the service's form values equal routes/assets._asset_to_form for a
populated asset (so the two cannot drift), and app/platform/routes/api_write.py no longer imports anything from routes/assets.
"""
from __future__ import annotations

from tests.template_files import template_path
import datetime as dt
import re
from pathlib import Path

from app.models import Asset
from app.register.routes.assets import _asset_to_form
from app.register.services import asset_api_fields, custom_fields

API_WRITE = Path(__file__).resolve().parents[1] / "app" / "platform" / "routes" / "api_write.py"
ACTOR = "admin@example.test"


def test_the_field_list_is_the_web_forms_without_the_tag(db):
    assert set(asset_api_fields.API_ASSET_FIELDS) == set(_asset_to_form(Asset(), db)) - {"asset_tag"}


def test_the_field_list_is_a_tuple_with_no_repeats():
    assert isinstance(asset_api_fields.API_ASSET_FIELDS, tuple)
    assert len(set(asset_api_fields.API_ASSET_FIELDS)) == len(asset_api_fields.API_ASSET_FIELDS)
    assert "asset_tag" not in asset_api_fields.API_ASSET_FIELDS


def test_the_field_list_is_in_the_web_form_template(db):
    # Each fixed name is a form field the asset form renders (name="...", or the id it posts to).
    template = (template_path("asset_form.html")).read_text()
    missing = [name for name in asset_api_fields.API_ASSET_FIELDS
               if not re.search(rf"""(name|id)=["']{re.escape(name)}["']""", template)]
    assert missing == []


def _populated(db, make_asset):
    custom_fields.add(db, "Tier", "choice", [], False, "", ["Gold", "Silver"], ACTOR, key="tier")
    custom_fields.add(db, "Encrypted", "checkbox", [], False, "", [], ACTOR, key="encrypted")
    asset = make_asset(
        name="Build agent", category="hardware", description="Runs the nightly build", serial_number="SN-42",
        hostname="build-07", manufacturer="Example Ltd", model="B-7", os_name="Linux", os_version="6.8",
        mac_addresses=["00:11:22:33:44:55", "66:77:88:99:aa:bb"], ip_addresses=["10.0.0.7"],
        tags=["ci", "linux"], notes="Keep in the rack", purchase_date=dt.date(2026, 1, 15), purchase_cost=1234.5,
        currency="GBP", warranty_end=dt.date(2029, 1, 14), contains_personal_data=True, classification="Internal",
        criticality=4, lifecycle_stage="in_use", confirm_every_months=12,
        attributes={"details": {"cpu": "8 cores", "rack": "R3"}, "custom": {"tier": "Gold", "encrypted": True}},
    )
    db.refresh(asset)
    return asset


def test_form_values_equal_the_web_forms_for_a_populated_asset(db, make_asset):
    asset = _populated(db, make_asset)
    expected = _asset_to_form(asset, db)
    assert asset_api_fields.form_values(asset, db) == expected
    # The populated values really are in there: details and custom fields, not only the built-in columns.
    assert expected["detail_cpu"] == "8 cores"
    assert expected["custom_tier"] == "Gold"
    assert expected["mac_addresses"] == "00:11:22:33:44:55, 66:77:88:99:aa:bb"


def test_form_values_equal_the_web_forms_for_an_empty_asset(db):
    blank = Asset()
    assert asset_api_fields.form_values(blank, db) == _asset_to_form(blank, db)


def test_the_write_api_does_not_import_from_the_asset_routes():
    for line in API_WRITE.read_text().splitlines():
        assert "routes.assets" not in line and "from .assets" not in line, line
