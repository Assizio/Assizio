"""Help rewrite (2.48.0, issue 89): the two parts, a page per connector, the six figures, and the names the help may use.

What the help names is checked against the code and docs/DEPLOY.md: Microsoft Graph permission names ending in .All
must appear in DEPLOY.md, every `python -m app.cli <command>` must be a command of app/cli.py, and every register link
in the new pages must be a GET route of the app.

Core's tests. Those that need ee/ are in ee/tests/test_help_rewrite.py.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest
from lxml.html import document_fromstring

from app import security
from app.cli import build_parser
from app.models import User
from app.platform.routes.help import PAGES, STAFF_PAGES
from app.platform.services.help_connectors import CONNECTOR_PAGES
from tests.html_query import one, text  # noqa: F401
from tests.template_files import TemplateTree  # noqa: F401
from tests.test_portal_pages import _signed_in  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]


TEMPLATES = TemplateTree()


NEW_PAGES = ("setting-up", "using")


CONNECTOR_KINDS = {
    "defender", "intune", "tenable", "snow", "vcenter", "configmgr", "azure", "aws", "okta", "google_workspace",
    "jamf", "fleetdm", "crowdstrike", "people-import", "licences", "directory", "sharepoint", "mailboxes",
}


def _user(db, role: str, email: str) -> User:
    user = User(email=email, display_name=email.split("@")[0], role=role, is_active=True,
                password_hash=security.hash_password("help rewrite password 123"))
    db.add(user)
    db.commit()
    return user


@pytest.fixture()
def signed_in(app, db) -> dict:
    """One signed-in client per level: admin (the bootstrap admin), editor, viewer and staff."""
    admin = db.query(User).filter_by(email="admin@example.test").one()
    return {
        "admin": _signed_in(app, admin),
        "editor": _signed_in(app, _user(db, "editor", "z4-editor@example.org")),
        "viewer": _signed_in(app, _user(db, "viewer", "z4-viewer@example.org")),
        "staff": _signed_in(app, _user(db, "staff", "z4-staff@example.org")),
    }


def _main_and_source(client, path: str):
    """Keep the raw suffix for source checks and the links after main in the same document."""
    page = client.get(path).text
    main = one(document_fromstring(page).xpath("//main[@id='main']"), path)
    start = re.search(r"<main(?=[\s>])", page, re.I)
    assert start, path
    return main, page[start.start():]


def _main(client, path: str) -> str:
    """Original source for permission names, commands and punctuation."""
    return _main_and_source(client, path)[1]


def _new_pages() -> list[str]:
    return [f"/help/{slug}" for slug in NEW_PAGES] + [f"/help/connectors/{kind}" for kind in CONNECTOR_PAGES]


def _route_regex(path: str) -> re.Pattern:
    parts = re.split(r"(\{[^}]+\})", path)
    return re.compile("".join("[^/]+" if part.startswith("{") else re.escape(part) for part in parts))


def test_the_two_parts_and_the_connector_pages_are_in_the_help_pages():
    assert set(NEW_PAGES) <= set(PAGES)
    assert set(STAFF_PAGES) == {"portal", "signing-in"}
    assert set(CONNECTOR_PAGES) == CONNECTOR_KINDS


def test_new_help_pages_answer_by_role(signed_in):
    assert signed_in["admin"].get("/help/setting-up").status_code == 200
    for role in ("editor", "viewer", "staff"):
        assert signed_in[role].get("/help/setting-up").status_code == 403, role
    for role in ("admin", "editor", "viewer"):
        assert signed_in[role].get("/help/using").status_code == 200, role
    assert signed_in["staff"].get("/help/using").status_code == 403


def test_every_cli_command_the_help_names_is_a_command_of_the_app(signed_in):
    parser = build_parser()
    commands: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            commands |= set(action.choices)
    named: set[str] = set()
    for path in _new_pages():
        named |= set(re.findall(r"python -m app\.cli ([a-z-]+)", _main(signed_in["admin"], path)))
    # Since 3.12.0 (#179) the help names none: customers of the hosted service never run them.
    assert named <= commands, sorted(named - commands)
    assert not named, sorted(named)


def _get_paths(routes, prefix: str = ""):
    """Every GET path of the app, walking routers that hold their own routes (as dev/probes/list_get_routes.py does)."""
    for route in routes:
        inner = getattr(route, "original_router", None) or getattr(route, "router", None)
        if inner is not None and hasattr(inner, "routes") and not hasattr(route, "methods"):
            yield from _get_paths(inner.routes, prefix + getattr(route, "prefix", ""))
            continue
        if "GET" in (getattr(route, "methods", None) or set()):
            yield prefix + getattr(route, "path", "")


def test_every_register_link_in_the_new_pages_is_a_get_route(app, signed_in):
    get_patterns = [_route_regex(path) for path in set(_get_paths(app.routes))]
    assert any(pattern.fullmatch("/help/using") for pattern in get_patterns)
    checked = 0
    for path in _new_pages():
        main, _ = _main_and_source(signed_in["admin"], path)
        for target in main.xpath(".//a/@href | following::a/@href"):
            if not target.startswith("/"):
                continue
            href = target.partition("#")[0].partition("?")[0]
            if href.startswith("/static/"):
                continue
            checked += 1
            assert any(pattern.fullmatch(href) for pattern in get_patterns), (path, href)
    assert checked > 20


def test_every_animated_figure_part_has_a_reduced_motion_rule():
    css = (ROOT / "app" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    block = css.split("/* Help figures (2.48.0, issue 89) */", 1)[1]  # the stylesheet's last block
    animated = set(re.findall(r"\.loop\.is-playing\s+\.([a-z0-9_-]+)", block))
    assert len(animated) >= 12, animated
    media = block.split("@media (prefers-reduced-motion: reduce)", 1)[1]
    still = [name for name in sorted(animated) if f".{name}" not in media]
    assert still == [], still
    assert "#" not in block, "the help figures block holds no hex colours or issue hashes"


def test_no_em_or_en_dashes_in_the_new_help(signed_in):
    for path in _new_pages() + ["/help", "/help/connectors"]:
        text = _main(signed_in["admin"], path)
        assert "\u2014" not in text and "\u2013" not in text, path
    for name in ("help_setting_up.html", "help_using.html", "help_connector.html", "help_index.html"):
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "\u2014" not in text and "\u2013" not in text, name
    source = (ROOT / "app" / "platform" / "services" / "help_connectors.py").read_text(encoding="utf-8")
    assert "\u2014" not in source and "\u2013" not in source
