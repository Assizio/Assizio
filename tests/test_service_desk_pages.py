"""Selecting records and sending them to the service desk (#266; docs/NOTES-NOTIFY-SPEC.md X3, calls 16 to 22): the list
selection, the compose, preview and confirm pages, the Open request chips, bulk tags and export, and the Admins' service
desk page.

The router is app/collaboration/routes/service_desk.py. Until the release owner adds ``service_desk`` to ROUTER_MODULES, the app
fixture here includes it, and the whole-app route rules from tests/test_route_security.py run over it too.
"""
from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import AuditEvent, Asset, CustomRole, SendTemplate, ServiceDeskAddress, ServiceRequest, ServiceRequestItem, User
from app.collaboration.routes import service_desk as desk_routes
from app.collaboration.services import comments, selection, service_desk
from app.platform.services import mail
from app.register.services import tags
from tests.conftest import _test_router
from tests.html_query import one, text
from tests.test_confirmation_foundation import ACTOR, _user
from tests.test_notes_notify_foundation import _custom
from tests.test_route_security import (  # noqa: F401 - the whole-app rules, run over this router as well
    test_every_non_public_route_has_an_auth_dependency,
    test_every_protected_route_refuses_anonymous_callers,
    test_every_state_changing_route_has_the_csrf_dependency,
    test_every_state_changing_route_rejects_a_missing_csrf_token,
)
from tests import paid_rows

NOW = datetime(2026, 12, 5, 12, 0)
DESK = "desk@example.org"


@pytest.fixture()
def app(settings):
    """The register app with this router included (until ROUTER_MODULES names it)."""
    from app.main import create_app

    application = create_app(settings)
    application.include_router(_test_router)
    application.include_router(desk_routes.router)
    engine = application.state.engine
    yield application
    engine.dispose()


@pytest.fixture()
def sent(monkeypatch):
    """Captures every message the service desk sends; nothing leaves the test."""
    out = []

    def fake(db, encryption_key, key, message, actor, config=None):
        out.append(message)
        return mail.SendResult(True, None, None)

    monkeypatch.setattr(mail, "send_message", fake)
    return out


@pytest.fixture()
def world(db, make_asset, make_contract):
    people = {role: _user(db, f"{role}@example.test", role) for role in ("viewer", "editor", "staff")}
    people["admin"] = db.query(User).filter_by(email="admin@example.test").one()  # the bootstrap Admin
    laptop = make_asset(name="Laptop <b>one</b>", category="hardware")
    server = make_asset(name="Server two", category="hardware")
    spreadsheet = make_asset(name="=SUM(1) risk", category="hardware")
    servers = tags.create_tag(db, "Servers", ACTOR)
    other = tags.create_tag(db, "Other", ACTOR)
    db.commit()
    assert tags.apply_form_tags(db, server, "Servers") == []
    db.commit()
    limited = _user(db, "limited@example.test", "editor")
    paid_rows.set_limits(db, [servers.id], ACTOR, user=limited)
    db.commit()
    people["limited"] = limited
    subject = _user(db, "subject@example.test", "viewer")
    contract = make_contract(name="Support <i>deal</i>", kind="subscription")
    desk = service_desk.add_address(db, DESK, "Service desk", ACTOR)
    db.commit()
    return {"people": people, "laptop": laptop, "server": server, "spreadsheet": spreadsheet, "servers": servers,
            "other": other, "subject": subject, "contract": contract, "desk": desk}


@pytest.fixture()
def clients(app, world):
    """Signed-in clients by role. Each carries its CSRF token as ``csrf_token``."""
    out = {}
    for role, person in world["people"].items():
        out[role] = _client(app, person)
    return out


def _client(app, person) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{person.id}")
    assert response.status_code == 200, response.text
    client.csrf_token = response.json()["csrf"]
    client.worker_runs = True  # #489: the worker takes the queued mails right after a confirm, as it would within seconds
    post = client.post

    def post_then_work(url, *args, **kwargs):
        result = post(url, *args, **kwargs)
        if client.worker_runs and url == "/send/confirm":
            from app import worker

            worker.run_pending(app, "test-worker")
        return result

    client.post = post_then_work
    return client


def _f(client, **fields) -> dict:
    """A form with the client's CSRF token; list values stay lists."""
    return {**fields, "csrf_token": client.csrf_token}


def _send_form(client, world, **extra) -> dict:
    base = {"kind": "asset", "query": "", "ids": [str(world["laptop"].id), str(world["server"].id)],
            "recipient": [str(world["desk"].id)], "template": "", "subject": "Please review",
            "text": "Look at these", "mode": "one", "nonce": uuid.uuid4().hex}
    base.update(extra)
    return _f(client, **base)


def _table_rows(text: str) -> list[list[str]]:
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    return rows


def _post_form(page, action):
    return one(document_fromstring(page).xpath("//form[@method='post'][@action=$url]", url=action), action)


def _hidden_value(form, name):
    field = one(form.xpath(".//*[@name=$key]", key=name), name)
    assert field.tag == "input" and field.get("type") == "hidden" and "disabled" not in field.attrib
    assert field.get("value")
    return field.get("value")


def _selection_form(page, path):
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@method='get'][@action=$url][.//input[@name='ids']]", url=path), path)
    boxes = form.xpath(".//tbody/tr/td//input[@name='ids'][@type='checkbox']")
    assert boxes and all(box.get("value") and "disabled" not in box.attrib for box in boxes)
    return form


def _assert_no_selection(page):
    assert page.status_code == 200
    assert 'name="ids"' not in page.text
    assert not document_fromstring(page.text).xpath("//*[@name='ids']")


# --------------------------------------------------------------------------- selection and send

def test_the_selection_goes_through_compose_preview_and_confirm_to_one_email(app, db, world, sent, clients):
    editor = clients["editor"]
    page = editor.post("/send", data=_f(editor, kind="asset", query="",
                                        ids=[str(world["laptop"].id), str(world["server"].id)]))
    assert page.status_code == 200 and "Preview email" in page.text
    form = _post_form(page.text, "/send/preview")
    recipient = one(form.xpath(".//input[@type='checkbox'][@name='recipient'][@value=$desk]",
                               desk=str(world["desk"].id)), "desk recipient")
    assert DESK in text(one(recipient.xpath("ancestor::label"), "desk label"))
    preview = editor.post("/send/preview", data=_send_form(editor, world))
    assert preview.status_code == 200 and "What the service desk will get" in preview.text
    assert "Laptop &lt;b&gt;one&lt;/b&gt;" in preview.text and "<b>one</b>" not in preview.text
    assert sent == []  # a preview sends nothing
    confirmed = editor.post("/send/confirm", data=_send_form(editor, world))
    assert confirmed.status_code == 200 and "Request " in confirmed.text
    assert len(sent) == 1
    message = sent[0]
    assert message.to == DESK and message.subject == "Please review"
    assert "Laptop &lt;b&gt;one&lt;/b&gt;" in message.html and "<b>one</b>" not in message.html
    assert "Server two" in message.text and "Laptop <b>one</b>" in message.text  # the plain part carries the text
    db.expire_all()
    request = db.query(ServiceRequest).one()
    assert db.query(ServiceRequestItem).filter_by(request_id=request.id).count() == 2
    events = db.query(AuditEvent).filter(AuditEvent.action == "send").all()
    assert sorted(e.entity_id for e in events) == sorted([world["laptop"].id, world["server"].id])
    assert all(f"request {request.id}" in e.summary for e in events)


def test_one_email_per_record_when_asked(db, world, sent, clients):
    editor = clients["editor"]
    editor.post("/send/confirm", data=_send_form(editor, world, mode="each"))
    assert len(sent) == 2
    assert all(m.subject.startswith("Please review (") for m in sent)
    db.expire_all()
    assert {e.entity_id for e in db.query(AuditEvent).filter(AuditEvent.action == "send")} == {
        world["laptop"].id, world["server"].id}


def test_a_recipient_ticked_many_times_is_sent_to_once(db, world, sent, clients):
    editor = clients["editor"]
    desk = str(world["desk"].id)
    editor.post("/send/confirm", data=_send_form(editor, world, recipient=[desk] * 50, mode="each"))
    assert len(sent) == 2  # two records, one address: not 100
    db.expire_all()
    assert db.query(ServiceRequest).one().recipients == [DESK]


def test_one_send_may_not_make_more_emails_than_the_cap(db, world, sent, clients, monkeypatch):
    monkeypatch.setattr(service_desk, "MAX_EMAILS", 1)
    editor = clients["editor"]
    response = editor.post("/send/confirm", data=_send_form(editor, world, mode="each"))
    assert response.status_code == 200 and "more than 1 emails" in response.text
    assert sent == []
    db.expire_all()
    assert db.query(ServiceRequest).count() == 0


def test_the_email_log_is_not_purged_on_every_send():
    import inspect

    assert "purge_log" not in inspect.getsource(mail.send_message)


def test_the_asset_table_carries_the_register_link_in_the_address_column(world):
    rows = service_desk.table("asset", [world["laptop"]], "https://register.example/")
    assert rows[0][-1] == "Address"
    assert rows[1][-1] == f"https://register.example/assets/{world['laptop'].id}"
    assert service_desk.table("asset", [world["laptop"]])[1][-1] == ""


def test_all_matching_reruns_the_filter_and_ignores_posted_ids(db, world, sent, clients):
    editor = clients["editor"]
    response = editor.post("/send/confirm", data=_f(
        editor, kind="asset", query="q=Laptop", all_matching="1", ids=[str(world["server"].id)],
        recipient=[str(world["desk"].id)], template="", subject="Matching", text="Only laptops", mode="one", nonce=uuid.uuid4().hex))
    assert response.status_code == 200
    assert len(sent) == 1 and "Laptop &lt;b&gt;one&lt;/b&gt;" in sent[0].html
    assert "Server two" not in sent[0].html  # a posted id outside the filter is never sent


def test_all_matching_on_people_and_contracts_reruns_their_own_lists(db, world, sent, clients):
    editor = clients["editor"]
    editor.post("/send/confirm", data=_f(
        editor, kind="person", query="q=subject", all_matching="1", ids=[str(world["people"]["editor"].id)],
        recipient=[str(world["desk"].id)], template="", subject="People", text="Matching", mode="one", nonce=uuid.uuid4().hex))
    assert len(sent) == 1 and "Subject" in sent[0].html and "Editor" not in sent[0].html
    editor.post("/send/confirm", data=_f(
        editor, kind="contract", query="q=Support", all_matching="1", ids=[str(world["spreadsheet"].id)],
        recipient=[str(world["desk"].id)], template="", subject="Contracts", text="Matching", mode="one", nonce=uuid.uuid4().hex))
    assert len(sent) == 2 and "Support &lt;i&gt;deal&lt;/i&gt;" in sent[1].html and "SUM" not in sent[1].html


def test_a_limited_person_sends_only_what_their_tags_allow(db, world, sent, clients):
    limited = clients["limited"]
    page = limited.post("/send", data=_f(limited, kind="asset", query="",
                                         ids=[str(world["laptop"].id), str(world["server"].id)]))
    assert page.status_code == 200
    assert "1 record you cannot see was left out." in page.text
    doc = document_fromstring(page.text)
    heading = one([h for h in doc.iter("h2") if text(h) == "Records"], "Records heading")
    # Keep the entire raw response from this line onwards, including attributes and comments after the table.
    assert "Laptop" not in page.text.split("\n", heading.sourceline - 1)[-1]
    records = one(heading.xpath("following::table[caption[normalize-space(.)='Records in this email']]"), "records")
    assert "Laptop" not in text(records)
    limited.post("/send/confirm", data=_send_form(limited, world, ids=[str(world["laptop"].id)]))
    assert sent == []  # the laptop is outside the limit: nothing to send


def test_a_selection_with_nothing_visible_goes_back_to_the_list_with_a_message(db, world, sent, clients):
    limited = clients["limited"]
    response = limited.post("/send", data=_f(limited, kind="asset", query="", ids=[str(world["laptop"].id)]))
    assert response.status_code == 303 and response.headers["location"] == "/assets"
    assert sent == []


def test_recipients_come_only_from_the_list(db, world, sent, clients):
    editor = clients["editor"]
    for bad in (["999999"], [DESK], ["not-a-number"]):
        response = editor.post("/send/preview", data=_send_form(editor, world, recipient=bad))
        assert response.status_code == 200 and "Choose recipients from the list." in response.text
    response = editor.post("/send/confirm", data=_send_form(editor, world, recipient=["999999"]))
    assert response.status_code == 200 and "Choose recipients from the list." in response.text
    assert sent == []


def test_a_subject_with_a_line_break_is_refused_not_stripped(db, world, sent, clients):
    editor = clients["editor"]
    for subject in ("Please review\r\nBcc: x@evil.test", "Line\nbreak", "tab\there"):
        response = editor.post("/send/preview", data=_send_form(editor, world, subject=subject))
        assert response.status_code == 200 and "one line of at most 200 characters" in response.text
    response = editor.post("/send/confirm", data=_send_form(editor, world, subject="Hi\r\nBcc: x@evil.test"))
    assert "one line of at most 200 characters" in response.text
    assert sent == []


def test_the_text_and_the_header_values_are_escaped_in_the_email(db, world, sent, clients):
    editor = clients["editor"]
    editor.post("/send/confirm", data=_send_form(editor, world, text="Check <script>x</script>"))
    assert len(sent) == 1
    assert "&lt;script&gt;x&lt;/script&gt;" in sent[0].html and "<script>x" not in sent[0].html
    assert "\r" not in sent[0].subject and "\n" not in sent[0].subject


def test_viewers_staff_and_a_custom_role_without_the_action_are_refused(app, db, world, clients):
    viewer, staff = clients["viewer"], clients["staff"]
    assert viewer.post("/send", data=_f(viewer, kind="asset", ids=["1"])).status_code == 403
    assert staff.post("/send", data=_f(staff, kind="asset", ids=["1"])).status_code == 403
    assert viewer.post("/bulk/tags?op=add", data=_f(viewer, kind="asset", ids=["1"], tag="1")).status_code == 403
    assert clients["editor"].get("/admin/service-desk").status_code == 403
    no_action = _custom(db, "Asset editor", {"areas": {"assets": "edit"}})
    client = _client(app, no_action)
    assert client.post("/send", data=_f(client, kind="asset", ids=["1"])).status_code == 403
    sender = _custom(db, "Sender", {"areas": {"assets": "edit"}, "actions": ["send_records"]})
    client = _client(app, sender)
    assert client.post("/send", data=_f(client, kind="asset", ids=[str(world["laptop"].id)])).status_code == 200


def test_no_address_says_an_admin_must_add_one(app, db, world, clients):
    db.query(ServiceDeskAddress).delete()
    db.commit()
    editor = clients["editor"]
    page = editor.post("/send", data=_f(editor, kind="asset", query="", ids=[str(world["laptop"].id)]))
    assert "An Admin must add one" in page.text and "/admin/service-desk" not in page.text
    admin = clients["admin"]
    page = admin.post("/send", data=_f(admin, kind="asset", query="", ids=[str(world["laptop"].id)]))
    links = document_fromstring(page.text).xpath("//a[@href='/admin/service-desk']")
    assert any(text(link) == "Add a service desk address" for link in links)


def test_use_this_template_fills_the_subject_and_text(db, world, clients):
    editor = clients["editor"]
    page = editor.post("/send", data=_f(editor, kind="asset", query="", ids=[str(world["laptop"].id),
                                                                              str(world["server"].id)],
                                         template="review", apply_template="1", subject="", text="",
                                         recipient=[str(world["desk"].id)], recipients_posted="1"))
    assert page.status_code == 200
    form = _post_form(page.text, "/send/preview")
    subject = one(form.xpath(".//input[@name='subject'][@type='text']"), "subject")
    assert subject.get("value") == "Please review 2 records"
    assert "Sent by Editor." in text(one(form.xpath(".//textarea[@name='text']"), "message"))
    assert "Sent by Editor." in page.text


def test_the_people_and_contracts_selections_send_their_own_records(db, world, sent, clients):
    editor = clients["editor"]
    people = editor.get("/people")
    assert people.status_code == 200
    _selection_form(people.text, "/people")
    response = editor.post("/send/confirm", data=_send_form(editor, world, kind="person",
                                                             ids=[str(world["subject"].id)], subject="Leavers",
                                                             text="Still held"))
    assert response.status_code == 200 and len(sent) == 1
    assert sent[0].subject == "Leavers" and "Still held" in sent[0].text
    assert sent[0].to == DESK
    contracts = editor.get("/contracts")
    assert contracts.status_code == 200
    _selection_form(contracts.text, "/contracts")
    export = editor.post("/bulk/export", data=_f(editor, kind="contract", query="",
                                                  ids=[str(world["contract"].id)]))
    assert export.status_code == 200
    assert export.text.splitlines()[0].endswith("Discussion")
    assert "Support <i>deal</i>" in export.text


# --------------------------------------------------------------------------- request chips and references

def test_the_request_chip_shows_and_closes(app, db, world, sent, clients):
    editor = clients["editor"]
    editor.post("/send/confirm", data=_send_form(editor, world))
    db.expire_all()
    request = db.query(ServiceRequest).one()
    laptop = world["laptop"]
    response = editor.post(f"/service-requests/{request.id}/reference",
                           data=_f(editor, reference="INC-1234", next=f"/assets/{laptop.id}"))
    assert response.status_code == 303 and response.headers["location"] == f"/assets/{laptop.id}"
    db.expire_all()
    assert db.get(ServiceRequest, request.id).ticket_reference == "INC-1234"
    user = db.query(User).filter_by(email="editor@example.test").one()
    chips = selection.request_chips(db, user, "asset", laptop.id, f"/assets/{laptop.id}")
    template = app.state.templates.env.get_template("_request_chips.html")
    html = template.render(**chips, csrf_token=editor.csrf_token)
    assert "Open request" in html and "INC-1234" in html and DESK in html and "Close request" in html
    assert "No ticket reference yet" not in html
    item = db.query(ServiceRequestItem).filter_by(request_id=request.id, asset_id=laptop.id).one()
    item.outcome = "present"
    db.commit()
    html = template.render(**selection.request_chips(db, user, "asset", laptop.id, "/assets/1"),
                           csrf_token=editor.csrf_token)
    assert "still present" in html
    response = editor.post(f"/service-requests/{request.id}/close", data=_f(editor, next="//evil.test"))
    assert response.status_code == 303 and response.headers["location"] == "/"
    db.expire_all()
    assert db.get(ServiceRequest, request.id).closed_at is not None
    chips = selection.request_chips(db, user, "asset", laptop.id, "/assets/1")
    assert chips["request_chips"] == []
    assert "Open request" not in template.render(**chips, csrf_token="")


def test_a_viewer_sees_the_chip_but_no_forms(app, db, world, sent, clients):
    clients["editor"].post("/send/confirm", data=_send_form(clients["editor"], world))
    db.expire_all()
    viewer = db.query(User).filter_by(email="viewer@example.test").one()
    chips = selection.request_chips(db, viewer, "asset", world["laptop"].id, "/assets/1")
    html = app.state.templates.env.get_template("_request_chips.html").render(**chips, csrf_token="")
    assert "Open request" in html and "Close request" not in html and "/reference" not in html


# --------------------------------------------------------------------------- bulk tags and export

def test_bulk_tags_add_and_remove_are_audited_and_stay_in_scope(db, world, clients):
    editor = clients["editor"]
    laptop, server = world["laptop"], world["server"]
    other = world["other"]

    def submit(op):
        payload = _f(editor, kind="asset", query="", ids=[str(laptop.id)], tag=str(other.id))
        preview = editor.post(f"/bulk/tags?op={op}", data=payload)
        assert preview.status_code == 200 and "1 of 1 selected assets will change" in preview.text
        form = _post_form(preview.text, f"/bulk/tags?op={op}")
        payload["confirmation"] = _hidden_value(form, "confirmation")
        assert re.fullmatch("[a-f0-9]+", payload["confirmation"])
        db.expire_all()
        assert (other.id in {t for t, r in tags.tag_rows(db, laptop.id)}) == (op == "remove")
        return editor.post(f"/bulk/tags?op={op}", data=payload)

    response = submit("add")
    assert response.status_code == 303 and response.headers["location"] == "/assets"
    db.expire_all()
    assert other.id in {t for t, r in tags.tag_rows(db, laptop.id)}
    event = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=laptop.id, action="update").all()
    assert any("Tag Other added" in e.summary for e in event)
    assert submit("remove").status_code == 303
    db.expire_all()
    assert other.id not in {t for t, r in tags.tag_rows(db, laptop.id)}


def test_a_limited_person_cannot_add_outside_the_limit_or_drop_the_last_limit_tag(db, world, clients):
    limited = clients["limited"]
    server, servers, other = world["server"], world["servers"], world["other"]
    limited.post("/bulk/tags?op=add", data=_f(limited, kind="asset", query="", ids=[str(server.id)],
                                              tag=str(other.id)))
    db.expire_all()
    assert other.id not in {t for t, r in tags.tag_rows(db, server.id)}
    limited.post("/bulk/tags?op=remove", data=_f(limited, kind="asset", query="", ids=[str(server.id)],
                                                 tag=str(servers.id)))
    db.expire_all()
    assert servers.id in {t for t, r in tags.tag_rows(db, server.id)}  # keeps at least one limit tag


def test_bulk_export_carries_the_discussion_and_neutralises_formulas(db, world, clients):
    editor = clients["editor"]
    laptop, spreadsheet = world["laptop"], world["spreadsheet"]
    author = db.query(User).filter_by(email="editor@example.test").one()
    kept = comments.add(db, author, "asset", laptop.id, "Please check the screen", now=NOW)
    gone = comments.add(db, author, "asset", laptop.id, "Taken back", now=NOW)
    db.commit()
    comments.delete(db, db.query(User).filter_by(email="admin@example.test").one(), gone.id)
    db.commit()
    response = editor.post("/bulk/export", data=_f(editor, kind="asset", query="",
                                                   ids=[str(laptop.id), str(spreadsheet.id)]))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    rows = _table_rows(response.text)
    header = rows[0]
    assert header[-1] == "Discussion"
    by_name = {row[header.index("name")]: row for row in rows[1:]}
    assert "Editor: Please check the screen" in by_name["Laptop <b>one</b>"][-1]
    assert "Taken back" not in response.text and "comment removed" not in response.text
    assert by_name["'=SUM(1) risk"][header.index("name")] == "'=SUM(1) risk"  # neutralised like the other exports
    assert kept.id and db.get(type(kept), kept.id) is not None


# --------------------------------------------------------------------------- the list markup

def test_the_asset_list_shows_the_selection_to_editors_and_not_to_viewers(app, db, world, clients):
    editor = clients["editor"].get("/assets")
    assert editor.status_code == 200
    form = _selection_form(editor.text, "/assets")
    select = one(form.xpath(".//label[.//input[@name='select_page'][@type='checkbox']]"), "page selection")
    assert text(select) == "Select all on this page"
    assert "Send email" in editor.text and "Export selection" in editor.text
    for op, caption in (("add", "Add tag"), ("remove", "Remove tag")):
        buttons = form.xpath(".//button[@type='submit'][@formmethod='post'][@formaction=$url]",
                             url=f"/bulk/tags?op={op}")
        assert text(one(buttons, caption)) == caption
    assert "onclick" not in editor.text and "onchange" not in editor.text and "<style" not in editor.text
    viewer = clients["viewer"].get("/assets")
    _assert_no_selection(viewer)
    assert "Send email" not in viewer.text


def test_the_select_buttons_are_plain_gets_that_redirect_to_a_list_address(app, db, world, clients):
    editor = clients["editor"]
    page = editor.get("/assets", params={"query": "q=Laptop", "select": "page", "select_page": "1",
                                         "ids": str(world["laptop"].id)})
    assert page.status_code == 303
    assert page.headers["location"].startswith("/assets?") and "select_page=1" in page.headers["location"]
    assert "q=Laptop" in page.headers["location"]
    shown = editor.get(page.headers["location"])
    assert shown.status_code == 200
    form = _selection_form(shown.text, "/assets")
    assert form.xpath(".//input[@name='ids'][@type='checkbox'][@checked]/@value") == [str(world["laptop"].id)]
    matching = editor.get("/assets", params={"query": "q=Laptop", "all_matching": "1"})
    assert matching.status_code == 303 and "all_matching=1" in matching.headers["location"]
    shown = editor.get(matching.headers["location"])
    assert "All 1 matching are selected." in shown.text
    assert "csrf" not in matching.headers["location"]  # the CSRF token never rides on a GET


def test_the_people_and_contracts_lists_offer_the_selection_to_senders_only(app, db, world, clients):
    _selection_form(clients["editor"].get("/people").text, "/people")
    _assert_no_selection(clients["viewer"].get("/people"))
    _selection_form(clients["admin"].get("/contracts").text, "/contracts")
    _assert_no_selection(clients["viewer"].get("/contracts"))


# --------------------------------------------------------------------------- Admins' page

def test_the_admin_page_adds_and_removes_addresses_and_templates(db, world, clients):
    admin = clients["admin"]
    page = admin.get("/admin/service-desk")
    assert page.status_code == 200 and DESK in page.text and "Review these records" in page.text
    assert "/admin/service-desk/templates/review/" not in page.text  # built-in templates are read-only
    response = admin.post("/admin/service-desk/addresses/add", data=_f(admin, address="team@example.org",
                                                                       label="Team"))
    assert response.status_code == 303
    db.expire_all()
    team = db.query(ServiceDeskAddress).filter_by(address="team@example.org").one()
    bad = admin.post("/admin/service-desk/addresses/add", data=_f(admin, address="a@example.org\r\nBcc: x@y.test",
                                                                  label="Bad"))
    assert bad.status_code == 200 and "Enter a plain email address." in bad.text
    admin.post(f"/admin/service-desk/addresses/{team.id}/remove", data=_f(admin))
    db.expire_all()
    assert db.query(ServiceDeskAddress).filter_by(address="team@example.org").count() == 0
    admin.post("/admin/service-desk/templates/add", data=_f(admin, name="Quarterly", subject="Check {count}",
                                                            text="Please check"))
    db.expire_all()
    custom_id = db.query(SendTemplate).filter_by(name="Quarterly").one().id
    admin.post(f"/admin/service-desk/templates/{custom_id}/edit", data=_f(admin, name="Quarterly review",
                                                                          subject="Check {count}", text="Again"))
    db.expire_all()
    assert db.get(SendTemplate, custom_id).name == "Quarterly review"
    admin.post(f"/admin/service-desk/templates/{custom_id}/remove", data=_f(admin))
    db.expire_all()
    assert db.get(SendTemplate, custom_id) is None
    gone = admin.post(f"/admin/service-desk/templates/{custom_id}/remove", data=_f(admin))
    assert gone.status_code == 303


def test_the_admin_summary_reads_first_and_each_edit_page_holds_one_form(db, world, clients):
    admin = clients["admin"]
    admin.post("/admin/service-desk/templates/add", data=_f(admin, name="Quarterly", subject="Check {count}",
                                                            text="Please check"))
    db.expire_all()
    custom_id = db.query(SendTemplate).filter_by(name="Quarterly").one().id
    summary = document_fromstring(admin.get("/admin/service-desk").text)
    hrefs = {a.get("href") for a in summary.xpath("//a")}
    assert {"/admin/service-desk/addresses/add", "/admin/service-desk/templates/add",
            f"/admin/service-desk/templates/{custom_id}/edit"} <= hrefs
    assert not summary.xpath("//input[@name='address'] | //textarea | //input[@name='subject']")
    for url, action in (("/admin/service-desk/addresses/add", "/admin/service-desk/addresses/add"),
                        ("/admin/service-desk/templates/add", "/admin/service-desk/templates/add"),
                        (f"/admin/service-desk/templates/{custom_id}/edit",
                         f"/admin/service-desk/templates/{custom_id}/edit")):
        page = document_fromstring(admin.get(url).text)
        assert len(page.xpath("//form[@action=$a]", a=action)) == 1
        form = page.xpath("//form[@action=$a]", a=action)[0]
        assert [b.text_content().strip() for b in form.xpath(".//button[@type='submit']")] == ["Save changes"]
        assert form.xpath(".//a[@href='/admin/service-desk' and contains(., 'Cancel')]")
    assert "Quarterly" in admin.get(f"/admin/service-desk/templates/{custom_id}/edit").text
    assert admin.get("/admin/service-desk/templates/99999/edit", follow_redirects=False).status_code == 303


def test_a_refused_admin_change_shows_the_edit_page_with_what_was_typed(db, world, clients):
    admin = clients["admin"]
    bad = admin.post("/admin/service-desk/addresses/add", data=_f(admin, address="a@example.org\r\nBcc: x@y.test",
                                                                  label="Bad label"))
    assert bad.status_code == 200 and "The address was not saved." in bad.text and "Bad label" in bad.text
    assert "Save changes" in bad.text
    refused = admin.post("/admin/service-desk/templates/add", data=_f(admin, name="", subject="S", text="Typed text"))
    assert refused.status_code == 200 and "The template was not saved." in refused.text
    assert "Typed text" in refused.text and "Save changes" in refused.text


def test_the_admin_page_is_not_for_editors_and_custom_roles(app, db, clients):
    assert clients["editor"].get("/admin/service-desk").status_code == 403
    assert clients["editor"].post("/admin/service-desk/addresses/add", data=_f(clients["editor"],
                                                                              address="x@example.org")).status_code == 403


# --------------------------------------------------------------------------- JavaScript off

def test_every_field_of_the_compose_form_has_a_label(clients, world):
    """The keyboard probe's label rule, checked on the markup: each visible field has a label for its id."""
    editor = clients["editor"]
    page = editor.post("/send", data=_f(editor, kind="asset", query="", ids=[str(world["laptop"].id)])).text
    form = _post_form(page, "/send/preview")
    fields = form.xpath(".//input | .//select | .//textarea")
    visible = [field for field in fields if field.get("type") not in ("hidden", "submit")]
    assert len(visible) >= 5
    choices = [field for field in visible if field.get("name") in ("recipient", "mode")]
    assert len(choices) == 3
    wrapped = {}
    for field in choices:
        label = one(field.xpath("ancestor::label"), "wrapped choice")
        assert field.tag == "input" and "check" in label.classes and label.xpath(".//input") == [field]
        assert "for" not in label.attrib or label.get("for") == field.get("id")
        wrapped[field.get("name"), field.get("type"), field.get("value")] = text(label)
    assert wrapped == {
        ("recipient", "checkbox", str(world["desk"].id)): f"Service desk {DESK}",
        ("mode", "radio", "one"): "One email for all the records",
        ("mode", "radio", "each"): "One email for each record",
    }
    captions = {"template": "Template", "subject": "Subject", "text": "Text"}
    for field in visible:
        field_id = field.get("id")
        if field_id:
            assert form.xpath("//*[@id=$key]", key=field_id) == [field], field_id
        if field in choices:
            continue
        assert field_id, field.get("name")
        label = one(form.xpath(".//label[@for=$key]", key=field_id), field_id)
        assert text(label), field_id
        if field.get("name") in captions:
            assert text(label) == captions[field.get("name")]


def test_the_compose_flow_works_with_plain_forms_only(clients, world, sent):
    """Every step is a plain POST form with the CSRF token in the form: no script is needed to send."""
    editor = clients["editor"]
    page = editor.post("/send", data=_f(editor, kind="asset", query="", ids=[str(world["laptop"].id)]))
    form = _post_form(page.text, "/send/preview")
    assert _hidden_value(form, "csrf_token") == editor.csrf_token
    preview = one(form.xpath(".//button[@type='submit'][not(@formaction)]"), "preview submit")
    assert text(preview) == "Preview email"
    assert editor.post("/send/confirm", data=_send_form(editor, world, ids=[str(world["laptop"].id)])).status_code \
        == 200
    assert len(sent) == 1


# --------------------------------------------------------------------------- #343 who may touch a request

def test_only_someone_who_can_see_every_record_may_set_the_reference_or_close(app, db, world, sent, clients):
    clients["editor"].post("/send/confirm", data=_send_form(clients["editor"], world))
    db.expire_all()
    request = db.query(ServiceRequest).one()  # holds the laptop (outside the limit) and the server
    for role in ("limited", "viewer"):
        who = clients[role]
        who.post(f"/service-requests/{request.id}/reference", data=_f(who, reference="HACK-1", next="/"))
        who.post(f"/service-requests/{request.id}/close", data=_f(who, next="/"))
    db.expire_all()
    row = db.get(ServiceRequest, request.id)
    assert not row.ticket_reference and row.closed_at is None
    with pytest.raises(service_desk.SendError):
        service_desk.set_reference(db, world["people"]["limited"], request.id, "HACK-2")
    with pytest.raises(service_desk.SendError):
        service_desk.close(db, world["people"]["limited"], request.id)
    service_desk.set_reference(db, world["people"]["editor"], request.id, "INC-9")
    assert db.get(ServiceRequest, request.id).ticket_reference == "INC-9"


def test_a_custom_role_without_send_records_cannot_close_a_request(db, world, sent, clients):
    clients["editor"].post("/send/confirm", data=_send_form(clients["editor"], world))
    db.expire_all()
    request = db.query(ServiceRequest).one()
    custom = _custom(db, "Plain", {"areas": {"assets": "edit"}})
    with pytest.raises(service_desk.SendError):
        service_desk.close(db, custom, request.id)


# --------------------------------------------------------------------------- #489 the nonce and the queued mails

def test_the_preview_carries_a_one_time_nonce_and_a_second_confirm_sends_nothing(db, world, sent, clients):
    editor = clients["editor"]
    preview = editor.post("/send/preview", data=_send_form(editor, world))
    confirm = _post_form(preview.text, "/send/confirm")
    form = _send_form(editor, world)
    form["nonce"] = _hidden_value(confirm, "nonce")
    first = editor.post("/send/confirm", data=form)
    assert first.status_code == 200 and len(sent) == 1 and "Emails" in first.text
    again = editor.post("/send/confirm", data=form)  # a double submit, or the form replayed
    assert again.status_code == 200 and "already sent" in again.text
    assert len(sent) == 1
    db.expire_all()
    assert db.query(ServiceRequest).count() == 1


def test_a_confirm_without_a_nonce_sends_nothing(db, world, sent, clients):
    editor = clients["editor"]
    form = _send_form(editor, world)
    del form["nonce"]
    response = editor.post("/send/confirm", data=form)
    assert response.status_code == 200 and "expired" in response.text
    assert sent == [] and db.query(ServiceRequest).count() == 0


def test_someone_elses_nonce_shows_nothing_of_their_request(db, world, sent, clients):
    editor = clients["editor"]
    editor.post("/send/confirm", data=_send_form(editor, world, nonce="shared-nonce"))
    admin = clients["admin"]
    response = admin.post("/send/confirm", data=_send_form(admin, world, nonce="shared-nonce"))
    assert "already been used" in response.text and len(sent) == 1


def test_the_confirm_page_says_the_emails_are_queued_until_the_worker_runs(db, world, sent, clients):
    editor = clients["editor"]
    editor.worker_runs = False
    response = editor.post("/send/confirm", data=_send_form(editor, world))
    assert response.status_code == 200 and "Queued" in response.text and sent == []
    db.expire_all()
    assert db.query(ServiceRequest).one().kind == "asset"


def test_a_huge_repetitive_posted_list_is_cut_before_it_is_deduplicated(db, world):
    """APPSEC-002: the old code tested each id against a list, so a long run of repeats was quadratic."""
    import time

    laptop = str(world["laptop"].id)
    start = time.monotonic()
    one = service_desk.reload(db, world["people"]["editor"], "asset", [laptop] * service_desk.RAW_ID_LIMIT)
    assert [a.id for a in one.records] == [world["laptop"].id]  # repeats count once
    with pytest.raises(service_desk.SendError):  # past the read limit nothing is processed at all
        service_desk.reload(db, world["people"]["editor"], "asset", [laptop] * (service_desk.RAW_ID_LIMIT + 1))
    with pytest.raises(service_desk.SendError):  # more than MAX_SELECTION different ids stops at once
        service_desk.reload(db, world["people"]["editor"], "asset", [str(i) for i in range(1, 3000)])
    assert time.monotonic() - start < 5


def test_the_discovered_bulk_ids_are_deduplicated_with_a_set_and_cut_at_the_page_size():
    import time

    from app.connectors.routes.integrations import DISCOVERED_PER_PAGE, _posted_ids

    start = time.monotonic()
    assert _posted_ids(["7," * 1_000_000]) == [7]
    many = _posted_ids([",".join(str(i % 400 + 1) for i in range(500_000))])
    assert many == list(range(1, DISCOVERED_PER_PAGE + 1))
    assert _posted_ids(["3, 1,3,x,2", "1,4"]) == [3, 1, 2, 4]  # order of first sight, junk dropped
    assert time.monotonic() - start < 5
