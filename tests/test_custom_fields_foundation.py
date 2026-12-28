"""Custom fields foundation (1.5.0): definitions, per-type validation, storage, audit, filters, guards."""

from __future__ import annotations

import pytest

from app.models import Asset, AuditEvent, CustomField, User
from app.register.services import categories as cats
from app.register.services import custom_fields as cf
from app.register.services.assets import apply_asset_form, asset_snapshot
from app.platform.services.audit import diff

ACTOR = "admin@example.test"


def _form(**overrides: str) -> dict[str, str]:
    base = {"name": "Thing", "category": "hardware", "lifecycle_stage": "in_use", "currency": "GBP"}
    base.update(overrides)
    return base


def _person(db, name="Pat", active=True) -> User:
    user = User(email=f"{name.lower()}@example.test", display_name=name, role="viewer", is_active=active)
    db.add(user)
    db.commit()
    return user


def _field(db, label, field_type, **kw) -> cf.FieldInfo:
    row = cf.add(db, label, field_type, kw.pop("categories", []), kw.pop("required", False),
                 kw.pop("help_text", ""), kw.pop("choices", None), ACTOR, key=kw.pop("key", None))
    db.commit()
    return cf.get(db, row.key)


# ---------------------------------------------------------------------- definitions
def test_add_derives_the_key_and_audits(db):
    field = _field(db, "Asset owner's cost centre", "text", help_text="From the finance system")
    assert field.key == "asset_owner_s_cost_centre" and field.type_label == "Text"
    assert field.form_key == "custom_asset_owner_s_cost_centre" and field.csv_column == "custom.asset_owner_s_cost_centre"
    event = db.query(AuditEvent).filter_by(entity_type="custom_field", action="create").one()
    assert event.changes["label"] == [None, "Asset owner's cost centre"]


@pytest.mark.parametrize("label,field_type,choices,key,message", [
    ("", "text", None, None, "Label is required"),
    ("Thing", "colour", None, None, "Choose a field type"),
    ("Thing", "choice", "", None, "at least one choice"),
    ("Thing", "text", None, "Bad Key", "Key must be"),
    ("x" * 101, "text", None, None, "at most 100"),
])
def test_add_refusals(db, label, field_type, choices, key, message):
    with pytest.raises(cf.CustomFieldError, match=message):
        cf.add(db, label, field_type, [], False, "", choices, ACTOR, key=key)


def test_labels_and_keys_are_unique_and_categories_must_exist(db):
    _field(db, "Cost centre", "text")
    with pytest.raises(cf.CustomFieldError, match="already exists"):
        cf.add(db, "COST CENTRE", "text", [], False, "", None, ACTOR)
    with pytest.raises(cf.CustomFieldError, match="key cost_centre already exists"):
        cf.add(db, "Cost centre 2", "text", [], False, "", None, ACTOR, key="cost_centre")
    with pytest.raises(cf.CustomFieldError, match="Unknown category"):
        cf.add(db, "Rack", "text", ["spaceship"], False, "", None, ACTOR)


def test_update_never_changes_key_or_type_and_unchanged_writes_no_audit(db):
    field = _field(db, "Rack", "choice", choices="A1\nA2", categories=["hardware"])
    assert cf.update(db, "rack", "Rack position", ["hardware", "virtual"], True, "Row and slot", "A1\nA2\nB1", ACTOR)
    db.commit()
    updated = cf.get(db, "rack")
    assert (updated.key, updated.type, updated.label) == ("rack", "choice", "Rack position")
    assert updated.categories == ("hardware", "virtual") and updated.required and updated.choices == ("A1", "A2", "B1")
    assert cf.update(db, "rack", "Rack position", ["hardware", "virtual"], True, "Row and slot", "A1\nA2\nB1", ACTOR) is False
    assert field.key == "rack"


def test_definitions_cache_is_dropped_on_write_and_rollback(db):
    assert cf.definitions(db) == []
    cf.add(db, "Rack", "text", [], False, "", None, ACTOR)
    assert [f.key for f in cf.definitions(db)] == ["rack"]
    db.rollback()
    assert cf.definitions(db) == []


# ---------------------------------------------------------------------- validation per type
@pytest.mark.parametrize("field_type,raw,stored", [
    ("text", "  Rack 4  ", "Rack 4"),
    ("long_text", "Line 1\r\nLine 2", "Line 1\nLine 2"),
    ("number", "42", 42),
    ("number", "-3.5", -3.5),
    ("number", "1e3", 1000.0),
    ("date", "2027-02-28", "2027-02-28"),
    ("yes_no_unknown", "unknown", "unknown"),
    ("checkbox", "on", True),
    ("url", "https://intranet.example.test/kb/12", "https://intranet.example.test/kb/12"),
])
def test_valid_values_are_stored_as_typed_json(db, settings, field_type, raw, stored):
    _field(db, "Extra", field_type)
    asset = Asset(asset_tag="HW-800001")
    assert apply_asset_form(asset, _form(custom_extra=raw), db, settings) == []
    assert asset.attributes["custom"] == {"extra": stored}


@pytest.mark.parametrize("field_type,raw,message", [
    ("text", "x" * 501, "at most 500"),
    ("text", "tab\there", "not allowed"),
    ("long_text", "x" * 5001, "at most 5000"),
    ("number", "abc", "must be a number"),
    ("number", "inf", "between"),
    ("number", "nan", "between"),
    ("number", "1e999", "between"),
    ("number", "2e15", "between"),
    ("date", "28/02/2027", "YYYY-MM-DD"),
    ("date", "2027-02-30", "real date"),
    ("yes_no_unknown", "maybe", "yes, no or unknown"),
    ("url", "javascript:alert(1)", "http:// or https://"),
    ("url", "ftp://host/file", "http:// or https://"),
    ("url", "https://", "http:// or https://"),
    ("url", "https://host/a b", "http:// or https://"),
])
def test_invalid_values_are_refused(db, settings, field_type, raw, message):
    _field(db, "Extra", field_type)
    asset = Asset(asset_tag="HW-800002")
    errors = apply_asset_form(asset, _form(custom_extra=raw), db, settings)
    assert any(message in e for e in errors), errors


def test_blank_values_and_unticked_boxes_are_not_stored(db, settings):
    _field(db, "Notes extra", "text")
    _field(db, "Checked", "checkbox")
    asset = Asset(asset_tag="HW-800003")
    assert apply_asset_form(asset, _form(custom_notes_extra="  ", custom_checked="false"), db, settings) == []
    assert "custom" not in (asset.attributes or {})


def test_choice_values_and_a_retired_choice(db, settings, make_asset):
    _field(db, "Rack", "choice", choices="A1\nA2")
    asset = make_asset(name="Server")
    assert apply_asset_form(asset, _form(custom_rack="A2"), db, settings) == []
    db.commit()
    assert apply_asset_form(Asset(asset_tag="HW-800004"), _form(custom_rack="Z9"), db, settings) == ["Rack must be one of the listed options."]
    cf.update(db, "rack", "Rack", [], False, "", "A1\nB1", ACTOR)  # A2 retired
    db.commit()
    assert apply_asset_form(asset, _form(custom_rack="A2"), db, settings) == []  # unchanged: kept
    assert cf.choice_options(cf.get(db, "rack"), "A2")[-1] == ("A2", "A2 (no longer offered)")
    other = make_asset(name="Other")
    assert apply_asset_form(other, _form(custom_rack="A2"), db, settings) == ["Rack must be one of the listed options."]


def test_person_values(db, settings, make_asset):
    _field(db, "Approver", "person")
    pat = _person(db, "Pat")
    gone = _person(db, "Gone", active=False)
    asset = make_asset(name="Laptop")
    assert apply_asset_form(asset, _form(custom_approver=str(pat.id)), db, settings) == []
    assert asset.attributes["custom"]["approver"] == pat.id
    for raw, message in (("abc", "existing person"), ("²", "existing person"), ("99999", "existing person"), (str(gone.id), "active person")):
        assert any(message in e for e in apply_asset_form(Asset(asset_tag="HW-800005"), _form(custom_approver=raw), db, settings)), raw
    keeper = make_asset(name="Kept")
    keeper.attributes = {"custom": {"approver": gone.id}}
    db.commit()
    assert apply_asset_form(keeper, _form(custom_approver=str(gone.id)), db, settings) == []


def test_required_fields(db, settings):
    _field(db, "Cost centre", "text", required=True)
    _field(db, "Agreed", "checkbox", required=True)
    errors = apply_asset_form(Asset(asset_tag="HW-800006"), _form(), db, settings)
    assert "Cost centre is required." in errors and "Agreed must be ticked." in errors
    assert apply_asset_form(Asset(asset_tag="HW-800007"), _form(custom_cost_centre="CC1", custom_agreed="on"), db, settings) == []


# ---------------------------------------------------------------------- categories, inactive fields
def test_fields_apply_only_to_their_categories_and_values_drop_on_category_change(db, settings, make_asset):
    _field(db, "Rack", "text", categories=["hardware"])
    _field(db, "Everywhere", "text")
    assert [f.key for f in cf.active_for(db, "hardware")] == ["rack", "everywhere"]
    assert [f.key for f in cf.active_for(db, "software")] == ["everywhere"]
    asset = make_asset(name="Server")
    assert apply_asset_form(asset, _form(custom_rack="R4", custom_everywhere="E"), db, settings) == []
    db.commit()
    assert apply_asset_form(asset, _form(category="software", custom_rack="R4", custom_everywhere="E"), db, settings) == []
    assert asset.attributes["custom"] == {"everywhere": "E"}


def test_required_field_of_another_category_is_not_demanded(db, settings):
    _field(db, "Rack", "text", categories=["hardware"], required=True)
    assert apply_asset_form(Asset(asset_tag="SW-800001"), _form(category="software"), db, settings) == []


def test_inactive_field_values_are_kept_and_not_validated(db, settings, make_asset):
    _field(db, "Legacy ref", "text", required=True)
    asset = make_asset(name="Server")
    assert apply_asset_form(asset, _form(custom_legacy_ref="L-1"), db, settings) == []
    db.commit()
    cf.set_active(db, "legacy_ref", False, ACTOR)
    db.commit()
    assert apply_asset_form(asset, _form(custom_legacy_ref="changed"), db, settings) == []  # not required, not read
    assert asset.attributes["custom"] == {"legacy_ref": "L-1"}


def test_custom_values_live_beside_connector_attributes(db, settings, make_asset):
    _field(db, "Rack", "text")
    asset = make_asset(name="Server", attributes={"field_sources": {"os_name": "defender"}})
    assert apply_asset_form(asset, _form(custom_rack="R1", os_name="Windows 11"), db, settings) == []
    assert asset.attributes["custom"] == {"rack": "R1"}
    assert "field_sources" in asset.attributes


# ---------------------------------------------------------------------- audit, conversion
def test_audit_diff_names_each_custom_field(db, settings, make_asset):
    _field(db, "Rack", "text")
    _field(db, "Approved", "checkbox")
    asset = make_asset(name="Server")
    before = asset_snapshot(asset)
    assert apply_asset_form(asset, _form(custom_rack="R1", custom_approved="on"), db, settings) == []
    changes = diff(before, asset_snapshot(asset))
    assert changes["custom.rack"] == [None, "R1"] and changes["custom.approved"] == [None, True]
    assert "attributes" not in changes  # the custom values are not repeated inside the blob


def test_form_display_and_csv_conversion(db):
    pat = _person(db, "Pat")
    number = _field(db, "Count", "number")
    when = _field(db, "Due", "date")
    tick = _field(db, "Ticked", "checkbox")
    person = _field(db, "Approver", "person")
    yn = _field(db, "Encrypted", "yes_no_unknown")
    assert cf.to_form_value(number, 3.0) == "3" and cf.to_form_value(number, 2.5) == "2.5"
    assert cf.to_form_value(tick, True) == "on" and cf.to_form_value(tick, None) == ""
    assert cf.display_value(db, when, "2027-02-08") == "8 Feb 2027"
    assert cf.display_value(db, person, pat.id) == "Pat"
    assert cf.display_value(db, person, 99999) == "Unknown person (#99999)"
    assert cf.display_value(db, yn, "no") == "No" and cf.display_value(db, tick, True) == "Yes"
    assert cf.to_csv_value(db, person, pat.id) == "pat@example.test"
    assert cf.from_csv_value(db, person, "PAT@example.test") == (str(pat.id), None)
    assert cf.from_csv_value(db, person, "nobody@example.test")[1] == "Approver: 'nobody@example.test' is not a known user."
    assert cf.from_csv_value(db, number, " 7 ") == ("7", None)


# ---------------------------------------------------------------------- queries and guards
def test_filter_clause_for_choice_yes_no_and_tick_box(db, make_asset):
    _field(db, "Rack", "choice", choices="A1\nA2")
    _field(db, "Encrypted", "yes_no_unknown")
    _field(db, "Spare", "checkbox")
    a = make_asset(name="A", attributes={"custom": {"rack": "A1", "encrypted": "yes", "spare": True}})
    b = make_asset(name="B", attributes={"custom": {"rack": "A2", "encrypted": "no"}})
    c = make_asset(name="C")

    def ids(key, value):
        return sorted(x.id for x in db.query(Asset).filter(cf.filter_clause(cf.get(db, key), value)).all())

    assert ids("rack", "A1") == [a.id]
    assert ids("encrypted", "no") == [b.id]
    assert ids("spare", "yes") == [a.id]
    assert ids("spare", "no") == sorted([b.id, c.id])
    assert ids("rack", "x' OR 1=1 --") == []


def test_delete_only_when_no_asset_has_a_value(db, make_asset):
    _field(db, "Rack", "text")
    asset = make_asset(name="Server", attributes={"custom": {"rack": "R1"}})
    assert cf.usage_counts(db) == {"rack": 1}
    with pytest.raises(cf.CustomFieldError, match="value on 1 asset"):
        cf.delete(db, "rack", ACTOR)
    asset.attributes = None
    db.commit()
    cf.delete(db, "rack", ACTOR)
    db.commit()
    assert db.get(CustomField, "rack") is None
    assert db.query(AuditEvent).filter_by(entity_type="custom_field", action="delete").count() == 1


def test_move_and_set_active(db):
    _field(db, "One", "text")
    _field(db, "Two", "text")
    assert cf.move(db, "one", "up", ACTOR) is False
    assert cf.move(db, "two", "up", ACTOR) is True
    assert [f.key for f in cf.definitions(db)] == ["two", "one"]
    assert cf.set_active(db, "one", False, ACTOR) is True
    assert cf.set_active(db, "one", False, ACTOR) is False
    assert [f.key for f in cf.active_fields(db)] == ["two"]


def test_a_person_named_in_a_custom_field_cannot_be_deleted(admin_client, db, make_asset):
    _field(db, "Approver", "person")
    pat = _person(db, "Pat")
    make_asset(name="Laptop", attributes={"custom": {"approver": pat.id}})
    response = admin_client.post(f"/people/{pat.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200 and "still referenced" in response.text
    assert db.get(User, pat.id) is not None
    assert cf.person_is_referenced(db, pat.id) and not cf.person_is_referenced(db, pat.id + 1000)


def test_custom_category_works_with_custom_fields(db, settings):
    cats.add(db, "Lab", "LAB", "", [], ACTOR)
    db.commit()
    _field(db, "Calibrated", "date", categories=["lab"], required=True)
    errors = apply_asset_form(Asset(asset_tag="LAB-000001"), _form(category="lab"), db, settings)
    assert errors == ["Calibrated is required."]
