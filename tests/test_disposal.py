"""3.13.0 (#204 Disposal and decommissioning workflow): disposal evidence, the rule that Disposed needs a date, a method
and evidence on every write path, disposal batches and the disposal fields."""
from __future__ import annotations

from tests.asset_edit import edit_asset
import pytest
from lxml.html import document_fromstring

from tests.html_query import one, text
from app.models import Asset, AssetStageChange, AuditEvent, DisposalBatch, DisposalEvidence, User, issue_token
from app.register.services import disposal

DAY = "2026-12-01"


def _signed_in(client, db, email: str, role: str):
    user = User(email=email, display_name=email.split("@")[0], role=role, is_active=True)
    db.add(user)
    db.commit()
    r = client.post(f"/test/sign-in/{user.id}")
    client.csrf_token = r.json()["csrf"]
    return client


@pytest.fixture()
def viewer_client(client, db):
    return _signed_in(client, db, "viewer@example.test", "viewer")


def _ready(make_asset, **kw):
    kw.setdefault("lifecycle_stage", "pending_disposal")
    return make_asset(name="Old laptop", disposal_date=__import__("datetime").date(2026, 12, 1),
                      disposal_method="wipe_recycle", **kw)


def _evidence(db, asset=None, batch=None, **kw):
    item = DisposalEvidence(asset_id=asset.id if asset else None, batch_id=batch.id if batch else None,
                            kind=kw.pop("kind", "certificate"), reference=kw.pop("reference", "CERT-1"), **kw)
    db.add(item)
    db.commit()
    return item


def _form(db, asset, **over):
    from app.register.routes.assets import _asset_to_form

    form = _asset_to_form(asset, db)
    form.update(over)
    return form


def _edit(client, db, asset, **over):
    return edit_asset(client, f"/assets/{asset.id}/edit", data={**_form(db, asset, **over), "csrf_token": client.csrf_token})


def _stage(db, asset):
    db.expire_all()
    return db.get(Asset, asset.id).lifecycle_stage


# ---------------------------------------------------------------------------------------------- evidence
@pytest.mark.parametrize("bad", ["http://example.com/x", "javascript:alert(1)", "ftp://x.test/a", "//evil.test/x",
                                 "https://", "https://exa mple.com", "https://a.test/<script>", "https://user@evil.test/",
                                 "data:text/html,hi", "HTTP://x.test"])
def test_an_evidence_link_must_be_plain_https(bad):
    with pytest.raises(disposal.DisposalError):
        disposal.clean_url(bad)


def test_an_https_link_or_a_blank_is_kept():
    assert disposal.clean_url("") is None and disposal.clean_url("  ") is None
    assert disposal.clean_url("https://recycler.example/portal/42?x=1") == "https://recycler.example/portal/42?x=1"
    assert disposal.clean_url("HTTPS://recycler.example/p") == "https://recycler.example/p"


def test_the_asset_page_adds_audited_evidence_and_never_renders_a_non_https_link(admin_client, db, make_asset):
    asset = _ready(make_asset)
    r = admin_client.post(f"/assets/{asset.id}/disposal-evidence", data={
        "csrf_token": admin_client.csrf_token, "kind": "certificate", "reference": "CERT-77",
        "url": "https://recycler.example/c/77"})
    assert r.status_code == 303
    item = db.query(DisposalEvidence).filter_by(asset_id=asset.id).one()
    assert (item.kind, item.reference, item.url, item.added_by) == ("certificate", "CERT-77",
                                                                   "https://recycler.example/c/77", "admin@example.test")
    assert db.query(AuditEvent).filter(AuditEvent.entity_id == asset.id, AuditEvent.summary.like("Added disposal evidence%")).count() == 1
    html = admin_client.get(f"/assets/{asset.id}").text
    doc = document_fromstring(html)
    link = one(doc.xpath("//a[@href='https://recycler.example/c/77']"), "evidence link")
    row = one(link.xpath("ancestor::tr"), "evidence row")
    assert text(one(row.xpath("./td[2]"), "reference")) == "CERT-77"
    assert text(link) == "Open the document"
    # a stored non-https link (it cannot be written, but never trust a column) is not rendered as a link
    db.execute(DisposalEvidence.__table__.update().values(url=None))
    db.commit()
    assert "recycler.example/c/77" not in admin_client.get(f"/assets/{asset.id}").text


def test_evidence_with_a_bad_link_or_no_reference_is_refused(admin_client, db, make_asset):
    asset = _ready(make_asset)
    for data in ({"kind": "certificate", "reference": "C", "url": "javascript:alert(1)"},
                 {"kind": "certificate", "reference": "C", "url": "http://x.test/"},
                 {"kind": "certificate", "reference": "  "}, {"kind": "nope", "reference": "C"}):
        admin_client.post(f"/assets/{asset.id}/disposal-evidence", data={"csrf_token": admin_client.csrf_token, **data})
    assert db.query(DisposalEvidence).count() == 0


def test_evidence_can_be_removed_until_the_asset_is_disposed(admin_client, db, make_asset):
    asset = _ready(make_asset)
    item = _evidence(db, asset)
    admin_client.post(f"/assets/{asset.id}/disposal-evidence/{item.id}/remove", data={"csrf_token": admin_client.csrf_token})
    assert db.query(DisposalEvidence).count() == 0
    done = _ready(make_asset, lifecycle_stage="disposed")
    kept = _evidence(db, done)
    admin_client.post(f"/assets/{done.id}/disposal-evidence/{kept.id}/remove", data={"csrf_token": admin_client.csrf_token})
    assert db.query(DisposalEvidence).count() == 1


def test_viewers_cannot_change_evidence(viewer_client, db, make_asset):
    asset = _ready(make_asset)
    r = viewer_client.post(f"/assets/{asset.id}/disposal-evidence", data={
        "csrf_token": viewer_client.csrf_token, "kind": "certificate", "reference": "C"})
    assert r.status_code == 403 and db.query(DisposalEvidence).count() == 0


def test_the_old_text_field_is_gone_from_the_form_and_shown_read_only(admin_client, db, make_asset):
    asset = _ready(make_asset, disposal_evidence="OLD-CERT-9")
    form = admin_client.get(f"/assets/{asset.id}/edit").text
    assert 'name="disposal_evidence"' not in form
    assert not document_fromstring(form).xpath("//*[@name='disposal_evidence']")
    assert "OLD-CERT-9" in admin_client.get(f"/assets/{asset.id}").text
    _edit(admin_client, db, asset, disposal_evidence="CHANGED", notes="n")
    db.expire_all()
    assert db.get(Asset, asset.id).disposal_evidence == "OLD-CERT-9"


# ---------------------------------------------------------------------------------------------- the rule
def test_the_form_refuses_disposed_without_evidence_and_accepts_it_with(admin_client, db, make_asset):
    asset = _ready(make_asset)
    r = _edit(admin_client, db, asset, lifecycle_stage="disposed")
    assert r.status_code == 200 and "at least one piece of disposal evidence" in r.text
    assert _stage(db, asset) == "pending_disposal"
    _evidence(db, asset)
    assert _edit(admin_client, db, asset, lifecycle_stage="disposed").status_code == 303
    assert _stage(db, asset) == "disposed"


def test_the_batchs_evidence_counts_for_the_form(admin_client, db, make_asset):
    batch = DisposalBatch(reference="B-1")
    db.add(batch)
    db.commit()
    asset = _ready(make_asset, disposal_batch_id=batch.id)
    _evidence(db, batch=batch)
    assert _edit(admin_client, db, asset, lifecycle_stage="disposed").status_code == 303


def test_a_new_asset_cannot_start_disposed(admin_client, db):
    r = admin_client.post("/assets/new", data={"csrf_token": admin_client.csrf_token, "name": "Gone", "category": "hardware",
                                               "lifecycle_stage": "disposed", "disposal_date": DAY,
                                               "disposal_method": "wipe_recycle", "currency": "GBP"})
    assert r.status_code == 200 and "disposal evidence" in r.text
    assert db.query(Asset).filter_by(name="Gone").count() == 0


def test_an_asset_already_disposed_stays_editable(admin_client, db, make_asset):
    asset = _ready(make_asset, lifecycle_stage="disposed")  # an older record with no evidence
    assert _edit(admin_client, db, asset, notes="tidied").status_code == 303


def _token(db, *scopes):
    creator = db.query(User).filter_by(email="admin@example.test").one()
    _row, token = issue_token(db, "W", creator, ("read", *scopes))
    db.commit()
    return {"Authorization": f"Bearer {token}"}


def test_the_api_applies_the_disposal_rule(client, db, make_asset):
    from app.register.services.register_conflicts import asset_etag

    headers = _token(db, "assets:update", "assets:retire")
    asset = _ready(make_asset)
    headers["If-Match"] = asset_etag(asset)
    r = client.patch(f"/api/v1/assets/{asset.id}", json={"lifecycle_stage": "disposed"}, headers=headers)
    assert r.status_code == 400 and "disposal evidence" in r.text
    assert _stage(db, asset) == "pending_disposal"
    _evidence(db, asset)
    assert client.patch(f"/api/v1/assets/{asset.id}", json={"lifecycle_stage": "disposed"}, headers=headers).status_code == 200
    # the free-text evidence field is no longer writable
    other = _ready(make_asset)
    headers["If-Match"] = asset_etag(other)
    bad = client.patch(f"/api/v1/assets/{other.id}", json={"disposal_evidence": "x"}, headers=headers)
    assert bad.status_code == 400 and "Unknown field" in bad.text
    ok = client.patch(f"/api/v1/assets/{other.id}", json={"sanitisation_level": "purge", "disposal_recycler": "R Ltd"},
                      headers=headers)
    assert ok.status_code == 200
    headers["If-Match"] = ok.headers["ETag"]
    assert client.patch(f"/api/v1/assets/{other.id}", json={"sanitisation_level": "shred"}, headers=headers).status_code == 400


def _bulk(client, ids, stage):
    return client.post("/bulk/stage", data={"csrf_token": client.csrf_token, "ids": [str(i) for i in ids], "kind": "asset",
                                            "query": "", "bulk_stage": stage})


def test_the_bulk_change_applies_the_disposal_rule(admin_client, db, make_asset):
    without, with_ev = _ready(make_asset), _ready(make_asset)
    _evidence(db, with_ev)
    assert _bulk(admin_client, [without.id, with_ev.id], "disposed").status_code == 303
    assert _stage(db, without) == "pending_disposal" and _stage(db, with_ev) == "disposed"


def test_a_checked_out_device_cannot_be_disposed(admin_client, db, make_asset):
    from app.collaboration.services import checkouts

    asset = _ready(make_asset)
    _evidence(db, asset)
    person = db.query(User).filter_by(email="admin@example.test").one()
    checkouts.check_out(db, asset, person, person, {})
    db.commit()
    r = _edit(admin_client, db, asset, lifecycle_stage="disposed")
    assert r.status_code == 200 and "checked out" in r.text


def test_the_new_disposal_fields_save_and_hide_for_categories_without_media(admin_client, db, make_asset):
    asset = _ready(make_asset)
    _edit(admin_client, db, asset, sanitisation_level="destroy", disposal_performed_by="Sam", disposal_carrier="Van Co")
    db.expire_all()
    asset = db.get(Asset, asset.id)
    assert (asset.sanitisation_level, asset.disposal_performed_by, asset.disposal_carrier) == ("destroy", "Sam", "Van Co")
    r = _edit(admin_client, db, asset, sanitisation_level="shred")
    assert r.status_code == 200 and "Sanitisation level must be one of the known levels" in r.text
    from app.register.services.assets import hidden_fields

    for field in ("disposal_performed_by", "sanitisation_level", "disposal_destination", "disposal_carrier",
                  "disposal_recycler"):
        assert field in hidden_fields("software", db) and field in hidden_fields("software")
        assert field not in hidden_fields("hardware", db)


# ---------------------------------------------------------------------------------------------- batches
def _open(admin_client, db, reference="JOB-1"):
    admin_client.post("/disposals/new", data={"csrf_token": admin_client.csrf_token, "reference": reference})
    db.expire_all()
    return db.query(DisposalBatch).filter_by(reference=reference).one()


def _details(client, batch, **over):
    data = {"csrf_token": client.csrf_token, "reference": batch.reference, "disposal_date": DAY,
            "disposal_method": "wipe_recycle", "sanitisation_level": "purge", "performed_by": "Sam",
            "destination": "Recycler site", "carrier": "Van Co", "recycler": "R Ltd", "notes": "n", **over}
    return client.post(f"/disposals/{batch.id}/edit", data=data)


def test_the_batch_list_and_page_are_readable_by_viewers_and_the_nav_has_them(viewer_client, db):
    db.add(DisposalBatch(reference="JOB-9"))
    db.commit()
    page = viewer_client.get("/disposals")
    assert page.status_code == 200 and "JOB-9" in page.text
    doc = document_fromstring(page.text)
    assert doc.xpath("//nav//a[@href='/disposals']")
    batch = db.query(DisposalBatch).one()
    link = one(doc.xpath("//table//a[@href=$url]", url=f"/disposals/{batch.id}"), "batch link")
    assert text(link) == "JOB-9"
    assert viewer_client.get(f"/disposals/{batch.id}").status_code == 200
    assert viewer_client.post("/disposals/new", data={"csrf_token": viewer_client.csrf_token, "reference": "X"}).status_code == 403


def test_adding_an_asset_to_a_batch_moves_it_to_pending_disposal_with_a_history_row(admin_client, db, make_asset):
    batch = _open(admin_client, db)
    asset = make_asset(name="Laptop", lifecycle_stage="in_use")
    r = admin_client.post(f"/assets/{asset.id}/disposal-batch", data={"csrf_token": admin_client.csrf_token,
                                                                      "batch_id": str(batch.id)})
    assert r.status_code == 303
    db.expire_all()
    asset = db.get(Asset, asset.id)
    assert (asset.lifecycle_stage, asset.disposal_batch_id) == ("pending_disposal", batch.id)
    last = db.query(AssetStageChange).filter_by(asset_id=asset.id).order_by(AssetStageChange.id.desc()).first()
    assert (last.to_stage, last.reason) == ("pending_disposal", "Added to disposal batch JOB-1")


def test_an_asset_that_cannot_go_to_pending_disposal_is_refused(admin_client, db, make_asset):
    batch = _open(admin_client, db)
    planned = make_asset(name="P", lifecycle_stage="planned")
    other = _open(admin_client, db, "JOB-2")
    held = make_asset(name="H", lifecycle_stage="pending_disposal", disposal_batch_id=other.id)
    for asset in (planned, held):
        admin_client.post(f"/assets/{asset.id}/disposal-batch", data={"csrf_token": admin_client.csrf_token,
                                                                      "batch_id": str(batch.id)})
    db.expire_all()
    assert db.get(Asset, planned.id).disposal_batch_id is None and db.get(Asset, held.id).disposal_batch_id == other.id


def test_the_bulk_bar_adds_assets_to_a_batch(admin_client, db, make_asset):
    batch = _open(admin_client, db)
    a, b = make_asset(name="A", lifecycle_stage="in_use"), make_asset(name="B", lifecycle_stage="in_stock")
    html = admin_client.get("/assets").text
    assert "/bulk/disposal-batch" in html
    admin_client.post("/bulk/disposal-batch", data={"csrf_token": admin_client.csrf_token, "kind": "asset", "query": "",
                                                    "ids": [str(a.id), str(b.id)], "batch_id": str(batch.id)})
    db.expire_all()
    assert {db.get(Asset, i).disposal_batch_id for i in (a.id, b.id)} == {batch.id}
    assert _stage(db, a) == "pending_disposal"


def test_closing_a_batch_disposes_every_asset_with_the_batch_details(admin_client, db, make_asset):
    batch = _open(admin_client, db)
    a, b = make_asset(name="A", lifecycle_stage="in_use"), make_asset(name="B", lifecycle_stage="in_stock")
    for asset in (a, b):
        disposal.add_assets(db, "admin@example.test", batch, [asset])
    db.commit()
    _details(admin_client, batch)
    admin_client.post(f"/disposals/{batch.id}/evidence", data={"csrf_token": admin_client.csrf_token, "kind": "waste_transfer_note",
                                                               "reference": "WTN-5", "url": "https://recycler.example/w/5"})
    r = admin_client.post(f"/disposals/{batch.id}/close", data={"csrf_token": admin_client.csrf_token})
    assert r.status_code == 303
    db.expire_all()
    for asset in (db.get(Asset, a.id), db.get(Asset, b.id)):
        assert asset.lifecycle_stage == "disposed" and str(asset.disposal_date) == DAY
        assert (asset.disposal_method, asset.sanitisation_level, asset.disposal_performed_by, asset.disposal_destination,
                asset.disposal_carrier, asset.disposal_recycler) == ("wipe_recycle", "purge", "Sam", "Recycler site",
                                                                      "Van Co", "R Ltd")
        last = db.query(AssetStageChange).filter_by(asset_id=asset.id).order_by(AssetStageChange.id.desc()).first()
        assert (last.to_stage, last.reason) == ("disposed", "Disposal batch JOB-1 closed")
    closed = db.get(DisposalBatch, batch.id)
    assert closed.status == "closed" and closed.closed_by == "admin@example.test"
    assert db.query(AuditEvent).filter(AuditEvent.summary.like("Closed disposal batch JOB-1%")).count() == 1
    # a closed batch cannot change
    assert _details(admin_client, batch, performed_by="Other").status_code == 400
    admin_client.post(f"/disposals/{batch.id}/evidence", data={"csrf_token": admin_client.csrf_token, "kind": "other", "reference": "late"})
    assert db.query(DisposalEvidence).filter_by(batch_id=batch.id).count() == 1


def test_closing_needs_a_date_a_method_and_evidence_and_changes_nothing_otherwise(admin_client, db, make_asset):
    batch = _open(admin_client, db)
    a, b = make_asset(name="A", lifecycle_stage="in_use"), make_asset(name="B", lifecycle_stage="in_stock")
    disposal.add_assets(db, "x", batch, [a, b])
    db.commit()
    close = lambda: admin_client.post(f"/disposals/{batch.id}/close", data={"csrf_token": admin_client.csrf_token})  # noqa: E731
    close()
    assert db.get(DisposalBatch, batch.id).status == "open"
    _details(admin_client, batch, disposal_date="")
    close()
    _details(admin_client, batch, disposal_method="")
    close()
    _details(admin_client, batch)
    close()  # still no evidence
    db.expire_all()
    assert db.get(DisposalBatch, batch.id).status == "open" and _stage(db, a) == "pending_disposal"
    _evidence(db, asset=a)  # only one asset has its own: the other still lacks evidence
    close()
    db.expire_all()
    assert db.get(DisposalBatch, batch.id).status == "open" and _stage(db, a) == "pending_disposal" and _stage(db, b) == "pending_disposal"
    _evidence(db, asset=b)  # each asset has its own, the batch has none
    close()
    db.expire_all()
    assert db.get(DisposalBatch, batch.id).status == "closed" and _stage(db, a) == "disposed"


def test_an_empty_batch_cannot_be_closed(admin_client, db):
    batch = _open(admin_client, db)
    _details(admin_client, batch)
    _evidence(db, batch=batch)
    admin_client.post(f"/disposals/{batch.id}/close", data={"csrf_token": admin_client.csrf_token})
    assert db.get(DisposalBatch, batch.id).status == "open"


def test_a_checked_out_asset_blocks_the_close(admin_client, db, make_asset):
    from app.collaboration.services import checkouts

    batch = _open(admin_client, db)
    a = make_asset(name="A", lifecycle_stage="in_use")
    disposal.add_assets(db, "x", batch, [a])
    db.commit()
    _details(admin_client, batch)
    _evidence(db, batch=batch)
    person = db.query(User).filter_by(email="admin@example.test").one()
    checkouts.check_out(db, a, person, person, {})
    db.commit()
    admin_client.post(f"/disposals/{batch.id}/close", data={"csrf_token": admin_client.csrf_token})
    db.expire_all()
    assert db.get(DisposalBatch, batch.id).status == "open" and _stage(db, a) == "pending_disposal"


def test_batch_details_are_validated(admin_client, db):
    batch = _open(admin_client, db)
    assert _details(admin_client, batch, sanitisation_level="shred").status_code == 400
    assert _details(admin_client, batch, disposal_method="burn").status_code == 400
    assert _details(admin_client, batch, disposal_date="01/12/2026").status_code == 400
    assert _details(admin_client, batch).status_code == 303


def test_batch_evidence_rejects_a_non_https_link(admin_client, db):
    batch = _open(admin_client, db)
    admin_client.post(f"/disposals/{batch.id}/evidence", data={"csrf_token": admin_client.csrf_token, "kind": "certificate",
                                                               "reference": "C", "url": "http://recycler.example/c"})
    assert db.query(DisposalEvidence).count() == 0


def test_leaving_pending_disposal_leaves_an_open_batch(admin_client, db, make_asset):
    batch = _open(admin_client, db)
    asset = make_asset(name="A", lifecycle_stage="in_use")
    disposal.add_assets(db, "x", batch, [asset])
    db.commit()
    assert _edit(admin_client, db, asset, lifecycle_stage="in_stock").status_code == 303
    db.expire_all()
    assert db.get(Asset, asset.id).disposal_batch_id is None


def test_removing_an_asset_from_a_batch_keeps_it_pending(admin_client, db, make_asset):
    batch = _open(admin_client, db)
    asset = make_asset(name="A", lifecycle_stage="in_use")
    disposal.add_assets(db, "x", batch, [asset])
    db.commit()
    admin_client.post(f"/disposals/{batch.id}/assets/{asset.id}/remove", data={"csrf_token": admin_client.csrf_token})
    db.expire_all()
    assert db.get(Asset, asset.id).disposal_batch_id is None and _stage(db, asset) == "pending_disposal"


@pytest.mark.parametrize("missing", ["disposal_date", "disposal_method", "assets"])
def test_each_close_requirement_alone_stops_the_close(admin_client, db, make_asset, missing):
    batch = _open(admin_client, db)
    asset = make_asset(name="A", lifecycle_stage="in_use")
    if missing != "assets":
        disposal.add_assets(db, "x", batch, [asset])
        db.commit()
    _details(admin_client, batch, **({missing: ""} if missing != "assets" else {}))
    _evidence(db, batch=batch)  # evidence is there, so only the one missing thing can refuse
    admin_client.post(f"/disposals/{batch.id}/close", data={"csrf_token": admin_client.csrf_token})
    db.expire_all()
    assert db.get(DisposalBatch, batch.id).status == "open"
    assert _stage(db, asset) == ("in_use" if missing == "assets" else "pending_disposal")


def test_the_batch_list_is_phone_cards_and_the_chip_shows_only_while_open(viewer_client, db, make_asset):
    """DDR-018: the reference is the title, the asset count is in words, and only an open batch has a chip."""
    import datetime as dt

    db.add(DisposalBatch(reference="JOB-OPEN"))
    db.add(DisposalBatch(reference="JOB-DONE", status="closed", disposal_date=dt.date(2026, 12, 1), disposal_method="wipe_recycle"))
    db.commit()
    done = db.query(DisposalBatch).filter_by(reference="JOB-DONE").one()
    asset = make_asset(name="Old laptop")
    asset.disposal_batch_id = done.id
    db.commit()
    doc = document_fromstring(viewer_client.get("/disposals").text)
    table = one(doc.xpath("//table[contains(concat(' ', @class, ' '), ' is-cards ')]"), "batch cards table")
    rows = {text(row.xpath("./td[@data-card='title']")[0]): row for row in table.xpath("./tbody/tr")}
    assert set(rows) == {"JOB-OPEN", "JOB-DONE"}
    assert "0 assets" in text(rows["JOB-OPEN"].xpath("./td[@class='card-summary']")[0])
    assert text(rows["JOB-OPEN"].xpath("./td[@class='card-chip']")[0]) == "Open"
    summary = text(rows["JOB-DONE"].xpath("./td[@class='card-summary']")[0])
    assert "1 asset" in summary and "Disposal date 1 Dec 2026" in summary
    assert text(rows["JOB-DONE"].xpath("./td[@class='card-chip']")[0]) == ""


# ---------------------------------------------- after 3.19.1: no stage change leaves a member behind for a close
def _batched(db, make_asset, reference="B-leave"):
    batch = disposal.create_batch(db, "x", reference, company_id=db.query(User).first().company_id)
    batch.disposal_date, batch.disposal_method = __import__("datetime").date(2026, 12, 1), "wipe_recycle"
    keep, going = make_asset(name="Keep me"), make_asset(name="Really going")
    disposal.add_assets(db, "x", batch, [keep, going])
    db.commit()
    _evidence(db, batch=batch)
    return batch, keep, going


def _closes_without(db, batch, keep, going, stage):
    db.expire_all()
    assert (keep.lifecycle_stage, keep.disposal_batch_id) == (stage, None)
    assert disposal.close_batch(db, "x", batch) == 1
    db.commit()
    assert (_stage(db, keep), _stage(db, going)) == (stage, "disposed")


def test_retiring_through_the_api_leaves_the_batch(admin_client, client, db, make_asset):
    batch, keep, going = _batched(db, make_asset)
    assert client.post(f"/api/v1/assets/{keep.id}/retire", headers=_token(db, "assets:retire")).status_code == 200
    _closes_without(db, batch, keep, going, "retired")


def test_retiring_through_the_assistant_leaves_the_batch(db, make_asset):
    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("AI assistant tools require Assizio Intelligence")
    from types import SimpleNamespace

    from ee.intelligence.ai.services import assistant_tools

    batch, keep, going = _batched(db, make_asset)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    caller = SimpleNamespace(user=admin, actor="x (assistant)", change_tools=("retire_asset",), settings=None)
    assistant_tools._apply_retire(db, caller, {"asset_id": keep.id}, True)
    db.commit()
    _closes_without(db, batch, keep, going, "retired")


def test_a_connector_retirement_leaves_the_batch_even_on_an_expired_record(db, make_asset):
    batch, keep, going = _batched(db, make_asset)
    db.expire_all()
    keep.lifecycle_stage = "retired"  # as a connector or Microsoft 365 import does: a plain write, nothing read first
    db.commit()
    _closes_without(db, batch, keep, going, "retired")


def test_a_closed_batch_keeps_its_members_when_their_stage_changes(db, make_asset):
    batch, keep, going = _batched(db, make_asset)
    disposal.close_batch(db, "x", batch)
    db.commit()
    keep.lifecycle_stage = "retired"
    db.commit()
    db.expire_all()
    assert keep.disposal_batch_id == batch.id


@pytest.mark.parametrize("stage", ["retired", "in_use", "lost_stolen"])
def test_a_close_is_refused_while_a_member_is_no_longer_pending_disposal(db, make_asset, stage):
    from sqlalchemy import update

    batch, keep, going = _batched(db, make_asset)
    db.execute(update(Asset).where(Asset.id == keep.id).values(lifecycle_stage=stage))  # left behind before the fix
    db.commit()
    with pytest.raises(disposal.DisposalError, match=f"{keep.asset_tag} is no longer pending disposal"):
        disposal.close_batch(db, "x", batch)
    db.rollback()
    assert (_stage(db, keep), _stage(db, going)) == (stage, "pending_disposal")


def test_a_close_leaves_a_member_already_disposed_as_it_is(db, make_asset):
    batch, keep, going = _batched(db, make_asset)
    keep.lifecycle_stage, keep.disposal_date = "disposed", __import__("datetime").date(2026, 11, 2)
    db.commit()
    assert disposal.close_batch(db, "x", batch) == 1
    db.commit()
    db.expire_all()
    assert (keep.disposal_date.isoformat(), keep.disposal_batch_id, going.lifecycle_stage) == (
        "2026-11-02", batch.id, "disposed")
