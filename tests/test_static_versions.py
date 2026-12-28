"""Stylesheets and scripts carry a hash of their content in the address (#311, 3.0.1), so an upgrade is never drawn
with an older file a browser kept: versioned addresses are cached for a year, everything else under /static/ is
checked against its ETag on every use."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from app.templating import static_url
from tests.template_files import TemplateTree, template_name

ROOT = Path(__file__).resolve().parent.parent / "app"
TEMPLATES = sorted(p for p in TemplateTree().rglob("*.html") if "exports" not in p.parts)
LINK = re.compile(r'(?:href|src)="(/static/(?:[a-z0-9_-]+/)?(?:css|js|vendor)/[^"]*)"')


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: template_name(p))
def test_no_template_links_a_stylesheet_or_script_without_static_url(path):
    """Templates write {{ static_url('js/app.js') }}; a literal /static/css or /static/js address would be cached
    under the same name across releases."""
    assert not LINK.findall(path.read_text(encoding="utf-8"))


def test_the_address_carries_a_hash_of_the_file():
    digest = hashlib.sha256((ROOT / "static" / "css" / "app.css").read_bytes()).hexdigest()[:12]
    assert static_url("css/app.css") == f"/static/css/app.css?v={digest}"
    assert static_url("css/missing.css") == "/static/css/missing.css"
    ee_canvas = ROOT.parent / "ee" / "intelligence" / "static" / "js" / "explorer-canvas.js"
    if ee_canvas.is_file():
        ee_digest = hashlib.sha256(ee_canvas.read_bytes()).hexdigest()[:12]
        assert static_url("intelligence/js/explorer-canvas.js") == f"/static/intelligence/js/explorer-canvas.js?v={ee_digest}"


def test_the_hash_follows_the_file(tmp_path, monkeypatch):
    from app import templating

    monkeypatch.setattr(templating, "STATIC_DIR", tmp_path)
    file = tmp_path / "x.js"
    file.write_text("one")
    first = static_url("x.js")
    file.write_text("two, longer")
    assert static_url("x.js") != first


@pytest.mark.parametrize("page", ["/", "/assets", "/admin/branding"])
def test_rendered_pages_link_only_versioned_stylesheets_and_scripts(admin_client, page):
    links = LINK.findall(admin_client.get(page).text)
    assert links and all(re.search(r"\?v=[0-9a-f]{12}$", link) for link in links), links


def test_the_sign_in_page_links_versioned_files(client):
    links = LINK.findall(client.get("/login").text)
    assert links and all("?v=" in link for link in links), links


def test_versioned_files_are_kept_a_year_and_others_are_checked_each_time(client):
    versioned = client.get(static_url("css/app.css"))
    assert versioned.status_code == 200
    assert versioned.headers["cache-control"] == "public, max-age=31536000, immutable"
    plain = client.get("/static/icons/sprite.svg")
    assert plain.status_code == 200 and plain.headers["cache-control"] == "no-cache"
    assert plain.headers.get("etag")
    again = client.get("/static/icons/sprite.svg", headers={"If-None-Match": plain.headers["etag"]})
    assert again.status_code == 304
