"""Edges of notes, notifications and service desk sends that the mutation check asked for (docs/NOTES-NOTIFY-SPEC.md
calls 2, 17 and 19)."""
from __future__ import annotations

import pytest

from app.models import Asset
from app.collaboration.services import records, selection, service_desk
from tests.test_confirmation_foundation import ACTOR, _user


def test_staff_never_see_a_record_through_the_record_rules_even_their_own_asset(db, make_asset):
    staff = _user(db, "own.staff@example.test", "staff")
    asset = make_asset(name="Staff laptop")
    asset.owner_id = staff.id
    asset.assigned_user_id = staff.id
    db.commit()
    assert records.can_see(db, staff, "asset", asset.id) is False
    assert records.can_see(db, staff, "person", staff.id) is False


@pytest.mark.parametrize("label", ["Desk\r\nBcc: other@example.org", "Desk\nline", "Desk\x00"])
def test_a_service_desk_label_with_control_characters_is_refused(db, label):
    with pytest.raises(service_desk.SendError):
        service_desk.add_address(db, "desk@example.org", label, ACTOR)
    assert service_desk.addresses(db) == []


def test_all_matching_is_refused_above_the_cap(db, make_asset, monkeypatch):
    admin = _user(db, "cap.admin@example.test", "admin")
    for n in range(4):
        make_asset(name=f"Cap asset {n}")
    db.commit()
    assert len(selection.matching_ids(db, admin, "asset", "")) == db.query(Asset).count()
    monkeypatch.setattr(service_desk, "MAX_SELECTION", 3)
    with pytest.raises(service_desk.SendError, match="at most 3"):
        selection.matching_ids(db, admin, "asset", "")


def test_selection_ignores_unicode_digits_and_invalid_ids(db, make_asset):
    from starlette.datastructures import URL
    from starlette.requests import Request

    admin = _user(db, "sel.admin@example.test", "admin")
    asset = make_asset(name="Sel laptop")
    db.commit()

    def _req(query: str) -> Request:
        return Request({"type": "http", "method": "GET", "path": "/assets", "query_string": query.encode(),
                        "headers": []})

    redirect = selection.select_redirect(_req("query=&select=page&ids=%C2%B2&ids=1&ids=-1&ids=99999999999999"), "/assets")
    assert redirect is not None
    assert redirect.headers["location"] == "/assets?ids=1&select_page=1"

    state = selection.list_state(db, admin, "asset", _req("ids=%C2%B2&ids=1&ids=0&ids=99999999999999"), 1, "/assets")
    assert state is not None and state["ticked"] == {1}

    with pytest.raises(service_desk.SendError, match="Choose an available tag"):
        selection.change_tags(db, admin, [asset], "²", "add", ACTOR)
    with pytest.raises(service_desk.SendError, match="No such template"):
        selection.delete_template(db, "²", ACTOR)

