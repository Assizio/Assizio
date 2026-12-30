"""The Aurora shell and design system (2.24.0): navigation, page head, components, motion, colour jobs."""
from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.models import Asset, User, today_utc
from app.platform.services import branding as brand
from app.platform.services import nav
from app.templating import expiry_badge
from tests.test_design_guardrails import _templates, has_style_attribute

ROOT = Path(__file__).resolve().parent.parent / "app"
CSS = (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
APP_JS = (ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")


def _client(app, db, role: str, email: str) -> TestClient:
    user = User(email=email, display_name=f"{role.title()} Person", role=role, is_active=True)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.fixture()
def editor_client(app, db):
    return _client(app, db, "editor", "editor@example.test")


@pytest.fixture()
def viewer_client(app, db):
    return _client(app, db, "viewer", "viewer@example.test")


@pytest.fixture()
def staff_client(app, db):
    return _client(app, db, "staff", "staff@example.test")


def _shell(html: str) -> str:
    """The navigation base.html draws around the page (3.0.0): the rail and panel, or the settings list."""
    return html.split('<div class="shell-nav" id="sidebar">', 1)[1].split('<div class="main-col">', 1)[0]


def _rail(html: str) -> str:
    return html.split('<nav class="rail" aria-label="Main">', 1)[1].split("</nav>", 1)[0]


def _panel(html: str) -> str:
    return html.split('<nav class="panel-nav" id="panel-nav"', 1)[1].split("</nav>", 1)[0]


def _hrefs(role: str, **kw) -> set[str]:
    """Every page the navigation model offers a role, whichever area is open."""
    return {i["href"] for g in nav.for_user(role, "", **kw) for i in g["items"]} | {
        g["href"] for g in nav.for_user(role, "", **kw) if g["href"]}


# ------------------------------------------------------------------ navigation (3.0.0 shell, DESIGN.md section 7)
# 3.10.0 (#520): the four pillars, then Requests while the Software requests module is on (it is on by default).
from app.platform import extensions as _extensions

_HAS_EE = bool(_extensions.load().extensions)
RAIL = (
    ["Home", "Inventory", "Graph", "Governance", "Intelligence", "Requests"]
    if _HAS_EE
    else ["Home", "Inventory", "Governance", "Intelligence", "Requests"]
)
RAIL_FOOT = ["Settings", "Help"]
SETTINGS = (
    {
        "People and access": ["People and sign-in", "API tokens", "Service accounts", "AI assistants"],
        "Data sources": ["Relationship evidence", "Connectors", "Mailbox settings"],
        "Register set-up": ["Categories and fields", "Classification", "Tags and limits", "Locations", "Ownership and check-out", "Service desk", "Setup mode", "Modules and modes"],
        "Alerts": ["Email and notifications", "Alerts"],
        "Appearance": ["Branding", "Home dashboard"],
        "System": ["Audit log", "Backups"],
    }
    if _HAS_EE
    else {
        "People and access": ["People and sign-in", "API tokens"],
        "Data sources": ["Connectors"],
        "Register set-up": ["Categories and fields", "Classification", "Tags", "Locations", "Ownership and check-out", "Service desk", "Setup mode", "Modules and modes"],
        "Alerts": ["Email and notifications", "Alerts"],
        "Appearance": ["Branding", "Home dashboard"],
        "System": ["Audit log", "Backups"],
    }
)


def test_admins_get_the_rail_of_areas_with_settings_and_help_at_its_foot(admin_client):
    rail = _rail(admin_client.get("/").text)
    main, foot = rail.split('rail__list--foot', 1)
    assert re.findall(r'<span class="rail__label">([^<]+)</span>', main) == RAIL
    assert re.findall(r'<span class="rail__label">([^<]+)</span>', foot) == RAIL_FOOT
    assert 'href="/requests" title="Software requests"' in rail  # the short label keeps the full name as a title
    assert '<details class="menu account-menu">' in foot and 'action="/logout"' in foot


def test_settings_swaps_the_rail_for_its_own_list_in_six_groups(app, admin_client):
    from dataclasses import replace

    page = admin_client.get("/admin/fields").text
    shell = _shell(page)
    assert '<nav class="rail"' not in shell and '<nav class="settings-nav" aria-label="Settings">' in shell
    assert 'class="settings-nav__back" href="/"' in shell and "data-settings-find" in shell
    found = {}
    for cat, body in re.findall(r'<section class="settings-nav__cat" data-settings-cat>\s*<h3>([^<]+)</h3>(.*?)</section>',
                                shell, re.S):
        found[cat] = re.findall(r'data-settings-item>([^<]+)', body)
    assert found == SETTINGS
    assert '<a class="panel-item" href="/admin/categories" aria-current="page" data-settings-item>' in shell
    assert shell.count('aria-current="page"') == 1
    assert '<div class="app is-settings">' in page
    app.state.settings = replace(app.state.settings, support_access=True)
    hosted_shell = _shell(admin_client.get("/admin/fields").text)
    hosted_found = {}
    for cat, body in re.findall(r'<section class="settings-nav__cat" data-settings-cat>\s*<h3>([^<]+)</h3>(.*?)</section>',
                                hosted_shell, re.S):
        hosted_found[cat] = re.findall(r'data-settings-item>([^<]+)', body)
    assert hosted_found["System"] == ["Audit log", "Problem reports", "Backups and usage"]


def test_the_current_area_is_marked_and_its_pages_fill_the_panel(admin_client):
    page = admin_client.get("/assets").text
    rail = _rail(page)
    assert re.search(r'<a class="rail__item" href="/assets" aria-current="true">', rail)
    assert rail.count("aria-current") == 1
    panel = _panel(page)
    assert '<h2>Inventory</h2>' in panel and "data-panel-hide" in panel
    assert re.search(r'<a class="panel-item" href="/assets" aria-current="page">', panel)
    for heading in ("People", "Suppliers and contracts", "Work"):
        assert f'<h3 class="panel-nav__heading">{heading}</h3>' in panel, heading
    for label in ("All assets", "People", "Suppliers", "Contracts", "Renewals", "Discovered"):
        assert f'<span class="panel-item__label">{label}</span>' in panel, label
    # 3.10.0 (#520): check-outs and stock-takes are optional modules, off in a fresh register.
    assert ">Check-outs<" not in panel and ">Stock-takes<" not in panel
    assert '<div class="app has-panel">' in page


def test_home_offers_overview_my_items_and_the_editor_actions(admin_client, viewer_client):
    panel = _panel(admin_client.get("/").text)
    labels = re.findall(r'<span class="panel-item__label">([^<]+)</span>', panel)
    assert labels == ["Overview", "My items", "New asset", "New contract", "Import a spreadsheet"]
    assert '<h3 class="panel-nav__heading">Start something</h3>' in panel
    assert panel.count("panel-item--action") == 3
    assert "panel-item--action" not in _panel(viewer_client.get("/").text)


def test_the_path_names_the_area_and_page_with_a_menu_of_each(admin_client):
    page = admin_client.get("/contracts").text
    path = page.split('<nav class="path"', 1)[1].split("</nav>", 1)[0]
    steps = path.split('<li class="path__step')
    assert len(steps) >= 3
    assert '<details class="menu path__menu">' in steps[1] and ">Inventory<" in steps[1]
    assert 'href="/assets"' in steps[1]
    if _HAS_EE:
        assert 'href="/explore"' in steps[1]  # the area's menu lists every area
    else:
        assert 'href="/requests"' in steps[1]
    assert 'aria-current="location"' in steps[-1]


def test_record_pages_end_the_path_with_the_record(admin_client, make_asset):
    asset = make_asset(name="Path check")
    page = admin_client.get(f"/assets/{asset.id}").text
    path = page.split('<nav class="path"', 1)[1].split("</nav>", 1)[0]
    assert '<li class="path__step path__record path__step--last">' in path
    tail = path.split('<li class="path__step path__record path__step--last">', 1)[1]
    assert 'aria-current="page"' in tail and 'aria-current="location"' not in path
    assert 'class="crumbs"' not in page


def test_every_page_an_editor_had_is_still_offered_and_settings_is_not(editor_client):
    hrefs = _hrefs("editor")
    expected_hrefs = (
        ("/discovered", "/reports/leavers", "/locations", "/audit", "/export/register", "/reports/coverage")
        if _HAS_EE
        else ("/discovered", "/locations", "/audit", "/export/register")
    )
    for href in expected_hrefs:
        assert href in hrefs, href
    for href in ("/admin/users", "/admin/branding", "/integrations"):
        assert href not in hrefs, href
    rail = _rail(editor_client.get("/").text)
    assert '<span class="rail__label">Settings</span>' not in rail


def test_viewers_see_neither_discovered_nor_leavers(viewer_client):
    hrefs = _hrefs("viewer")
    assert "/discovered" not in hrefs and "/reports/leavers" not in hrefs
    # 2.32.0: the audit log needs the Editor level, so viewers are no longer offered a link that answers 403.
    assert "/locations" in hrefs and "/audit" not in hrefs
    assert viewer_client.get("/audit").status_code == 403
    assert "section-tabs" not in viewer_client.get("/locations").text


def test_staff_keep_their_short_list(app, staff_client):
    from dataclasses import replace

    page = staff_client.get("/help").text
    rail = _rail(page)
    assert re.findall(r'<span class="rail__label">([^<]+)</span>', rail) == ["My items", "Account", "Help"]  # Help sits at the rail's foot
    # Default self-hosted Core hides hosted problem-report links when HOSTED_MODE and SUPPORT_ACCESS are off.
    assert re.findall(r'<a class="panel-item" href="([^"]+)"', _panel(page)) == [
        "/help", "/whats-new", "/roadmap"]
    assert 'class="search-form"' in page  # 2.37.0: Staff get the plain search form too, the action is /search
    assert 'action="/logout"' in page and "Sign out" in page
    app.state.settings = replace(app.state.settings, support_access=True)
    hosted_page = staff_client.get("/help").text
    assert re.findall(r'<a class="panel-item" href="([^"]+)"', _panel(hosted_page)) == [
        "/help", "/whats-new", "/roadmap", "/report", "/my-reports", "/feature-requests"]


def test_phones_get_a_bottom_bar_of_four_areas_and_more(admin_client):
    page = admin_client.get("/").text
    bar = page.split('<nav class="phonebar"', 1)[1].split("</nav>", 1)[0]
    assert len(re.findall(r'<a class="phonebar__item', bar)) == nav.PHONE_BAR
    assert "data-nav-toggle" in bar and ">More<" in bar


def test_the_top_bar_has_the_path_search_notifications_and_my_items(admin_client):
    page = admin_client.get("/assets").text
    bar = page.split('<header class="appbar">', 1)[1].split("</header>", 1)[0]
    assert '<form class="search-form" role="search" method="get" action="/search">' in bar and 'name="q"' in bar
    assert bar.index('<nav class="path"') < bar.index('name="q"')
    assert 'href="/my-assets"' in bar
    assert 'aria-controls="sidebar" aria-expanded="false" data-nav-toggle hidden' in bar
    menu = _rail(page).split("rail__account", 1)[1]
    for choice in ("system", "light", "dark"):
        assert f'data-theme-choice="{choice}"' in menu
    for choice in ("comfortable", "compact"):
        assert f'data-density-choice="{choice}"' in menu


def test_count_badges_take_the_status_of_what_they_count(admin_client, viewer_client, make_contract, make_asset):
    make_contract(name="Lapsed one", status="upcoming", end_date=today_utc() - timedelta(days=3))
    make_asset(name="Found by a tool", discovered=True)
    renewals = _panel(admin_client.get("/contracts").text).split('href="/renewals"', 1)[1].split("</a>", 1)[0]
    assert 'panel-item__count panel-item__count--warn' in renewals and "overdue" in renewals
    discovered = _panel(admin_client.get("/assets").text).split('href="/discovered"', 1)[1].split("</a>", 1)[0]
    assert 'panel-item__count panel-item__count--info' in discovered and "waiting to be triaged" in discovered
    # the rail marks the area holding them
    rail = _rail(admin_client.get("/").text)
    assert 'rail__mark rail__mark--warn' in rail.split('href="/assets"', 1)[1].split("</a>", 1)[0]  # Inventory
    assert "panel-item__count--info" not in _panel(viewer_client.get("/assets").text)


def test_counts_are_one_statement_and_empty_for_staff(db):
    from sqlalchemy import event

    statements = []
    engine = db.get_bind()
    listener = lambda *args: statements.append(args[2])  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        counts = nav.counts(db, "admin")
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    # #272: the categories the reader may see ride in the same statement, for the sidebar's areas.
    assert set(counts) == {"renewals_overdue", "discovered", "asset_categories"} and len(statements) == 1
    assert nav.counts(db, "staff") == {} and nav.counts(db, None) == {}
    assert set(nav.counts(db, "viewer")) == {"renewals_overdue", "asset_categories"}


# ------------------------------------------------------------------ page head
def test_pages_open_with_the_page_head_macro(admin_client, make_asset):
    asset = make_asset(name="Head check")
    for path in ("/assets", "/assets/new", "/contracts", "/admin/users", "/audit",
                 "/reports/coverage", "/help", "/help/lifecycle", "/admin/branding", "/locations"):
        page = admin_client.get(path).text
        main = page.split('<main id="main"', 1)[1]
        assert main.count('<div class="topbar page-head">') == 1, path
        assert main.count("<h1>") == 1, path
    # 2.26.0: record pages open with the record header (record_header in _macros.html) instead.
    main = admin_client.get(f"/assets/{asset.id}").text.split('<main id="main"', 1)[1]
    assert main.count('<header class="record">') == 1 and main.count("<h1>") == 1
    assert '<div class="topbar page-head">' not in main


def test_home_opens_with_the_aurora_header_and_needs_attention(admin_client, make_asset, make_contract):
    make_asset(name="Nobody's")  # no owner: waiting on you
    make_contract(name="Ended", status="upcoming", end_date=today_utc() - timedelta(days=2))
    page = admin_client.get("/").text
    main = page.split('<main id="main"', 1)[1]
    assert '<section class="dawn" aria-labelledby="home-title">' in main and main.count("<h1") == 1
    assert '<h1 id="home-title">Hello, ' in main
    assert '<a class="dawn__priority" href="/contracts?due=overdue">Renewals overdue</a>' in main
    assert "affecting 1 asset" in main
    panel = main.split('<h2 id="att-title">Needs attention</h2>', 1)[1].split("</section>", 1)[0]
    # #628 / #681: the queue is a four-column table (Issue, Scope, Count, Action), most urgent first.
    assert '<th scope="col">Scope</th>' in panel
    assert panel.index('<span class="badge bad">Overdue</span>') < panel.index('<span class="badge quiet">Waiting on you</span>')
    assert '<td class="c-scope quiet">Contracts</td>' in panel
    assert '<td class="c-scope quiet">Assets</td>' in panel
    assert '<a href="/contracts?due=overdue">Review renewals' in panel
    assert '<a href="/assets?filter=no_owner">Show assets' in panel
    assert '>View<' not in panel
    assert 'href="/assets?filter=warranty_expired"' not in panel  # zero counts stay out of the list
    assert 'href="/assets?filter=warranty_expired"' in main  # but every count is one click away
    assert '<details class="card home-more all-counts">' in main


def test_home_with_nothing_to_do_shows_the_empty_state(admin_client, db):
    from app.reporting.routes import dashboard

    assert dashboard.attention_groups({key: 0 for key, *_ in dashboard._TILES}, []) == []
    groups = dashboard.attention_groups({key: (1 if key == "discovered_untriaged" else 0) for key, *_ in dashboard._TILES}, [])
    assert groups == [{"label": "Waiting on you", "items": [{"label": "Discovered, untriaged", "href": "/assets?filter=discovered",
                                                              "value": 1, "tone": "info", "scope": "Discovery", "action": "Triage"}]}]


def test_the_page_head_macro_takes_a_purpose_line_and_actions(app):
    env = app.state.templates.env
    template = env.from_string('{% from "_macros.html" import page_head with context %}'
                               '{% call page_head("Assets", "Every device the register knows about.") %}<a class="btn" href="/x">Add</a>{% endcall %}')
    html = template.render(section_tabs=[])
    assert "<h1>Assets</h1>" in html
    assert '<p class="page-sub">Every device the register knows about.</p>' in html
    assert '<div class="actions"><a class="btn" href="/x">Add</a></div>' in html
    plain = env.from_string('{% from "_macros.html" import page_head with context %}{{ page_head("Audit log") }}').render()
    assert '<div class="actions">' not in plain and "page-sub" not in plain


def test_the_old_wording_of_page_titles_is_kept(admin_client):
    if _HAS_EE:
        assert "<h1>Device activity</h1>" in admin_client.get("/reports/coverage").text
    assert "<h1>Classification levels</h1>" in admin_client.get("/admin/classification").text


# ------------------------------------------------------------------ CSP and progressive enhancement
TEMPLATES = _templates()


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_templates_hold_no_inline_style_or_script(path):
    text = path.read_text(encoding="utf-8")
    assert not has_style_attribute(text), "style attribute"
    assert "<style" not in text.lower()
    assert not re.search(r"(?<![\w:-])on[a-z]+\s*=", text, re.I), "inline handler"
    assert not re.search(r"<script(?![^>]*\ssrc=[^>]*>\s*</script\s*>)", text, re.I), "inline script"


def test_scripts_only_enhance(admin_client):
    page = admin_client.get("/").text
    # controls that need script start hidden; the account menu and groups are <details> and work without it
    assert re.search(r'<div class="menu__pref theme-switch" role="group" aria-labelledby="pref-theme" hidden>', page)
    assert 'data-nav-toggle hidden' in page and "data-panel-hide" in page
    assert '<details class="menu account-menu">' in page and '<details class="menu path__menu">' in page
    # the drawer only applies once theme.js marks the page; without it the navigation stays in the flow
    assert ".js .shell-nav" in CSS
    theme = (ROOT / "static" / "js" / "theme.js").read_text(encoding="utf-8")
    assert 'classList.add("js")' in theme
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval("):
        assert forbidden not in APP_JS
    assert "Escape" in APP_JS and "lastToggle.focus()" in APP_JS and ".inert" in APP_JS


def test_the_icon_sprite_and_favicon_are_static_and_hold_no_style():
    for name in ("sprite.svg", "favicon.svg"):
        text = (ROOT / "static" / "icons" / name).read_text(encoding="utf-8")
        assert "style=" not in text and "<script" not in text and "href=" not in text.replace('xmlns="', "")


# ------------------------------------------------------------------ motion
def test_motion_stays_within_the_design_limits():
    assert "@view-transition" not in CSS
    assert "view-transition-name: screen" not in CSS
    assert "vt-out" not in CSS and "vt-in" not in CSS
    durations = [int(n) for n in re.findall(r"(?<![\w.-])(\d+)ms", CSS)]
    assert durations and max(durations) <= 360  # 360 ms is the line drawing; interface motion is 300 ms or less
    interface = re.sub(r"\.is-drawing \.art \{[^}]*\}", "", CSS)
    assert max(int(n) for n in re.findall(r"(?<![\w.-])(\d+)ms", interface)) <= 300
    reduced = CSS.split("@media (prefers-reduced-motion: reduce) {", 1)[1]
    assert "fade-in" in reduced and "transform: none" in reduced


# ------------------------------------------------------------------ colour jobs
def test_expired_and_overdue_are_warnings_not_errors():
    assert expiry_badge(today_utc() - timedelta(days=5))["tone"] == "warn"
    assert expiry_badge(today_utc())["tone"] == "warn"
    from app.reporting.routes import dashboard

    assert {tone for _, _, tone, _ in dashboard._TILES} <= {"ok", "warn"}
    try:
        from ee.intelligence.reporting.routes import reports
    except ModuleNotFoundError:
        return
    assert set(reports.ISSUE_TONES.values()) == {"warn"}


def test_a_switched_off_account_is_idle_not_red(admin_client, db):
    person = User(email="gone@example.test", display_name="Gone", role="viewer", is_active=True,
                  entra_account_state="disabled")
    db.add(person)
    db.commit()
    page = admin_client.get("/admin/users").text
    row = page.split("gone@example.test", 1)[1].split("</tr>", 1)[0]
    assert 'class="badge bad"' not in row and 'class="badge muted"' in row


def test_a_retired_asset_is_idle_and_a_lost_one_is_still_a_problem(admin_client, make_asset):
    retired = make_asset(name="Old box", lifecycle_stage="retired")
    lost = make_asset(name="Left on a train", lifecycle_stage="lost_stolen")
    assert '<span class="badge muted">' in admin_client.get(f"/assets/{retired.id}").text
    assert '<span class="badge bad">' in admin_client.get(f"/assets/{lost.id}").text


# ------------------------------------------------------------------ branding
def test_stored_settings_naming_a_retired_face_are_ignored(db, settings):
    from app.models import AppSetting

    db.add(AppSetting(key="branding", value={"font_head": "bricolage-grotesque", "font_body": "plus-jakarta-sans"}))
    db.commit()
    saved = brand.load(db, settings)
    assert saved == brand.DEFAULTS
    assert "--font" not in brand.stylesheet(saved)  # the fonts come from app.css alone (3.5.0)


def test_the_branding_page_offers_only_the_primary_colour(admin_client):
    page = admin_client.get("/admin/branding/edit").text
    assert 'name="primary"' in page and 'name="secondary"' not in page and 'name="tertiary"' not in page


def test_the_illustration_glow_stays_aurora_violet_whatever_the_brand():
    assert "--art-glow-to: light-dark(oklch(0.50 0.17 293), oklch(0.80 0.102 293));" in CSS
    assert "--art-glow-to: var(--accent)" not in CSS
    css = brand.stylesheet(brand.Branding(primary="#b00020"))
    assert "art-glow" not in css and "--aur-" not in css


# ------------------------------------------------------------------ #416: Settings grouping
GROUPING = (
    {
        "People and sign-in": ["/admin/sign-in", "/admin/users", "/admin/users/end-users", "/admin/people-import", "/admin/roles", "/admin/companies"],
        "Email and notifications": ["/admin/email", "/admin/notifications"],
        "Alerts": ["/admin/email-alerts", "/admin/coverage-alerts", "/admin/suggestions"],
        "Ownership and check-out": ["/admin/owner-confirmation", "/admin/checkout"],
        "Service desk": ["/admin/service-desk"],
    }
    if _HAS_EE
    else {
        "People and sign-in": ["/admin/sign-in", "/admin/users", "/admin/users/end-users", "/admin/people-import"],
        "Email and notifications": ["/admin/email", "/admin/notifications"],
        "Alerts": ["/admin/suggestions"],
        "Ownership and check-out": ["/admin/owner-confirmation", "/admin/checkout"],
        "Service desk": ["/admin/service-desk"],
    }
)


def test_settings_items_group_the_old_email_and_alerts_and_register_access_pages():
    items = {i.label: i for g in nav.all_groups() if g.key == "settings" for i in g.items}
    assert "Email and alerts" not in items and "Register access" not in items
    for label, hrefs in GROUPING.items():
        item = items[label]
        assert (item.tabs and [t[1] for t in item.tabs] or [item.href]) == hrefs, label
        assert item.href == hrefs[0]
    assert {items[l].category for l in ("Email and notifications", "Alerts")} == {"Alerts"}
    assert all(i.category in nav.SETTINGS_CATEGORIES for i in items.values())


def test_every_old_settings_url_still_opens_under_its_item_with_tabs(admin_client):
    for label, hrefs in GROUPING.items():
        for href in hrefs:
            response = admin_client.get(href)
            assert response.status_code == 200, href
            text = response.text
            current = [i for g in nav.for_user("admin", nav_key(href)) if g["key"] == "settings"
                       for i in g["items"] if i["current"]]
            assert [i["label"] for i in current] == [label], href
            if len(hrefs) > 1:
                for other in hrefs:
                    assert f'href="{other}"' in text, (href, other)


def nav_key(href: str) -> str:
    for g in nav.all_groups():
        for i in g.items:
            for _label, tab_href, key in i.tabs:
                if tab_href == href:
                    return key
            if not i.tabs and i.href == href:
                return i.keys[0]
    raise AssertionError(href)
