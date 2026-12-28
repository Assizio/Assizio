"""A failed settings submission gives the focus handler one summary with working links (#811)."""
import pytest
from lxml.html import document_fromstring

from app.collaboration.services import service_desk
from tests.form_checks import form_problems

ADDRESS = "/admin/service-desk/addresses/add"
TEMPLATE = "/admin/service-desk/templates/add"


@pytest.mark.parametrize("action, form, target", [
    ("/admin/checkout", {"terms": "x" * 20_001}, "terms"),
    ("/admin/checkout", {"reminder_days": "31"}, "reminder_days"),
    ("/admin/owner-confirmation", {"default_months": "61"}, "default_months"),
    (ADDRESS, {"address": "invalid"}, "sd-address"),
    (ADDRESS, {"address": "desk@example.org", "label": "Two\nlines"}, "sd-label"),
    (TEMPLATE, {"name": ""}, "tpl-name"),
    (TEMPLATE, {"name": "Support", "subject": ""}, "tpl-subject"),
    (TEMPLATE, {"name": "Support", "subject": "Check", "text": ""}, "tpl-text"),
])
def test_refused_settings_link_to_the_invalid_control(admin_client, action, form, target):
    page = action if action in (ADDRESS, TEMPLATE) else action + "/edit"
    opened = admin_client.get(page)
    assert opened.status_code == 200
    assert form_problems(opened.text, failed=False) == []

    refused = admin_client.post(action, data={"csrf_token": admin_client.csrf_token, **form})
    assert refused.status_code == 200
    assert form_problems(refused.text) == []
    doc = document_fromstring(refused.text)
    assert doc.xpath("//*[@id='form-errors']//a/@href") == ["#" + target]
    assert doc.xpath("//*[@aria-invalid='true']/@id") == [target]
    if action not in (ADDRESS, TEMPLATE):
        assert target + "-help" in doc.get_element_by_id(target).get("aria-describedby").split()


def test_refused_template_edit_keeps_the_form_and_links_to_the_subject(admin_client, db):
    template = service_desk.save_template(db, "Support", "Check", "Details", "admin@example.test")
    db.commit()
    action = f"/admin/service-desk/templates/{template.id}/edit"
    refused = admin_client.post(action, data={
        "csrf_token": admin_client.csrf_token, "name": "Support", "subject": "", "text": "Updated details",
    })
    assert refused.status_code == 200
    assert form_problems(refused.text) == []
    doc = document_fromstring(refused.text)
    assert doc.xpath("//*[@id='form-errors']//a/@href") == ["#tpl-subject"]
    assert doc.xpath("//form[@action=$action]//textarea[@name='text']/text()", action=action) == ["Updated details"]
