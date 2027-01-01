"""Synthetic import to signed preview, apply, decision review and undo without script."""
from dataclasses import replace

from lxml.html import document_fromstring
import pytest

from app.connectors.services import software_catalogue as cat
from app.models import AccessLimit, AuditEvent, SoftwareMapping, SoftwareObservation, Tag
from tests.helpers_collector_foundation import _company, _connection
from tests.test_side_panels_pages import _client, _user
from tests.test_software_inventory import feed, grant, product


@pytest.fixture
def correction(db):
    connector = _connection(db, "defender")
    feed(db, connector, [replace(product(publisher="Northstar"), name="Writer Desktop"),
                         replace(product(publisher="Northstar"), name="Writer"),
                         replace(product(publisher="Northstar Ltd"), name="Writer")])
    key = cat.product_key("Northstar", "Writer")
    cat.decide(db, grant(connector), key, "approved", actor="Reviewer")
    db.commit()
    return f"/software/{key}"


def post(client, url, step="preview", **fields):
    return client.post(url + "/correction/" + step, data=dict(csrf_token=client.csrf_token, **fields))


def token(response):
    assert response.status_code == 200
    form, = document_fromstring(response.text).xpath("//details[@id='corrections']//form[.//input[@name='preview']]")
    return form.fields["preview"]


@pytest.mark.parametrize("kind,source", [("publisher", "Northstar Ltd"), ("product", "Writer Desktop")])
def test_preview_apply_reload_undo(admin_client, db, correction, kind, source):
    client = admin_client
    assert 'id="corrections"' in client.get(correction).text
    page = post(client, correction, kind=kind, name=source)
    signed = token(page)
    assert "1 device" in page.text and "2 products" in page.text
    assert not db.query(SoftwareMapping).count()
    assert post(client, correction, "apply", preview=signed + "x").status_code == 400
    result = post(client, correction, "apply", preview=signed, name="ignored")
    assert result.status_code == 303
    db.expire_all()
    saved = db.query(SoftwareMapping).one()
    assert saved.kind == kind and saved.detail["original"] == source
    assert post(client, correction, "apply", preview=signed).status_code == 409
    detail = client.get(result.headers["location"])
    assert "Needs review" in detail.text and "Preview undo" in detail.text
    assert document_fromstring(detail.text).xpath("//main//h1")[0].text_content().strip() == "Writer"
    assert db.query(AuditEvent).filter_by(entity_type="software", action="update").count() >= 1
    undo = token(post(client, correction, undo=str(saved.id)))
    assert post(client, correction, "apply", preview=undo).status_code == 303
    assert "Preview undo" not in client.get(correction).text
    assert db.query(SoftwareMapping).order_by(SoftwareMapping.id.desc()).first().target is None
    assert db.query(SoftwareObservation).count() == 3
    assert "Needs review" in client.get(correction).text


def test_reviewer_product_company_and_evidence_are_bound_to_preview(app, db, admin_client, correction):
    client = admin_client
    fields = dict(kind="product", name="Writer Desktop")
    signed = token(post(client, correction, **fields))
    other = _client(app, _user(db, "editor"))
    assert post(other, correction, "apply", preview=signed).status_code == 403
    assert post(client, "/software/" + "0" * 64, "apply", preview=signed).status_code == 403
    company = _company(db, "Another")
    db.commit()
    assert other.post(correction + f"/correction/preview?company_id={company.id}",
                      data=dict(csrf_token=other.csrf_token, **fields)).status_code == 403
    assert post(client, correction, name="Imaginary", kind="product").status_code == 422
    db.query(SoftwareObservation).filter_by(title="Writer Desktop").update({"title": "Unrelated"})
    db.commit()
    assert post(client, correction, "apply", preview=signed).status_code == 409
    assert not db.query(SoftwareMapping).count()


def test_limits_and_read_only_users_cannot_preview_or_confirm(app, db, admin_client, correction):
    limited = _user(db, "editor")
    tag = Tag(name="North", name_key="north")
    db.add(tag)
    db.flush()
    db.add(AccessLimit(user_id=limited.id, tag_id=tag.id))
    db.commit()
    for user in (limited, _user(db, "viewer"), _user(db, "staff")):
        client = _client(app, user)
        assert 'id="corrections"' not in client.get(correction).text
        for step in ("preview", "apply"):
            assert post(client, correction, step, name="Writer Desktop", kind="product").status_code == 403
    assert not db.query(SoftwareMapping).count()


def test_confirmation_rechecks_permissions_and_unchanged_revision(app, db, correction):
    from app.models import CustomRole

    role = CustomRole(name="Coordinator", name_key="coordinator",
                      permissions={"areas": {"assets": "edit", "suppliers": "edit"}, "actions": []})
    db.add(role)
    db.flush()
    client = _client(app, _user(db, "custom", custom_role_id=role.id))
    primary = token(post(client, correction, kind="product", name="Writer Desktop"))
    second = token(post(client, correction, kind="publisher", name="Northstar Ltd"))
    role.permissions = {"areas": {"assets": "edit"}, "actions": []}
    db.commit()
    assert post(client, correction, "apply", preview=primary).status_code == 403
    role.permissions = {"areas": {"assets": "edit", "suppliers": "edit"}, "actions": []}
    db.commit()
    assert post(client, correction, "apply", preview=second).status_code == 303
    assert post(client, correction, "apply", preview=primary).status_code == 409
    assert db.query(SoftwareMapping).count() == 1


def test_undo_publisher_on_another_product_after_the_original_disappears(db, admin_client):
    source = _connection(db, "defender")
    source_title = replace(product(publisher="Northstar"), name="Writer")
    alias = replace(product(publisher="Northstar Ltd"), name="Scanner")
    feed(db, source, [source_title, alias])
    db.commit()
    url = "/software/" + cat.product_key("Northstar", "Writer")
    signed = token(post(admin_client, url, kind="publisher", name="Northstar Ltd"))
    assert post(admin_client, url, "apply", preview=signed).status_code == 303
    feed(db, source, [alias])
    db.commit()
    other = "/software/" + cat.product_key("Northstar", "Scanner")
    assert "Preview undo" in admin_client.get(other).text
    undo = token(post(admin_client, other, undo=str(db.query(SoftwareMapping).one().id)))
    reply = post(admin_client, other, "apply", preview=undo)
    assert reply.status_code == 303 and admin_client.get(reply.headers["location"]).status_code == 200
    assert admin_client.get("/software/" + cat.product_key("Northstar Ltd", "Scanner")).status_code == 200


def test_fresh_approval_is_effective_and_undo_survives_loss_of_the_preferred_title(db, admin_client):
    from app.register.services import supplier_policy

    source = _connection(db, "defender")
    observed = replace(product(), name="Writer Desktop")
    feed(db, source, [observed, replace(product(), name="Writer")])
    scope = grant(source)
    key = cat.product_key("Microsoft", "Writer")
    url = "/software/" + key
    cat.decide(db, scope, key, "approved", actor="Reviewer")
    db.commit()
    signed = token(post(admin_client, url, kind="product", name="Writer Desktop"))
    assert post(admin_client, url, "apply", preview=signed).status_code == 303
    db.expire_all()

    def outcome():
        return next(item.outcome for profile in supplier_policy.directory(db, scope).values()
                    for item in profile.products if item.key == key)

    assert outcome() == "review"
    cat.decide(db, scope, key, "approved", actor="Reviewer")
    db.commit()
    assert outcome() == "approved"
    feed(db, source, [observed])
    db.commit()
    undo = token(post(admin_client, url, undo=str(db.query(SoftwareMapping).one().id)))
    reply = post(admin_client, url, "apply", preview=undo)
    assert reply.status_code == 303 and admin_client.get(reply.headers["location"]).status_code == 200
    assert admin_client.get("/software/" + cat.product_key("Microsoft", "Writer Desktop")).status_code == 200
