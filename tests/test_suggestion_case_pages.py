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


def test_failed_ticket_update_preserves_the_last_good_ticket(admin_client, db, repair):
    from lxml.html import document_fromstring

    url = f"{INBOX}/{repair.id}"
    fields = dict(csrf_token=admin_client.csrf_token, revision="0", reason="Help desk acknowledged",
                  action="ticket", reference="INC-377", url="https://desk.example.test/377",
                  owner="Repairs", state="pending", updated="2027-01-01T10:30")
    assert admin_client.post(url + "/case", data=fields).status_code == 303
    page = document_fromstring(admin_client.get(url + "/ticket?layout=split").text)
    form, = page.xpath("//details[@data-ticket-failure]/form")
    payload = dict(form.fields)
    assert payload["action"] == "ticket_failed" and payload["revision"] == "1"
    assert payload["layout"] == "split"
    payload["reason"] = "Desk unavailable"
    for reason in ("", " ", "x" * 301):
        admin_client.post(url + "/case", data={**payload, "reason": reason})
    assert db.query(CaseEvent).filter_by(suggestion_id=repair.id).count() == 1
    for _ in range(2):
        assert admin_client.post(form.get("action"), data=payload).status_code == 303
    db.refresh(repair)
    assert repair.case_revision == 2
    success, failed = db.query(CaseEvent).filter_by(suggestion_id=repair.id).order_by(CaseEvent.revision)
    assert success.ticket["reference"] == "INC-377" and failed.ticket is None
    assert failed.action == "ticket_failed" and failed.reason == "Desk unavailable"
    assert "INC-377" in admin_client.get(url + "/ticket").text
    assert "Desk unavailable" in admin_client.get("/suggestions").text
