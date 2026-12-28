"""Saved filters per person (2.22.0, FINAL): migration 0023, models.SavedFilter, app/register/services/saved_filters.py,
app/register/routes/saved_filters.py and the two keys routes/assets.asset_list adds to the list page.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import security
from app.models import SavedFilter, User
from app.register.routes.assets import SORT_FIELDS
from app.register.services import saved_filters as sf



def _owned(db) -> int:
    """People's own saved filters (2.43.0: the shared filters have no owner and are counted elsewhere)."""
    return db.query(SavedFilter).filter(SavedFilter.user_id.isnot(None)).count()

def _user(db, email="viewer@example.test", role="viewer") -> User:
    user = User(email=email, display_name=email.split("@")[0], role=role, is_active=True,
                password_hash=security.hash_password("viewer password 123"))
    db.add(user)
    db.commit()
    return user


def _client(app, user) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    r = c.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    c.csrf_token = r.json()["csrf"]
    return c


# --------------------------------------------------------------------------- the stored query
def test_canonical_order_drops_the_page_and_keeps_sort(db):
    query = sf.canonical_query(db, "?page=3&dir=desc&sort=name&stage=in_use&q=laptop", SORT_FIELDS)
    assert query == "q=laptop&stage=in_use&sort=name&dir=desc"


def test_direction_without_a_sort_is_dropped(db):
    assert sf.canonical_query(db, "stage=in_use&dir=desc", SORT_FIELDS) == "stage=in_use"


@pytest.mark.parametrize("raw,message", [
    ("stage=in_use&evil=1", "unknown parameter: evil"),
    ("category=nope", "cannot be saved: Unknown category: nope"),
    ("stage=in_use&sort=password_hash", "Unknown sort: password_hash"),
    ("stage=in_use&sort=name&dir=sideways", "Unknown direction: sideways"),
    ("", "Choose at least one filter"),
    ("sort=name&dir=asc", "Choose at least one filter"),
    ("q=" + "x" * 1001, "longer than 1000 characters"),
])
def test_refusals(db, raw, message):
    with pytest.raises(sf.SavedFilterError, match=message):
        sf.canonical_query(db, raw, SORT_FIELDS)


def test_a_long_raw_query_is_refused_before_parsing(db):
    """The raw length is checked first, so a huge request is never parsed, even when it would shrink."""
    raw = "stage=in_use&" + "page=1&" * 200
    with pytest.raises(sf.SavedFilterError, match="longer than 1000 characters"):
        sf.canonical_query(db, raw, SORT_FIELDS)


def test_tool_filters_are_kept(db):
    assert sf.canonical_query(db, "not_seen_by=tenable&seen_by=vcenter", SORT_FIELDS) == \
        "seen_by=vcenter&not_seen_by=tenable"


# --------------------------------------------------------------------------- saving
def test_save_then_replace_by_name_ignoring_case(db):
    user = _user(db)
    first, created = sf.save(db, user, "  My   laptops ", "stage=in_use", SORT_FIELDS)
    db.commit()
    assert created and first.name == "My laptops" and first.name_key == "my laptops"
    again, created = sf.save(db, user, "MY LAPTOPS", "stage=in_stock", SORT_FIELDS)
    db.commit()
    assert not created and again.id == first.id and again.query == "stage=in_stock" and again.name == "MY LAPTOPS"
    assert _owned(db) == 1


def test_names_are_per_person(db):
    a, b = _user(db, "a@example.test"), _user(db, "b@example.test")
    sf.save(db, a, "Mine", "stage=in_use", SORT_FIELDS)
    sf.save(db, b, "Mine", "stage=retired", SORT_FIELDS)
    db.commit()
    assert [f.query for f in sf.list_for(db, a)] == ["stage=in_use"]
    assert [f.query for f in sf.list_for(db, b)] == ["stage=retired"]


@pytest.mark.parametrize("name,message", [("", "Give the filter a name"), ("   ", "Give the filter a name"),
                                          ("x" * 101, "at most 100 characters")])
def test_name_rules(db, name, message):
    with pytest.raises(sf.SavedFilterError, match=message):
        sf.save(db, _user(db), name, "stage=in_use", SORT_FIELDS)


def test_at_most_fifty_per_person(db, monkeypatch):
    monkeypatch.setattr(sf, "MAX_PER_PERSON", 3)
    user = _user(db)
    for n in range(3):
        sf.save(db, user, f"f{n}", "stage=in_use", SORT_FIELDS)
    with pytest.raises(sf.SavedFilterError, match="You have 3 saved filters"):
        sf.save(db, user, "one more", "stage=in_use", SORT_FIELDS)
    _, created = sf.save(db, user, "F1", "stage=retired", SORT_FIELDS)  # replacing is still allowed
    assert created is False
    assert sf.MAX_PER_PERSON == 3 and sf.MAX_NAME == 100


def test_listed_by_name(db):
    user = _user(db)
    for name in ("beta", "Alpha", "gamma"):
        sf.save(db, user, name, "stage=in_use", SORT_FIELDS)
    db.commit()
    assert [f.name for f in sf.list_for(db, user)] == ["Alpha", "beta", "gamma"]


# --------------------------------------------------------------------------- only your own
@pytest.mark.parametrize("raw", ["abc", "-1", "99999999999999999999", "", None, "1.5"])
def test_bad_ids_find_nothing(db, raw):
    assert sf.get_own(db, _user(db), raw) is None


def test_someone_elses_filter_is_not_found(db):
    a, b = _user(db, "a@example.test"), _user(db, "b@example.test")
    saved, _ = sf.save(db, a, "Mine", "stage=in_use", SORT_FIELDS)
    db.commit()
    assert sf.get_own(db, b, str(saved.id)) is None
    assert sf.delete(db, b, str(saved.id)) is None
    assert sf.get_own(db, a, str(saved.id)).id == saved.id


def test_deleting_the_person_deletes_their_filters(db):
    user = _user(db)
    sf.save(db, user, "Mine", "stage=in_use", SORT_FIELDS)
    db.commit()
    db.delete(user)
    db.commit()
    assert _owned(db) == 0


# --------------------------------------------------------------------------- routes
def test_save_route_redirects_to_the_saved_view(app, db):
    c = _client(app, _user(db))
    r = c.post("/assets/saved-filters", data={"csrf_token": c.csrf_token, "name": "Retired",
                                              "query": "stage=retired&page=2"})
    assert r.status_code == 303 and r.headers["location"] == "/assets?stage=retired"
    page = c.get("/assets?stage=retired")
    assert 'Saved filter &#34;Retired&#34; saved.' in page.text or 'Saved filter "Retired" saved.' in page.text


def test_a_refused_save_goes_back_with_the_reason(app, db):
    c = _client(app, _user(db))
    r = c.post("/assets/saved-filters", data={"csrf_token": c.csrf_token, "name": "Bad", "query": "evil=1"})
    assert r.status_code == 303 and r.headers["location"] == "/assets?evil=1"
    assert _owned(db) == 0
    assert "unknown parameter: evil" in c.get("/assets").text


def test_a_long_refused_query_goes_back_to_the_plain_list(app, db):
    c = _client(app, _user(db))
    r = c.post("/assets/saved-filters", data={"csrf_token": c.csrf_token, "name": "Long", "query": "q=" + "x" * 1200})
    assert r.status_code == 303 and r.headers["location"] == "/assets"


def test_csrf_is_required(app, db):
    c = _client(app, _user(db))
    r = c.post("/assets/saved-filters", data={"name": "x", "query": "stage=in_use"})
    assert r.status_code == 403 and _owned(db) == 0


def test_staff_cannot_save_or_delete(app, db):
    staff = _user(db, "staff@example.test", role="staff")
    saved, _ = sf.save(db, staff, "Sneaky", "stage=in_use", SORT_FIELDS)
    db.commit()
    c = _client(app, staff)
    assert c.post("/assets/saved-filters", data={"csrf_token": c.csrf_token, "name": "x",
                                                 "query": "stage=in_use"}).status_code == 403
    assert c.post(f"/assets/saved-filters/{saved.id}/delete", data={"csrf_token": c.csrf_token}).status_code == 403


def test_delete_own_and_not_someone_elses(app, db):
    a, b = _user(db, "a@example.test"), _user(db, "b@example.test")
    mine, _ = sf.save(db, a, "Mine", "stage=in_use", SORT_FIELDS)
    theirs, _ = sf.save(db, b, "Theirs", "stage=in_use", SORT_FIELDS)
    db.commit()
    mine_id, theirs_id = mine.id, theirs.id
    c = _client(app, a)
    assert c.post(f"/assets/saved-filters/{theirs_id}/delete", data={"csrf_token": c.csrf_token}).status_code == 404
    assert c.post("/assets/saved-filters/nope/delete", data={"csrf_token": c.csrf_token}).status_code == 404
    r = c.post(f"/assets/saved-filters/{mine_id}/delete", data={"csrf_token": c.csrf_token})
    assert r.status_code == 303 and r.headers["location"] == "/assets"
    db.expire_all()
    assert db.get(SavedFilter, mine_id) is None and db.get(SavedFilter, theirs_id) is not None


def test_the_list_page_gets_own_filters_and_the_current_query(app, db, monkeypatch):
    from app.register.routes import assets as assets_routes

    seen = {}
    real = assets_routes.render

    def spy(request, template, **context):
        seen.update(context)
        return real(request, template, **context)

    monkeypatch.setattr(assets_routes, "render", spy)
    a, b = _user(db, "a@example.test"), _user(db, "b@example.test")
    sf.save(db, a, "Mine", "stage=in_use", SORT_FIELDS)
    sf.save(db, b, "Theirs", "stage=retired", SORT_FIELDS)
    db.commit()
    c = _client(app, a)
    assert c.get("/assets?stage=in_use&sort=name&dir=desc&page=1").status_code == 200
    assert [f.name for f in seen["saved_filters"]] == ["Mine"]
    assert seen["current_query"] == "stage=in_use&sort=name&dir=desc"
    assert c.get("/assets?sort=password_hash&dir=up").status_code == 200
    assert seen["current_query"] == ""


# --------------------------------------------------------------------------- #394: the permitted step
def test_a_role_without_people_cannot_save_an_owner_filter(db):
    from app.models import CustomRole

    role = CustomRole(name="No people", name_key="no people", permissions={"areas": {"assets": "view"}, "actions": []})
    db.add(role)
    db.flush()
    user = User(email="nopeople@example.test", display_name="No people", role="custom", custom_role_id=role.id,
                is_active=True)
    db.add(user)
    db.commit()
    owner = _user(db, "owner@example.test")
    with pytest.raises(sf.SavedFilterError, match="Choose a permitted field"):
        sf.save(db, user, "Mixed", f"stage=in_use&owner={owner.id}", SORT_FIELDS)
    assert sf.list_for(db, user) == []
    with pytest.raises(sf.SavedFilterError, match="Choose a permitted field"):
        sf.save(db, user, "Only owner", f"owner={owner.id}", SORT_FIELDS)
    viewer = _user(db, "viewer2@example.test")
    kept, _ = sf.save(db, viewer, "With owner", f"owner={owner.id}", SORT_FIELDS)
    assert kept.query == f"owner={owner.id}"  # a built-in role keeps it
