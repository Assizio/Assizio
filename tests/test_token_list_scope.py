"""Whose tokens and service accounts an administrator sees (app/platform/services/token_lists.py): their own company's,
never a service account with no company, and nothing for anyone who may not review accounts."""
import pytest
from fastapi import HTTPException
from starlette.datastructures import QueryParams

from app.models import Company, ServiceAccount, User, issue_token
from app.platform.services import access, token_lists
from tests.test_tag_access_foundation import _limit, _tag, _user


@pytest.fixture
def people(db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    far = Company(name="Elsewhere", name_key="elsewhere")
    db.add(far)
    db.flush()
    found = {"home": admin, "far": _user(db, "admin"), "colleague": _user(db, "editor"), "viewer": _user(db, "viewer"),
             "limited": _user(db, "admin")}
    found["far"].company_id = far.id
    _limit(db, found["limited"], _tag(db, "Office A"))
    # The home admin made every service account, so the creator's company must not decide who sees it.
    accounts = {name: ServiceAccount(name=f"{name} feed", role="viewer", company_id=company, created_by=admin.id)
                for name, company in (("home", admin.company_id), ("far", far.id), ("unallocated", None))}
    db.add_all(accounts.values())
    db.flush()
    for name in ("home", "far", "colleague"):
        issue_token(db, f"{name} personal", found[name], ("read",), 90)
    for name, account in accounts.items():
        issue_token(db, f"{name} service", admin, ("read",), 90, service_account=account)
    db.commit()
    return found


ACCOUNTS = {"home": {"home feed"}, "far": {"far feed"}}
TOKENS = {"home": {"home personal", "colleague personal", "home service"}, "far": {"far personal", "far service"}}


@pytest.mark.parametrize("who", ACCOUNTS)
def test_queries_and_pages_show_one_company(db, people, who):
    actor = people[who]
    access.install(db, actor)
    assert {row.name for row in token_lists.services(db, actor)} == ACCOUNTS[who]
    assert {row.name for row in token_lists.tokens(db, actor)} == TOKENS[who]
    page = token_lists.service_page(db, actor, QueryParams(""))
    assert {row.name for row in page["accounts"]} == ACCOUNTS[who] and set(page["counts"].values()) == {1}
    assert {row.name for row in token_lists.token_page(db, actor, QueryParams(""))["tokens"]} == TOKENS[who]


@pytest.mark.parametrize("who", ["viewer", "colleague", "limited"])
def test_nobody_else_gets_a_list(db, people, who):
    actor = people[who]
    access.install(db, actor)
    for read in (token_lists.services, token_lists.tokens):
        with pytest.raises(HTTPException) as caught:
            read(db, actor)
        assert caught.value.status_code == 403
