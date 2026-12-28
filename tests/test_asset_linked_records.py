"""What an asset's page shows of its contracts, software requests, repairs, moves and mailbox (#903).

Each shows only to someone who may view that kind of record and that record (docs/TENANTS-ROLES-SPEC.md "Linked records
on an asset's page"). Every restricted word is a "Zz" name, looked for on every tab and in both layouts, and each
refusal has a reader beside it who does see the record, so a page that hides everything fails too.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import event

from app.models import (AssetLink, AssetMove, AssetRepair, AssetTag, AuditEvent, Contract, ContractAsset, Location,
                        Mailbox, SoftwareRequest, Supplier, User)
from app.collaboration.services import suggestion_actions
from app.platform import extensions
from app.platform.services import access, audit, companies, modules
from app.register.routes import assets as asset_routes
from app.register.services import asset_merge, linked_records, moves, repairs, tags
from tests import paid_rows

pytestmark = pytest.mark.usefixtures("modules_on")

TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"
VIEWS = ("", "?layout=timeline", "?tab=contracts", "?tab=relationships", "?tab=history", "?tab=discovery", "?tab=checkout")
CONTRACT, REQUEST, REPAIR, MOVE, MAILBOX = "Zzcontract", "ZZ-REQ-7", "Zzfault", "Zzreason", "zzbox@example.test"
EVERYTHING = (CONTRACT, REQUEST, REPAIR, MOVE)


def _add(db, *rows):
    db.add_all(rows)
    db.commit()
    return rows[0]


def _person(db, name, role, company, **kw):
    return _add(db, User(email=f"{name.lower().replace(' ', '.')}@example.test", display_name=name, role=role,
                         company_id=company.id, is_active=True, **kw))


def _custom(db, name, company, areas):
    return _person(db, name, "custom", company, custom_role_id=paid_rows.create_role(db, name, areas).id)


def _link(db, asset, mark=""):
    """One of each kind of record on ``asset``, each with its own word."""
    contract = _add(db, Contract(name=CONTRACT + mark, kind="subscription", status="upcoming", company_id=asset.company_id,
                                 end_date=date(2027, 5, 1)))
    supplier = _add(db, Supplier(name="Zzsupplier" + mark))
    request = _add(db, SoftwareRequest(application_name="Zzapplication" + mark, fs_ticket=REQUEST + mark,
                                       decision="approved", asset_id=asset.id))
    _add(db, ContractAsset(contract_id=contract.id, asset_id=asset.id),
         AssetRepair(asset_id=asset.id, fault=REPAIR + mark, supplier_id=supplier.id, opened_by="zzopener@example.test"),
         AssetMove(asset_id=asset.id, reason=MOVE + mark, moved_on=date(2026, 12, 1), from_user_id=None,
                   to_user_id=db.query(User.id).filter_by(email="admin@example.test").scalar(), to_user_name="Zzperson", moved_by="zzmover@example.test", status="done"))
    return SimpleNamespace(contract=contract, request=request, supplier=supplier)


def _mailbox(db, asset, tenant):
    return _add(db, Mailbox(tenant_id=tenant, object_id=f"m{asset.id}", asset_id=asset.id, kind="user",
                            display_name="Box", primary_smtp=MAILBOX, full_access=["Zzdelegate"], permissions_read_at=datetime(2026, 12, 1)))


@pytest.fixture()
def world(app, db, make_asset, monkeypatch):
    w = SimpleNamespace(a=companies.first_company(db), b=paid_rows.create_company(db, "Bravo"))
    paid_rows.add_tenant(db, w.a, TENANT_A)
    paid_rows.add_tenant(db, w.b, TENANT_B)
    w.people = {role: _person(db, f"Alpha {role}", role, w.a) for role in ("staff", "viewer", "editor", "admin")}
    w.people["owner"] = _person(db, "Alpha owner", "admin", w.a, is_owner=True)
    w.asset = make_asset(name="Alpha laptop", company_id=w.a.id, lifecycle_stage="in_use")
    w.linked = _link(db, w.asset)
    w.box = make_asset(name="Alpha mailbox", category="mailbox", company_id=w.a.id)
    w.linked_person = _person(db, "Zzlinked", "staff", w.a)
    _mailbox(db, w.box, TENANT_A)

    def panel(self, record_kind, *, entitlements=None, **kwargs):
        """What Assizio Identity's provider gives the page, so Core's gate is tested in every edition."""
        found = db.query(Mailbox).filter_by(asset_id=kwargs["asset"].id).one_or_none() if "asset" in kwargs else None
        if found is None:
            return {"mailbox": None}
        return {"mailbox": found, "mailbox_kind": "User mailbox", "mailbox_person": w.linked_person,
                "mailbox_delegates": {"Zzdelegate": w.linked_person}, "mailbox_leaver": None}

    monkeypatch.setattr(extensions.ExtensionRegistry, "record_context", panel)

    def client(user):
        c = TestClient(app, follow_redirects=False)
        c.csrf = c.post(f"/test/sign-in/{user.id}").json()["csrf"]
        return c

    w.client = client
    w.read = lambda user, asset=None: _pages(client(user), asset or w.asset)
    return w


def _main(page):
    """The page without its frame: the command palette names every help section, "software requests" among them."""
    start, end = page.index("<main"), page.rindex("</main>")
    return page[start:end]


def _pages(client, asset):
    out = []
    for view in VIEWS:
        page = client.get(f"/assets/{asset.id}{view}")
        assert page.status_code == 200, view
        out.append(_main(page.text))
    return "\n".join(out)


def _seen(text, *words):
    return {word for word in words if word in text}


# ------------------------------------------------------------------ the kind of record

@pytest.mark.parametrize("role", ["viewer", "editor", "admin", "owner"])
def test_built_in_roles_see_the_kinds_their_lists_show(world, role):
    text = world.read(world.people[role])
    assert _seen(text, *EVERYTHING, "Zzsupplier", "zzmover@example.test") == {*EVERYTHING, "Zzsupplier", "zzmover@example.test"}
    assert f'href="/requests/{world.linked.request.id}"' in text and f"/assets/{world.asset.id}?tab=contracts" in text


def test_staff_reach_no_linked_record(db, world):
    world.asset.owner_id = world.people["staff"].id
    db.commit()
    client = world.client(world.people["staff"])
    page = client.get(f"/a/{world.asset.asset_tag}")
    assert page.status_code == 200 and world.asset.asset_tag in page.text
    assert not _seen(page.text, *EVERYTHING, "Zzsupplier", "Zzperson", "Zzapplication")
    assert client.get(f"/assets/{world.asset.id}").status_code == 403


@pytest.mark.parametrize("areas, words", [
    ({}, {REPAIR, MOVE}),
    ({"contracts": "view"}, {CONTRACT, REPAIR, MOVE}),
    ({"requests": "view"}, {REQUEST, "Zzapplication", REPAIR, MOVE}),
    ({"contracts": "edit", "requests": "edit"}, {CONTRACT, REQUEST, "Zzapplication", REPAIR, MOVE}),
    ({"suppliers": "view"}, {REPAIR, MOVE, "Zzsupplier"}),
])
@pytest.mark.parametrize("level", ["view", "edit"])
def test_a_custom_role_sees_only_the_kinds_it_may_view(db, world, level, areas, words):
    text = world.read(_custom(db, "Partial", world.a, {"assets": level, **areas}))
    assert _seen(text, CONTRACT, REQUEST, "Zzapplication", REPAIR, MOVE, "Zzsupplier") == words
    # No tab, heading or link says that the kind exists.
    assert ("tab=contracts" in text) is ("contracts" in areas) and ("Linked contracts" in text) is ("contracts" in areas)
    assert ("Software request" in text) is ("requests" in areas) and ("/requests/" in text) is ("requests" in areas)


def test_a_custom_role_without_assets_opens_no_asset(db, world):
    client = world.client(_custom(db, "Papers", world.a, {"contracts": "edit", "requests": "edit", "apps": "view"}))
    assert client.get(f"/assets/{world.asset.id}").status_code == 403
    assert client.get(f"/a/{world.asset.asset_tag}").status_code == 404


def test_the_short_link_leads_to_the_same_page(db, world):
    client = world.client(_custom(db, "Scanner", world.a, {"assets": "view"}))
    answer = client.get(f"/a/{world.asset.asset_tag}")
    assert answer.status_code == 303 and answer.headers["location"] == f"/assets/{world.asset.id}"
    page = client.get(answer.headers["location"]).text
    assert _seen(page, *EVERYTHING) == {REPAIR, MOVE}


def test_moves_and_repairs_name_people_and_suppliers_as_their_lists_do(db, world):
    """The Moves and Repairs lists drop those columns for the same reader (register/services/queue_lists.operations)."""
    names = ("Zzperson", "zzmover@example.test", "zzopener@example.test")
    without = world.read(_custom(db, "No names", world.a, {"assets": "view"}))
    assert not _seen(without, *names, "Zzsupplier") and MOVE in without and REPAIR in without
    assert _seen(world.read(_custom(db, "Names", world.a, {"assets": "view", "people": "view"})), *names) == set(names)


def test_a_move_in_transit_and_a_closed_repair_name_nobody(db, world):
    """The other state of each card: an open move, a received one, a closed repair and a recorded data check."""
    ends = dict(moved_on=date(2026, 12, 2), to_user_id=world.people["staff"].id, received_by="zzreceiver@example.test")
    received = AssetMove(asset_id=world.asset.id, to_user_name="Zzarrived", status="received",
                         received_at=datetime(2026, 12, 3), moved_by="zzmover@example.test", **ends)
    away = AssetMove(asset_id=world.asset.id, to_user_name="Zzaway", status="in_transit", moved_by="zzsender@example.test",
                     moved_on=date(2026, 12, 4), to_user_id=world.people["staff"].id)
    _add(db, received, away)
    repair = db.query(AssetRepair).one()
    _add(db, AssetRepair(asset_id=world.asset.id, fault="Zzclosed", supplier_id=repair.supplier_id, outcome="repaired",
                         opened_by="zzopener@example.test", closed_at=datetime(2026, 12, 5)))
    repair.supplier_id, repair.data_check = None, "wiped"
    repair.data_checked_by, repair.data_checked_at = "zzchecker@example.test", datetime(2026, 12, 1)
    db.commit()
    names = ("Zzarrived", "Zzaway", "zzsender@example.test", "zzreceiver@example.test", "zzchecker@example.test", "Zzsupplier")
    without = world.read(_custom(db, "No names", world.a, {"assets": "view"}))
    assert not _seen(without, *names) and "In transit" in without and "Zzclosed" in without
    named = _custom(db, "Names", world.a, {"assets": "view", "people": "view", "suppliers": "view"})
    assert _seen(world.read(named), *names) == set(names)


def test_saving_a_repair_keeps_a_supplier_the_editor_may_not_see(db, world):
    repair = db.query(AssetRepair).one()
    repair.repaired_by = "Zzworkshop"
    db.commit()
    client = world.client(_custom(db, "Mender", world.a, {"assets": "edit"}))
    page = client.get(f"/assets/{world.asset.id}").text
    assert "Zzworkshop" not in page
    form = document_fromstring(page).xpath("//form[contains(@action, '/repairs/') and contains(@action, '/update')]")[0]
    assert "Zzsupplier" not in page and not form.xpath(".//select[@name='supplier_id']")
    answer = client.post(form.get("action"), data={**dict(form.form_values()), "fault": "Zzfault again",
                                                   "supplier_id": "", "repaired_by": "Someone else"})
    assert answer.status_code == 303
    db.expire_all()
    assert (repair.fault, repair.supplier_id, repair.repaired_by) == ("Zzfault again", world.linked.supplier.id, "Zzworkshop")
    seer = world.client(_custom(db, "Buyer", world.a, {"assets": "edit", "suppliers": "view"}))
    assert seer.post(form.get("action"), data={"csrf_token": seer.csrf, "repaired_by": "Someone else"}).status_code == 303
    db.expire_all()
    assert (repair.supplier_id, repair.repaired_by) == (None, "Someone else")


def test_the_history_of_a_move_and_a_repair_names_no_more_than_their_cards(db, world, make_asset):
    """Written by the services themselves: a move, a move in transit with no reason, and a changed repair."""
    asset, editor = make_asset(name="Travelling laptop", company_id=world.a.id, lifecycle_stage="in_use"), world.people["editor"]
    first, second = _person(db, "Zzfirst", "staff", world.a), _person(db, "Zzsecond", "staff", world.a)
    office = _add(db, Location(name="Main office"))
    moves.move(db, asset, editor, {"to_user_id": str(first.id), "to_location_id": str(office.id)})
    asset.location_id = None
    db.flush()
    row = moves.move(db, asset, editor, {"to_user_id": str(second.id), "send_in_transit": "on"})
    moves.confirm_receipt(db, row, editor)
    asset.assigned_user_id = None  # who holds it now is the asset's own field, not a linked record
    repair = repairs.open_new(db, asset, editor, {"fault": "Broken", "repaired_by": "Zzoldshop"})
    repairs.update(db, repair, editor, {"fault": "Broken", "repaired_by": "Zznewshop", "supplier_id": str(world.linked.supplier.id)})
    db.commit()
    names = ("Zzfirst", "Zzsecond", "Zzoldshop", "Zznewshop", "Zzsupplier")
    text = world.read(_custom(db, "No names", world.a, {"assets": "view"}), asset)
    assert not _seen(text, *names, "repaired_by", "supplier_id")
    assert f"Moved {asset.asset_tag}: location none to Main office</b>" in text and f"Sent in transit {asset.asset_tag}</b>" in text
    assert "Sent in transit" in text and f"Changed the repair of {asset.asset_tag}" in text
    both = world.read(_custom(db, "Names", world.a, {"assets": "view", "people": "view", "suppliers": "view"}), asset)
    assert _seen(both, *names) == set(names) and "Sent to Zzsecond" in both
    # The reason keeps the name as it was; the move's own copy may since have been erased or changed.
    row.to_user_name = "Erased person"
    db.commit()
    assert not _seen(world.read(db.query(User).filter_by(display_name="No names").one(), asset), *names)


def test_the_stage_history_repeats_a_place_and_a_reason_of_its_own():
    def stage(reason):
        return SimpleNamespace(changed_at=None, from_stage="in_use", to_stage="in_transit", reason=reason, changed_by="x")

    rows = [stage(reason) for reason in ("Sent to Main office", "Sent to Zzsecond", "Office closing", None)]
    card = {"open": None, "history": [SimpleNamespace(to_location_name="Main  office", to_user_name="Zzsecond")]}

    def reasons(card, **allowed):
        return [r.reason for r in linked_records.stage_history(rows, card, linked_records.Access(**allowed))]

    assert reasons(card) == ["Sent to Main office", "Sent in transit", "Office closing", None]
    assert reasons(None) == ["Sent in transit", "Sent in transit", "Office closing", None]
    assert reasons(card, people=True) == [r.reason for r in rows]


def test_an_accepted_suggestion_names_no_contract_to_someone_without_contracts():
    stored = SimpleNamespace(at=None, actor="x", action="update", summary="Accepted suggestion 4 for it",
                             changes={"links": [None, ["covered_by contract 12", "depends_on asset 3"]]})
    only = SimpleNamespace(**{**vars(stored), "changes": {"links": [None, ["covered_by contract 12"]]}})

    def changes(contracts):
        return [e.changes for e in linked_records.history([stored, only], linked_records.Access(contracts=contracts))]

    assert changes(False) == [{"links": [None, ["depends_on asset 3"]]}, None]
    assert changes(True) == [stored.changes, only.changes]
    assert linked_records.OBSERVED_SOURCE == suggestion_actions.OBSERVED_SOURCE


def test_requests_are_gone_while_their_module_is_off(db, world):
    modules.save(db, {**{key: True for key in modules.MODULES}, "software_requests": False}, "tests")
    db.commit()
    assert _seen(world.read(world.people["admin"]), *EVERYTHING) == {CONTRACT, REPAIR, MOVE}


def test_a_refused_new_link_draws_the_page_with_the_same_limits(db, world):
    client = world.client(_custom(db, "Linker", world.a, {"assets": "edit"}))
    page = client.post(f"/assets/{world.asset.id}/links", data={"csrf_token": client.csrf, "to_asset_id": ""}).text
    assert "Choose the asset to link to." in page and "tab=contracts" not in page and not _seen(page, *EVERYTHING)


# ------------------------------------------------------------------ the record itself: company and tag limit

@pytest.mark.parametrize("role", ["viewer", "editor", "admin", "owner"])
def test_another_companys_contract_and_asset_are_left_out(db, world, make_asset, role):
    """An asset moved between companies keeps its links, so its page meets records of the company it left."""
    moved = make_asset(name="Moved laptop", company_id=world.b.id)
    theirs = _link(db, moved, "-B")
    other = make_asset(name="Zzbravo server", company_id=world.b.id)
    _add(db, AssetLink(from_asset_id=moved.id, to_asset_id=other.id, relation="depends_on"),
         AssetLink(from_asset_id=other.id, to_asset_id=moved.id, relation="depends_on"),
         AssetLink(from_asset_id=moved.id, to_asset_id=world.asset.id, relation="depends_on"),
         ContractAsset(contract_id=world.linked.contract.id, asset_id=moved.id))
    for linked in (other, world.asset):
        audit.record(db, "zz", "link_add", "asset", moved.id, f"Linked it to {linked.name}", {"related_asset_id": [None, linked.id]})
        audit.record(db, "zz", "update", "asset", moved.id, f"It depends on {linked.name} (observed)",
                     {"links": [None, [f"depends_on asset {linked.id}"]], "source": [None, linked_records.OBSERVED_SOURCE]})
        audit.record(db, "zz", asset_merge.ACTION, "asset", moved.id, f"Merged {linked.name} into it", {"related_asset_id": [None, linked.id]})
    gone = {"related_asset_id": [None, 99999999]}  # deleted since
    audit.record(db, "zz", "link_add", "asset", moved.id, "Linked it to Zzgone", gone)
    audit.record(db, "zz", "link_add", "asset", moved.id, "Linked it to Zzold before 3.19.0")
    companies.move_asset(db, moved, world.a.id, "tests")
    db.flush()
    audit.record(db, "zz", "link_add", "asset", moved.id, "Linked it to a since deleted asset", gone)
    audit.record(db, "zz", "link_add", "asset", moved.id, "Linked it to Zzbravo afterwards", {"related_asset_id": [None, other.id]})
    db.commit()
    client = world.client(world.people[role])
    contracts = client.get(f"/assets/{moved.id}?tab=contracts").text
    rows = document_fromstring(contracts).xpath("//h2[.='Linked contracts']/following-sibling::div//tbody/tr")
    assert [row.xpath("string(td[1])") for row in rows] == [CONTRACT] and CONTRACT + "-B" not in contracts
    assert client.get(f"/contracts/{theirs.contract.id}").status_code == 404  # the contract's own page agrees
    links = client.get(f"/assets/{moved.id}?tab=relationships").text
    assert "Zzbravo" not in links and links.count(f'href="/assets/{world.asset.id}"') >= 1
    history = client.get(f"/assets/{moved.id}?tab=history").text
    shown = {"Linked it to Alpha laptop", "It depends on Alpha laptop (observed)", "Merged Alpha laptop into it",
             "Linked it to a since deleted asset", f"Moved {moved.asset_tag} from"}
    assert _seen(history, *shown, "Zzbravo", "Zzgone", "Zzold") == shown
    # The rows that belong to the asset came with it.
    overview = client.get(f"/assets/{moved.id}").text
    assert _seen(overview, REQUEST + "-B", REPAIR + "-B", MOVE + "-B") == {REQUEST + "-B", REPAIR + "-B", MOVE + "-B"}


def test_only_hidden_contracts_read_as_none(db, world, make_asset):
    asset = make_asset(name="Plain laptop", company_id=world.a.id)
    foreign = _add(db, Contract(name="Zzforeign", kind="subscription", status="upcoming", company_id=world.b.id))
    _add(db, ContractAsset(contract_id=foreign.id, asset_id=asset.id))
    page = world.client(world.people["admin"]).get(f"/assets/{asset.id}?tab=contracts").text
    assert "No linked contracts." in page and "Zzforeign" not in page


def test_the_other_company_opens_none_of_it(db, world):
    for role in ("viewer", "admin"):
        client = world.client(_person(db, f"Bravo {role}", role, world.b))
        assert client.get(f"/assets/{world.asset.id}").status_code == 404
        assert client.get(f"/a/{world.asset.asset_tag}").status_code == 404


def test_a_tag_limit_reaches_the_linked_records(db, world, make_asset):
    office = tags.create_tag(db, "Office", "tests")
    hidden = make_asset(name="Zzhidden server", company_id=world.a.id)
    _link(db, hidden, "-H")
    _add(db, AssetTag(asset_id=world.asset.id, tag_id=office.id),
         AssetLink(from_asset_id=world.asset.id, to_asset_id=hidden.id, relation="depends_on"))
    limited = _person(db, "Limited", "editor", world.a)
    paid_rows.set_limits(db, [office.id], user=limited)
    db.commit()
    text = world.read(limited)
    assert _seen(text, *EVERYTHING) == set(EVERYTHING) and "Zzhidden" not in text
    assert not _seen(text, *(word + "-H" for word in EVERYTHING))
    client = world.client(limited)
    assert client.get(f"/assets/{hidden.id}").status_code == 404
    assert client.get(f"/a/{hidden.asset_tag}").status_code == 404


def _context(db, user, asset):
    """Everything the page would be given, whichever tab is open."""
    found = [asset_routes._detail_context(db, asset, tab, user=user) for tab in ("overview", "contracts", "relationships")]
    return {"requests": found[0]["requests"], "repairs": found[0]["repairs_card"], "moves": found[0]["moves_card"],
            "mailbox": found[0]["mailbox"], "contracts": found[1]["contracts"],
            "links": found[2]["links_out"] + found[2]["links_in"]}


def test_an_asset_out_of_reach_gives_the_page_nothing(db, world):
    """The page's own 404 comes first. The gate refuses by itself as well, whoever calls it next."""
    office = tags.create_tag(db, "Office", "tests")
    limited = _person(db, "Limited", "editor", world.a)
    paid_rows.set_limits(db, [office.id], user=limited)
    world.asset.owner_id = world.box.owner_id = world.people["staff"].id  # staff find them, on My items only
    _add(db, AssetLink(from_asset_id=world.asset.id, to_asset_id=world.box.id, relation="depends_on"))
    contracts_only = _custom(db, "Contracts only", world.a, {"contracts": "edit", "requests": "edit", "apps": "edit"})
    db.commit()
    readers = [None, world.people["staff"], contracts_only, limited, _person(db, "Bravo admin", "admin", world.b)]
    for reader in readers:
        for asset in (world.asset, world.box):
            assert not any(_context(db, reader, asset).values()), reader and reader.display_name
    full = _context(db, world.people["editor"], world.asset)
    assert full["requests"] and full["contracts"] and full["repairs"] and full["moves"] and full["links"]
    assert access.current(db) is None  # the limited reader was refused by the gate, not by a limit on this session


def test_the_page_is_not_given_a_kind_the_reader_may_not_view(db, world):
    """The template and the address refuse the Contracts tab as well, so what they are given is checked on its own."""
    def given(name, areas):
        reader = _custom(db, name, world.a, areas)
        return {key for asset in (world.asset, world.box) for key, value in _context(db, reader, asset).items() if value}

    assert given("Assets", {"assets": "view"}) == {"repairs", "moves"}
    assert given("And contracts", {"assets": "view", "contracts": "view"}) == {"repairs", "moves", "contracts"}
    assert given("And requests", {"assets": "view", "requests": "view"}) == {"repairs", "moves", "requests"}


# ------------------------------------------------------------------ mailboxes

@pytest.mark.parametrize("role, sees", [("viewer", False), ("editor", True), ("admin", True), ("owner", True)])
def test_a_mailbox_shows_to_those_who_may_open_mailboxes(world, role, sees):
    text = world.read(world.people[role], world.box)
    assert _seen(text, MAILBOX, "From Exchange Online", "Zzdelegate") == ({MAILBOX, "From Exchange Online", "Zzdelegate"}
                                                                          if sees else set())


def test_a_custom_role_needs_apps_for_a_mailbox_and_people_for_its_person(db, world):
    without = world.read(_custom(db, "Assets", world.a, {"assets": "view", "people": "view"}), world.box)
    assert not _seen(without, MAILBOX, "Zzdelegate", "Zzlinked")
    apps = world.read(_custom(db, "Apps", world.a, {"assets": "view", "apps": "view"}), world.box)
    assert MAILBOX in apps and "Zzdelegate" in apps and "Zzlinked" not in apps and f"/people/{world.linked_person.id}" not in apps
    both = world.read(_custom(db, "Both", world.a, {"assets": "view", "apps": "view", "people": "view"}), world.box)
    assert "Zzlinked" in both and f"/people/{world.linked_person.id}" in both


def test_a_mailbox_does_not_deny_a_person_it_leaves_out(db, world):
    apps = world.read(_custom(db, "Apps", world.a, {"assets": "view", "apps": "view"}), world.box)
    assert MAILBOX in apps and "Not linked to a person" not in apps


def test_a_mailbox_of_another_companys_tenant_is_left_out(db, world, make_asset):
    moved = make_asset(name="Moved mailbox", category="mailbox", company_id=world.a.id)
    _mailbox(db, moved, TENANT_B)
    assert not _seen(world.read(world.people["owner"], moved), MAILBOX, "From Exchange Online", "Zzdelegate")
    context = asset_routes._detail_context(db, moved, "overview", user=world.people["owner"])
    assert context["mailbox"] is None and [key for key in context if key.startswith("mailbox")] == ["mailbox"]


# ------------------------------------------------------------------ what the asset's own words say

def test_the_journey_from_a_request_to_a_reader_who_may_not_see_it(db, world):
    """Approve, create the asset, open it as three readers, then read the stored history again."""
    request = _add(db, SoftwareRequest(application_name="Billing", fs_ticket="ZZ-9001", decision="approved",
                                       application_type="web_saas"))
    editor = world.client(world.people["editor"])
    answer = editor.post(f"/requests/{request.id}/create-asset", data={"csrf_token": editor.csrf})
    assert answer.status_code == 303
    db.expire_all()
    asset = db.get(SoftwareRequest, request.id).asset
    assert answer.headers["location"] == f"/assets/{asset.id}"
    asset.notes += " Kept by Finance.\nSecond line."
    db.commit()
    text = world.read(_custom(db, "Assets only", world.a, {"assets": "edit", "contracts": "view"}), asset)
    assert "ZZ-9001" not in text and "software request" not in text.lower()
    assert f"Created {asset.asset_tag}</b>" in text and "Kept by Finance." in text and "Second line." in text
    for reader in (world.people["viewer"], _custom(db, "Asker", world.a, {"assets": "view", "requests": "view"})):
        shown = world.read(reader, asset)
        assert f"Created {asset.asset_tag} from software request ZZ-9001" in shown and "Created from software request ZZ-9001." in shown
    # Only the page is shortened: the audit record and the notes are as they were written.
    stored = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=asset.id, action="create").one()
    assert stored.summary.endswith("from software request ZZ-9001") and "ZZ-9001" in stored.changes["notes"][1]
    assert "ZZ-9001" in asset.notes


def test_a_merge_counts_only_the_kinds_the_reader_may_view(db, world, make_asset):
    target = make_asset(name="Survivor", company_id=world.a.id)
    source_id = world.asset.id
    asset_merge.merge(db, db.get(type(target), source_id), target, world.people["admin"])
    events = {}
    for name, areas in {"none": {}, "contracts": {"contracts": "view"}, "requests": {"requests": "view"}}.items():
        reader = _custom(db, f"Merge {name}", world.a, {"assets": "view", **areas})
        events[name] = _main(world.client(reader).get(f"/assets/{target.id}?tab=history").text)
    labels = ("Contract links", "Software requests", "Repairs", "Moves")
    assert _seen(events["none"], *labels) == {"Repairs", "Moves"}
    assert _seen(events["contracts"], *labels) == {"Contract links", "Repairs", "Moves"}
    assert _seen(events["requests"], *labels) == {"Software requests", "Repairs", "Moves"}


def test_a_merge_that_moved_only_restricted_records_says_nothing_moved():
    row = AuditEvent(actor="a", action="merge", summary="Merged", changes={"merged_from": [None, "HW-1"],
                                                                         "moved": [None, {"Microsoft 365 records": 1}]})
    shown = linked_records.history([row], linked_records.Access(operations=True))[0]
    assert shown.changes == {"merged_from": [None, "HW-1"]}
    assert "moved" in linked_records.history([row], linked_records.Access(microsoft=True))[0].changes


@pytest.mark.parametrize("text, left", [
    ("Created from software request SR-1.", ""), ("Created from software request #12.\nMine", "Mine"),
    ("Created from software request SR 1.2. Mine", "Mine"), ("Asked for in SR-1.", "Asked for in SR-1."), (None, ""),
])
def test_only_the_registers_own_sentence_leaves_the_notes(text, left):
    asset = SimpleNamespace(notes=text)
    assert linked_records.notes(asset, linked_records.NOTHING) == left
    assert linked_records.notes(asset, linked_records.Access(requests=True)) == (text or "")


# ------------------------------------------------------------------ order and cost

def test_contracts_keep_their_order(db, world, make_contract):
    for name, end in (("Zlast", None), ("Zfirst", date(2027, 1, 1)), ("Zlater", date(2028, 1, 1))):
        contract = make_contract(name=name, end_date=end, company_id=world.a.id)
        _add(db, ContractAsset(contract_id=contract.id, asset_id=world.asset.id))
    page = world.client(world.people["viewer"]).get(f"/assets/{world.asset.id}?tab=contracts").text
    names = ("Zfirst", CONTRACT, "Zlater", "Zlast")
    assert sorted(names, key=page.index) == list(names)


@pytest.mark.parametrize("view", ["", "?tab=contracts", "?tab=relationships", "?tab=history"])
def test_more_linked_records_cost_no_more_queries(app, db, world, make_asset, view):
    client = world.client(_custom(db, "Counter", world.a, {"assets": "view", "contracts": "view", "requests": "view",
                                                           "suppliers": "view", "people": "view"}))
    seen = []
    event.listen(app.state.engine, "before_cursor_execute", lambda *args: seen.append(args[2]))

    def cost():
        client.get(f"/assets/{world.asset.id}{view}")
        seen.clear()
        assert client.get(f"/assets/{world.asset.id}{view}").status_code == 200
        return len(seen)

    before = cost()
    closed = db.query(AssetRepair).one().opened_at + timedelta(days=1)
    for repair in db.query(AssetRepair):
        repair.closed_at, repair.outcome = closed, "repaired"
    for number in range(6):
        _link(db, world.asset, f"-{number}")
        for repair in db.query(AssetRepair).filter(AssetRepair.closed_at.is_(None)):
            repair.closed_at, repair.outcome = closed, "repaired"
        other = make_asset(name=f"Other {number}", company_id=world.a.id)
        _add(db, AssetLink(from_asset_id=world.asset.id, to_asset_id=other.id, relation="depends_on"))
    assert cost() <= before
