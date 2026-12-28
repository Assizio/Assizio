"""Company-scoped supplier decisions through the same forms a reviewer uses."""

from __future__ import annotations

import pytest
from lxml.html import document_fromstring

from app.connectors.services.software_catalogue import Scope
from app.models import PortfolioRevision, User
from app.register.services import supplier_directory, supplier_policy as policy
from tests.helpers_collector_foundation import _connection  # noqa: F401
from tests.html_query import one  # noqa: F401
from tests.test_custom_role_routes import _signed_in  # noqa: F401
from tests.test_software_inventory import feed, product  # noqa: F401


PREVIEW = "/suppliers/decisions/preview"


APPLY = "/suppliers/decisions/apply"


@pytest.fixture()
def proposal(db):
    connection = _connection(db, "defender")
    feed(db, connection, [product()])
    db.commit()
    scope = Scope(connection.company_id, read=True, review=True, unrestricted=True)
    profile = next(p for p in policy.directory(db, scope, "internal", "installed").values() if p.products)
    return dict(company_id=scope.company, context="internal", delivery="installed", key=profile.key,
                version=profile.version, products=[profile.products[0].key], mode="product",
                outcome="approved", reason="Internal desktop trial")


def _preview(client, proposal):
    response = client.post(PREVIEW, data={**proposal, "csrf_token": client.csrf_token})
    assert response.status_code == 200
    assert "Internal desktop trial" in response.text and "Confirm change" in response.text
    field = one(document_fromstring(response.text).xpath("//input[@name='preview']"), "preview token")
    assert field.xpath("ancestor::form[@method='post' and @action=$url]", url=APPLY)
    assert field.get("type") == "hidden" and field.get("value")
    return field.get("value")


def _product_selection(html, key):
    form = one(document_fromstring(html).xpath("//form[@method='post' and @action=$url]", url=PREVIEW),
               "decision preview")
    box = one(form.xpath(".//input[@type='checkbox' and @name='products' and @value=$key]", key=key),
              "product checkbox")
    assert box.xpath("ancestor::tr[1]//a[starts-with(@href, $path)]", path=f"/software/{key}?")
    assert "disabled" not in box.attrib
    return form, box


def test_preview_then_conflicting_save(admin_client, db, proposal):
    profile = supplier_directory.profile_url(proposal["key"], proposal["company_id"], "internal", "installed")
    html = admin_client.get(profile).text
    form, _ = _product_selection(html, proposal["products"][0])
    mode = one(form.xpath(".//select[@name='mode']"), "decision mode")
    assert one(mode.xpath(".//option[@selected]"), "selected mode").get("value") == "selected"
    assert 'value="standing"' not in html  # discovery alone never establishes a vendor rule
    assert not form.getroottree().xpath("//*[@value='standing']")
    assert proposal["products"][0] in html
    approved = _preview(admin_client, proposal)
    denied = _preview(admin_client, {**proposal, "outcome": "denied"})
    assert db.query(PortfolioRevision).count() == 0
    csrf = admin_client.csrf_token
    response = admin_client.post(APPLY, data={"csrf_token": csrf, "preview": approved, "outcome": "denied"})
    assert response.status_code == 303 and response.headers["location"] == profile
    response = admin_client.post(APPLY, data={"csrf_token": csrf, "preview": denied})
    assert response.status_code == 409
    assert "No changes were saved" in response.text and "Not approved" in response.text
    assert "Product override" in response.text and "admin@example.test" in response.text
    assert "Confirm change" not in response.text
    assert db.query(PortfolioRevision).one().outcome == "approved"


def test_invalid_conditions_retain_selection_and_require_a_new_preview(admin_client, db, proposal):
    response = admin_client.post(PREVIEW, data={**proposal, "csrf_token": admin_client.csrf_token,
                                                "outcome": "conditional", "conditions": "No external files"})
    assert response.status_code == 422
    assert "No external files" in response.text and "Internal desktop trial" in response.text
    _, box = _product_selection(response.text, proposal["products"][0])
    assert "checked" in box.attrib
    assert "Confirm change" not in response.text
    assert db.query(PortfolioRevision).count() == 0


def test_preview_is_specific_to_the_reviewer_and_requires_csrf(app, admin_client, db, proposal):
    assert admin_client.post(PREVIEW, data=proposal).status_code == 403
    preview = _preview(admin_client, proposal)
    assert admin_client.post(APPLY, data={"preview": preview}).status_code == 403
    bad = {"csrf_token": admin_client.csrf_token, "preview": "invalid"}
    assert admin_client.post(APPLY, data=bad).status_code == 400
    viewer = User(email="reader@example.test", display_name="Reader", role="viewer")
    editor = User(email="editor@example.test", display_name="Editor", role="editor")
    db.add_all([viewer, editor])
    db.commit()
    reader = _signed_in(app, viewer)
    other = _signed_in(app, editor)
    assert reader.post(PREVIEW, data={**proposal, "csrf_token": reader.csrf_token}).status_code == 403
    assert other.post(APPLY, data={"preview": preview, "csrf_token": other.csrf_token}).status_code == 403
    assert db.query(PortfolioRevision).count() == 0


def test_two_reviewers_confirm_the_same_version_simultaneously(app, admin_client, db, proposal):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    editor = User(email="second@example.test", display_name="Second", role="editor")
    db.add(editor)
    db.commit()
    other = _signed_in(app, editor)
    proposals = [(admin_client, _preview(admin_client, proposal)),
                 (other, _preview(other, {**proposal, "outcome": "denied"}))]
    barrier = Barrier(2, timeout=10)

    def confirm(pair):
        client, preview = pair
        barrier.wait()
        return client.post(APPLY, data={"preview": preview, "csrf_token": client.csrf_token})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, proposals))
    assert sorted(r.status_code for r in results) == [303, 409]
    assert db.query(PortfolioRevision).one().outcome == ("approved" if results[0].status_code == 303 else "denied")
