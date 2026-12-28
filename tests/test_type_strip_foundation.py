"""The type strip above the asset list (2.40.0, docs/SIDE-PANELS-SPEC.md, design calls 19 to 21): counts through the
person's scope with every filter except Category, one statement, which categories it lists, what each link keeps and
drops, and that each count is the total of the list its link opens."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlsplit

from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import event

from app.models import Category, User
from app.register.services import asset_filters, categories, type_strip
from app.register.services.search_scope import scope_for
from tests.html_query import one

_n = [0]


def _user(db, role):
    _n[0] += 1
    user = User(email=f"strip-{role}-{_n[0]}@example.test", display_name=f"Strip {role} {_n[0]}", role=role,
                is_active=True)
    db.add(user)
    db.commit()
    return user


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    assert client.post(f"/test/sign-in/{user.id}").status_code == 200
    return client


def _estate(db, make_asset, staff=None):
    make_asset(name="Laptop A", category="hardware", subtype="Laptop", lifecycle_stage="in_use")
    make_asset(name="Laptop B", category="hardware", subtype="Laptop", lifecycle_stage="in_stock")
    make_asset(name="Server C", category="hardware", subtype="Server", lifecycle_stage="in_use")
    make_asset(name="Payroll SaaS", category="cloud_service", lifecycle_stage="in_use")
    make_asset(name="Policy", category="record", subtype="Policy", lifecycle_stage="retired")
    if staff is not None:
        make_asset(name="Staff laptop", category="hardware", subtype="Laptop", lifecycle_stage="in_use",
                   assigned_user_id=staff.id)


def _strip(page: str) -> list[tuple[str, int, str, bool]]:
    """Read (key, count, href, current) in strip order, decoding each href once."""
    doc = document_fromstring(page)
    strips = doc.xpath("//nav[@aria-label='Asset types']")
    if not strips:
        assert not doc.xpath("//*[@data-strip-key]")
        return []
    links = one(strips, "asset type strip").xpath(".//a")
    assert links and links == doc.xpath("//*[@data-strip-key]")
    out = []
    for link in links:
        count = link.get("data-strip-count", "")
        assert re.fullmatch(r"\d+", count) and link.get("href")
        out.append((link.attrib["data-strip-key"], int(count), link.attrib["href"], link.get("aria-current") == "true"))
    return out


def _total(page: str) -> int:
    m = re.search(r'&middot; (\d+) asset', page) or re.search(r'(\d+) assets? match', page)
    if m:
        return int(m.group(1))
    return 0


def test_counts_use_every_filter_but_category_and_the_persons_scope(app, db, make_asset):
    staff = _user(db, "staff")
    viewer = _user(db, "viewer")
    _estate(db, make_asset, staff)
    flt = asset_filters.parse(db, {"stage": ["in_use"], "category": ["record"], "not_category": ["cloud_service"]})
    register = type_strip.counts(db, flt, scope_for(viewer))
    assert register == {"hardware": 3, "cloud_service": 1}
    # Staff reach no list, but the scope still decides: only the asset on their own My items counts.
    assert type_strip.counts(db, flt, scope_for(staff)) == {"hardware": 1}
    assert type_strip.counts(db, flt, scope_for(None)) == {}


def test_the_counts_are_one_statement(app, db, make_asset):
    viewer = _user(db, "viewer")
    _estate(db, make_asset)
    flt = asset_filters.parse(db, {"stage": ["in_use", "in_stock"]})
    seen: list[str] = []

    def record(conn, cursor, statement, params, context, executemany):
        seen.append(statement)

    categories.registry(db)
    scope = scope_for(viewer)  # 2.44.0: working out the scope reads the person's limits, before the count
    event.listen(app.state.engine, "before_cursor_execute", record)
    try:
        type_strip.counts(db, flt, scope)
    finally:
        event.remove(app.state.engine, "before_cursor_execute", record)
    assert len(seen) == 1 and "GROUP BY" in seen[0].upper()


def test_items_all_first_then_categories_with_assets_in_their_order(app, db, make_asset):
    viewer = _user(db, "viewer")
    _estate(db, make_asset)
    reg = categories.registry(db)
    flt = asset_filters.parse(db, {})
    items = type_strip.build(db, flt, scope_for(viewer), reg, [])
    keys = [item.key for item in items]
    assert keys[0] == "" and items[0].label == "All" and items[0].count == 5 and items[0].current
    expected = [key for key in reg.entries if key in {"hardware", "cloud_service", "record"}]
    assert keys[1:] == expected
    assert {item.key: item.count for item in items[1:]} == {"hardware": 3, "cloud_service": 1, "record": 1}
    assert all(item.icon.startswith("i-") for item in items[1:])


def test_a_picked_category_with_nothing_left_stays_listed_and_current(app, db, make_asset):
    viewer = _user(db, "viewer")
    _estate(db, make_asset)
    flt = asset_filters.parse(db, {"category": ["facility"]})
    items = type_strip.build(db, flt, scope_for(viewer), categories.registry(db), [])
    picked = [item for item in items if item.key == "facility"]
    assert picked and picked[0].count == 0 and picked[0].current
    assert not items[0].current


def test_hidden_categories_with_assets_are_listed_by_their_label(app, db, make_asset):
    viewer = _user(db, "viewer")
    _estate(db, make_asset)
    categories.set_active(db, "record", False, "admin@example.test")
    db.commit()
    items = type_strip.build(db, asset_filters.parse(db, {}), scope_for(viewer), categories.registry(db), [])
    record = [item for item in items if item.key == "record"]
    assert record and record[0].label == categories.registry(db).label("record")


def test_links_keep_every_other_filter_and_drop_category_not_category_and_page(app, db, make_asset):
    viewer = _user(db, "viewer")
    _estate(db, make_asset)
    params = [("q", "a"), ("stage", "in_use"), ("category", "record"), ("category", "hardware"),
              ("not_category", "facility"), ("name_contains", "op"), ("seen_by_any", "tenable"), ("page", "3")]
    flt = asset_filters.parse(db, _multi(params))
    keep = [("sort", "name"), ("dir", "desc"), ("alert", "new"), ("page", "2"), ("not_category", "record")]
    items = type_strip.build(db, flt, scope_for(viewer), categories.registry(db), keep)
    assert not any(item.current for item in items)   # several categories and a not-category: nothing is current
    for item in items:
        pairs = parse_qsl(urlsplit(item.href).query)
        names = [k for k, _ in pairs]
        assert urlsplit(item.href).path == "/assets"
        assert "page" not in names and "not_category" not in names
        for kept in (("q", "a"), ("stage", "in_use"), ("name_contains", "op"), ("seen_by_any", "tenable"),
                     ("sort", "name"), ("dir", "desc"), ("alert", "new")):
            assert kept in pairs, (item.key, kept)
        assert [v for k, v in pairs if k == "category"] == ([item.key] if item.key else [])


def _multi(pairs):
    out: dict[str, list[str]] = {}
    for k, v in pairs:
        out.setdefault(k, []).append(v)
    return out


def _check_page(client, path):
    page = client.get(path)
    assert page.status_code == 200
    return page.text


def test_each_count_is_the_total_of_the_list_its_link_opens_for_every_register_role(app, db, make_asset, admin_client):
    _estate(db, make_asset)
    clients = {"admin": admin_client, "editor": _client(app, _user(db, "editor")),
               "viewer": _client(app, _user(db, "viewer"))}
    for role, client in clients.items():
        for start in ("/assets", "/assets?stage=in_use", "/assets?stage=in_use&category=record&sort=name&dir=desc",
                      "/assets?not_category=hardware&q=a"):
            strip = _strip(_check_page(client, start))
            assert strip and strip[0][0] == "", (role, start)
            for key, count, href, _current in strip:
                opened = _check_page(client, href)
                assert _total(opened) == count, (role, start, key, href)
                # The link it opens marks that item as current.
                again = [item for item in _strip(opened) if item[0] == key]
                assert again and again[0][3], (role, href)


def test_staff_never_see_the_strip(app, db, make_asset):
    staff = _user(db, "staff")
    _estate(db, make_asset, staff)
    assert _client(app, staff).get("/assets").status_code == 403


def test_the_strip_pauses_for_a_category_the_registry_does_not_know(app, db, make_asset):
    viewer = _user(db, "viewer")
    _estate(db, make_asset)
    page = _check_page(_client(app, viewer), "/assets?category=nonsense")
    assert "View paused" in page and not _strip(page)
    assert _strip(_check_page(_client(app, viewer), "/assets?all=1"))[0][3]
    assert db.query(Category).count() >= 11
