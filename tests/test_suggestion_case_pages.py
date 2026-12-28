"""Case pages, assignment and read-only access on an open repair."""
import pytest

from app.models import CaseEvent, User
from tests.test_suggestion_case_tag_limit import INBOX, _case, _client


@pytest.fixture
def repair(db, make_asset):
    return _case(db, make_asset(name="Loan laptop"), "Loan laptop")


def test_empty_inbox(admin_client):
    page = admin_client.get("/suggestions")
    assert page.status_code == 200
    assert "Nothing is waiting." in page.text


def test_assign_from_case_page(admin_client, db, repair):
    url = f"{INBOX}/{repair.id}"
    page = admin_client.get(f"{url}/update")
    assert page.status_code == 200
    assert repair.title in page.text and repair.rationale in page.text
    assert f'action="{url}/case"' in page.text
    answer = admin_client.post(f"{url}/case", data={
        "csrf_token": admin_client.csrf_token, "action": "assign", "revision": "0", "reason": "Arrange collection",
    })
    assert answer.status_code == 303
    db.refresh(repair)
    owner = db.get(User, repair.case_owner_id)
    assert owner.role == "admin" and repair.case_revision == 1
    assert db.query(CaseEvent).filter_by(suggestion_id=repair.id).one().actor == owner.email
    assert "Arrange collection" in admin_client.get("/suggestions").text


def test_viewer_cannot_open_or_submit_case_actions(app, db, repair):
    viewer = User(email="viewer@example.test", display_name="Viewer", role="viewer", is_active=True)
    db.add(viewer)
    db.commit()
    client = _client(app, viewer)
    url = f"{INBOX}/{repair.id}"
    for form in ("update", "ticket", "dismiss"):
        assert client.get(f"{url}/{form}").status_code == 403
    answer = client.post(f"{url}/case", data={
        "csrf_token": client.csrf_token, "action": "assign", "revision": "0", "reason": "Arrange collection",
    })
    assert answer.status_code == 403
    db.refresh(repair)
    assert repair.case_owner_id is None and repair.case_revision == 0
    assert not db.query(CaseEvent).filter_by(suggestion_id=repair.id).count()
