"""Every internal link on every Core page leads somewhere (#1006).

A register without the commercial packages used to link to pages that Core does not have: the Explorer, collectors, the
Microsoft 365 directory, leavers and more, most of them from the help pages. These tests load the demo organisation, open
every page a person can reach and follow each address on it. They run with the commercial packages absent, as in the
public download, and with them installed but not licensed.
"""
from __future__ import annotations

import importlib.util
import re
from collections import Counter, defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import jinja2
import pytest
from fastapi.testclient import TestClient
from jinja2 import nodes
from lxml.html import document_fromstring
from starlette.routing import Match

from app.main import create_app
from app.models import User
from app.platform import extensions
from app.platform.services import demo_data, entitlements, modules
from app.templating import template_names
from tests.conftest import _test_router

ORIGIN = "http://testserver"
EE = importlib.util.find_spec("ee") is not None
# What only a register we host (or one with support access on) may say. Read from every page the crawl opens.
HOSTED_CLAIMS = re.compile(
    r"(?:is|are) hosted in the UK|our support team|Assizio support|managed email|in the hosted service|we are told"
    r"|kept off the server for 30 days|(?:taken|copied) every night|for you to (?:install|patch)"
    r"|\b(?<!registers )we (?:read|see|host|keep|answer|upgrade|monitor|run)\b|\bour repl(?:y|ies)\b"
    r"|support accounts? on this register|through support access|Support access is off|Replies to problem reports", re.I)
HIDDEN_SELF_HOSTED_PATHS = (
    "/report", "/my-reports", "/feature-requests", "/admin/problem-reports",
    "/admin/telemetry", "/admin/telemetry/edit",
)
START = "(start)"
MAX_PAGES = 2500  # a guard against a crawl that never ends; reaching it fails the test
# Attributes that hold an address the page opens or fetches. A drawer or menu that fetches a page Core does not have
# fails just as a link does.
ADDRESS = re.compile(r"^(?:href|src|action|formaction|data-(?:[\w-]+-)?(?:href|url|src|action))$")


@dataclass
class Crawl:
    pages: dict[str, str] = field(default_factory=dict)  # address -> markup, for each HTML page that opened
    opened: Counter = field(default_factory=Counter)  # status -> how many addresses answered with it
    dead: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # "404 /address" -> pages holding it
    unrouted: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # forms that post to no route


def _internal(raw: str, page: str) -> str | None:
    """The path and query an address opens on this register, or None when it leaves the register or stays on the page."""
    raw = raw.strip()
    if not raw or raw.startswith("#") or "{" in raw:
        return None
    parts = urlsplit(urljoin(ORIGIN + page, raw))
    if f"{parts.scheme}://{parts.netloc}" != ORIGIN:
        return None
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _addresses(page: str, markup: str) -> Iterator[tuple[str, str]]:
    """(method, address) for everything on the page that opens or fetches part of the register."""
    for node in document_fromstring(markup).iter():
        if not isinstance(node.tag, str):
            continue
        for name, value in node.attrib.items():
            if not ADDRESS.match(name):
                continue
            method = "GET"
            if name in ("action", "formaction"):
                form = node if node.tag == "form" else next(node.iterancestors("form"), None)
                method = (node.get("formmethod") or (form.get("method") if form is not None else "") or "get").upper()
            address = _internal(value, page)
            if address is not None:
                yield method, address


def _route_of(app, method: str, address: str) -> str | None:
    """The pattern of the route that answers an address, with a number in place of each record."""
    path = unquote(urlsplit(address).path)
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
    if any(route.matches(scope)[0] is Match.FULL for route in app.router.routes):
        return re.sub(r"(?<=/)\d+(?=/|$)", "{n}", path)
    return None


def _crawl(app, client: TestClient, starts: list[str], per_record_route: int, per_path: int) -> Crawl:
    """Follow every address from ``starts``. ``per_record_route`` is how many records are opened for one route such as
    /assets/{asset_id}; a route without a record number is always opened. ``per_path`` is how many addresses are opened
    for one path that differ only in their query (filters, sorts and page numbers)."""
    found, seen = Crawl(), set()
    routes, paths = Counter(), Counter()
    queue = deque((address, START) for address in starts)
    holders: dict[str, set[str]] = defaultdict(set)
    while queue:
        address, holder = queue.popleft()
        holders[address].add(holder)
        if address in seen:
            continue
        seen.add(address)
        path = urlsplit(address).path
        shape = re.sub(r"(?<=/)\d+(?=/|$)", "{n}", path)
        if paths[path] >= per_path or ("{n}" in shape and routes[shape] >= per_record_route and not paths[path]):
            continue
        if not paths[path]:
            routes[shape] += 1
        paths[path] += 1
        assert sum(found.opened.values()) < MAX_PAGES, "the crawl did not finish"
        response = client.get(address)
        found.opened[response.status_code] += 1
        if response.status_code == 404 or response.status_code >= 500:
            found.dead[f"{response.status_code} {address}"] = holders[address]
            continue
        if response.is_redirect:
            target = _internal(response.headers["location"], address)
            if target:
                queue.append((target, address))
            continue
        if response.status_code != 200 or not response.headers.get("content-type", "").startswith("text/html"):
            continue
        found.pages[address] = response.text
        for method, linked in _addresses(address, response.text):
            if method == "GET":
                queue.append((linked, address))
            elif _route_of(app, method, linked) is None:
                found.unrouted[f"{method} {linked}"].add(address)
    return found


def _get_paths(routes) -> Iterator[str]:
    """The pages without a record in their address, so a page nothing links to is still read."""
    for route in routes:
        if hasattr(route, "original_router"):
            yield from _get_paths(route.original_router.routes)
        elif "GET" in (getattr(route, "methods", None) or ()) and "{" not in route.path:
            yield route.path


def _linked(dead: dict[str, set[str]]) -> dict[str, set[str]]:
    """The dead addresses some page holds. A starting address may be switched off by a setting, such as the password
    reset without email; that is a dead link only if a page still offers it."""
    held = {address: pages - {START} for address, pages in dead.items()}
    return {address: pages for address, pages in held.items() if pages}


def _report(found: dict[str, set[str]]) -> str:
    return "\n".join(f"{address}  on  {', '.join(sorted(pages)[:4])}" for address, pages in sorted(found.items()))


# ------------------------------------------------------------------ the crawl
@pytest.fixture(params=[
    pytest.param(False, id="core"),
    pytest.param(True, id="unlicensed", marks=pytest.mark.skipif(not EE, reason="the commercial packages are not here")),
])
def core_register(request, settings, tmp_path, monkeypatch):
    """A new register without a commercial module: the public download, then the commercial build with no licence."""
    monkeypatch.delenv("HOSTED_MODE", raising=False)
    extensions.reset_for_tests(allow_ee=request.param)
    app = create_app(replace(settings, licence_key="", data_dir=str(tmp_path)))
    app.include_router(_test_router)
    assert not entitlements.current(app).visible_modules()
    yield app
    app.state.engine.dispose()
    extensions.reset_for_tests(allow_ee=True)


@pytest.fixture()
def core_app(core_register):
    """The same register with the demo organisation, which switches on every optional module Core has."""
    demo_data.load(core_register)
    return core_register


@pytest.mark.parametrize("role, least", [("admin", 200), ("editor", 80), ("viewer", 60), ("staff", 8)])
def test_no_page_links_to_one_core_does_not_have(core_app, role, least):
    _check(core_app, role, least)


def test_a_new_register_has_no_dead_link_while_its_optional_modules_are_off(core_register):
    """The pages of a module answer "not found" while it is off. The demo switches every module on, so it hides this."""
    with core_register.state.session_factory() as db:
        modules.save(db, {key: False for key in modules.MODULES}, "test")
        db.commit()
    _check(core_register, "admin", 100)


def _check(core_app, role: str, least: int) -> None:
    with core_app.state.session_factory() as db:
        user = next((u for u in db.query(User).order_by(User.id) if u.role == role and u.is_active), None)
        if user is None:
            user = User(email=f"{role}@example.test", display_name=role.title(), role=role)
            db.add(user)
            db.commit()
        ident = user.id
    client = TestClient(core_app, follow_redirects=False, raise_server_exceptions=False)
    assert client.post(f"/test/sign-in/{ident}").status_code == 200
    everything = sorted(set(_get_paths(core_app.router.routes))) if role == "admin" else []
    many = 2 if role == "admin" else 1
    found = _crawl(core_app, client, ["/", "/help", *everything], per_record_route=many, per_path=many)

    dead = _linked(found.dead)
    assert not dead, "Links that lead nowhere:\n" + _report(dead)
    assert not found.unrouted, "Forms that post nowhere:\n" + _report(found.unrouted)
    # The crawl reached the pages it is about, so an empty list of dead links means something.
    assert len(found.pages) >= least, sorted(found.pages)
    wanted = {"/help/signing-in"} if role == "staff" else {"/assets", "/people", "/suggestions", "/help/using"}
    if role == "admin":
        wanted |= {"/admin/backups", "/integrations", "/help/setting-up", "/help/backups-telemetry", "/roadmap"}
    crawled_paths = {urlsplit(address).path for address in found.pages}
    assert wanted <= crawled_paths
    assert not (set(HIDDEN_SELF_HOSTED_PATHS) & crawled_paths), (
        f"Self-hosted Core unexpectedly served hosted-support pages: {sorted(set(HIDDEN_SELF_HOSTED_PATHS) & crawled_paths)}"
    )
    for hidden_path in HIDDEN_SELF_HOSTED_PATHS:
        expected = 404 if (role == "admin" or not hidden_path.startswith("/admin/")) else 403
        assert client.get(hidden_path).status_code == expected, (
            f"{hidden_path} should answer {expected} for {role} on default self-hosted Core"
        )
    if role == "staff":
        assert "https://github.com/Assizio/Assizio/issues" in found.pages["/help/portal"]
    else:
        assert "https://github.com/Assizio/Assizio/issues" in found.pages["/help/using"]
    if role == "admin":
        assert "Backups and usage" not in found.pages["/admin/backups"]
        assert "Usage information" not in found.pages["/admin/backups"]

    claims = {}
    for address, markup in found.pages.items():
        if urlsplit(address).path == "/audit":
            continue  # what was recorded at the time, not what the register says now
        words = " ".join(" ".join(document_fromstring(markup).xpath("//body//text()[not(ancestor::script)]")).split())
        if claim := HOSTED_CLAIMS.search(words):
            claims[address] = words[max(0, claim.start() - 60):claim.end() + 60]
    assert not claims, "Pages that say we host this register:\n" + "\n".join(f"{a}: {c}" for a, c in claims.items())


# ------------------------------------------------------------------ the templates
# The crawl sees only what the demo organisation makes a page show. This reads every template of Core instead: an
# address of a commercial page may be written only where the page has asked whether its module may be read.
_ADDRESS_IN_TEXT = re.compile(r"""["'(=](/[a-z][\w./{}-]*)""")


def _entitled_to(test: nodes.Node, names: dict[str, set[str]]) -> set[str]:
    """The modules of which at least one may be read whenever ``test`` is true; empty when it promises nothing."""
    if isinstance(test, nodes.Call) and getattr(test.node, "name", "") == "entitled":
        return {test.args[0].value}
    if isinstance(test, nodes.Name):
        return names.get(test.name, set())
    if isinstance(test, nodes.And):
        # Both sides hold, so the narrower promise does.
        return min((m for m in (_entitled_to(test.left, names), _entitled_to(test.right, names)) if m),
                   key=len, default=set())
    if isinstance(test, nodes.Or):
        left, right = _entitled_to(test.left, names), _entitled_to(test.right, names)
        return left | right if left and right else set()
    return set()


def _ungated(source: str) -> list[tuple[int, str]]:
    """(line, address) for each commercial address in a template that no ``entitled()`` condition covers."""
    tree = jinja2.Environment(extensions=["jinja2.ext.do"]).parse(source)
    names = {node.target.name: _entitled_to(node.node, {}) for node in tree.find_all(nodes.Assign)
             if isinstance(node.target, nodes.Name)}
    out: list[tuple[int, str]] = []

    def check(text: str, line: int, promised: list[set[str]]) -> None:
        for match in _ADDRESS_IN_TEXT.finditer(text):
            needed = set(entitlements.path_modules(match.group(1)))
            if needed and not any(modules <= needed for modules in promised):
                out.append((line + text[:match.start()].count("\n"), match.group(1)))

    def walk(node: nodes.Node, promised: list[set[str]]) -> None:
        if isinstance(node, nodes.Output):
            # "/people/{{ person.id }}/access" is read as one address, "/people/{}/access".
            check("".join(n.data if isinstance(n, nodes.TemplateData) else "{}" for n in node.nodes), node.lineno, promised)
        elif isinstance(node, nodes.Const) and isinstance(node.value, str):
            check('"' + node.value, node.lineno, promised)
        if isinstance(node, (nodes.If, nodes.CondExpr)):
            modules = _entitled_to(node.test, names)
            inner = promised + [modules] if modules else promised
            walk(node.test, promised)
            yes = node.body if isinstance(node, nodes.If) else [node.expr1]
            no = [*node.elif_, *node.else_] if isinstance(node, nodes.If) else [node.expr2] if node.expr2 else []
            for child in yes:
                walk(child, inner)
            for child in no:
                walk(child, promised)
            return
        for child in node.iter_child_nodes():
            walk(child, promised)

    walk(tree, [])
    return out


# A shared component with no caller in Core: whoever calls it asks first.
ASKED_BY_THE_CALLER = {"_explore_actions.html"}


def test_core_templates_ask_before_they_name_a_commercial_page():
    root = Path(__file__).resolve().parents[1]
    core = {name: path for name, path in template_names().items() if path.is_relative_to(root / "app")
            and name not in ASKED_BY_THE_CALLER}
    assert len(core) > 100
    found = [f"{name}:{line} {address}" for name, path in sorted(core.items()) if name.endswith(".html")
             for line, address in _ungated(path.read_text(encoding="utf-8"))]
    assert not found, "Put these inside {% if entitled(...) %}:\n" + "\n".join(found)


@pytest.mark.parametrize("source, bad", [
    ('<a href="/explore">x</a>', 1),
    ('{% if entitled("intelligence") %}<a href="/explore">x</a>{% endif %}', 0),
    ('{% if entitled("identity") %}<a href="/explore">x</a>{% endif %}', 1),
    ('{% if entitled("intelligence") %}y{% else %}<a href="/explore">x</a>{% endif %}', 1),
    ('{% if is_admin or entitled("intelligence") %}<a href="/explore">x</a>{% endif %}', 1),
    ('{% if is_admin and entitled("intelligence") %}<a href="/explore">x</a>{% endif %}', 0),
    ('{% if entitled("intelligence") %}<a href="/integrations/collectors/new">x</a>{% endif %}', 0),
    ('{% if entitled("intelligence") or entitled("identity") %}<a href="/integrations/collectors/new">x</a>{% endif %}', 1),
    ('{% if entitled("intelligence") or entitled("identity") %}<a href="/explore">x</a>{% endif %}', 1),
    ('{% set on = entitled("identity") %}{% if on %}<a href="/directory">x</a>{% endif %}', 0),
    ('{% set href = "/admin/tags/rules/new" if entitled("intelligence") else none %}', 0),
    ('{% set href = "/admin/tags/rules/new" %}', 1),
    ('<a href="/people/{{ id }}/access">x</a>', 1),
    ('<form action="/people/{{ id }}/directory/link">x</form>', 0),
    ('<a href="/reports/checkouts">x</a> <a href="/people/{{ id }}">y</a>', 0),
])
def test_the_template_check_reads_conditions(source, bad):
    assert len(_ungated(source)) == bad


@pytest.mark.parametrize("path, modules", [
    ("/explore/asset/4?direction=downstream", (entitlements.INTELLIGENCE,)),
    ("/people/7/access#roles", (entitlements.IDENTITY,)),
    ("/integrations/collectors/new", (entitlements.INTELLIGENCE,)),
    ("/admin/tags", ()), ("/admin/tags/rules/3", (entitlements.INTELLIGENCE,)),
    ("/people/7", ()), ("/integrations", ()), ("/integrations/intune", ()), ("/reports/checkouts", ()),
    ("/explorer", ()), ("/", ()),
])
def test_an_address_names_the_modules_that_serve_it(path, modules):
    assert entitlements.path_modules(path) == modules
    assert entitlements.path_allowed(entitlements.CORE_ONLY, path) is (not modules)
