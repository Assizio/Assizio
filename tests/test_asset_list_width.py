"""The asset list with every tool on fits a 1440 px window (2.46.0, issue 258): the tool marks sit inside a cell that
wraps them, the page has no inline style, and the CSS block that makes the table fit is in place. The widths
themselves are measured in a browser by dev/probes/kbd_asset_width.py."""
from __future__ import annotations

from pathlib import Path

from lxml.html import document_fromstring

from app.models import Integration, SourceRecord, utcnow
from tests.html_query import one, text

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")
SIX_TOOLS = ("defender", "intune", "tenable", "vcenter", "configmgr", "azure")


def _every_tool_on(db, make_asset):
    db.add_all([Integration(kind=kind, enabled=True, settings={}) for kind in SIX_TOOLS])
    db.commit()
    asset = make_asset(name="Seen by every tool")
    for kind in SIX_TOOLS:
        db.add(SourceRecord(source=kind, external_id=f"width-{kind}-{asset.id}", asset_id=asset.id, payload={},
                            synced_at=utcnow()))
    db.commit()
    return asset


def test_the_marks_of_six_tools_sit_inside_the_wrapping_cell(admin_client, db, make_asset):
    asset = _every_tool_on(db, make_asset)
    doc = document_fromstring(admin_client.get("/assets").text)
    table = one(doc.find_class("list--assets"), "assets table")
    row = one(table.xpath("./tbody/tr[td/a[@href=$url]]", url=f"/assets/{asset.id}"), "seeded asset")
    cell = one([td for td in row.findall("td") if set(td.classes) == {"c-tools", "tools-cell"}], "tools cell")
    tools = one(cell.getchildren(), "tools wrapper")
    assert "tools" in tools.classes
    marks = tools.find_class("tool")
    assert len(marks) == 6
    for title in ("Seen by Defender", "Seen by Azure"):
        mark = one([m for m in marks if m.get("title") == title], title)
        assert text(one(mark.find_class("visually-hidden"), title)) == title


def test_the_asset_list_with_every_tool_on_has_no_inline_style(admin_client, db, make_asset):
    _every_tool_on(db, make_asset)
    page = admin_client.get("/assets").text
    assert 'data-quick-views="assets"' in page
    assert "style=" not in page


def test_the_css_block_lets_the_marks_wrap_and_the_table_fit():
    start = CSS.index("/* 2.46.0, issue 258: with every tool on,")
    block = CSS[start:CSS.index("}\n}\n", start) + 4]
    assert ".list--assets .tools { flex-wrap: wrap; }" in block
    assert "td.tools-cell { width: 102px; }" in block
    assert "td.c-cat, .list--assets td.c-user, .list--assets td.tools-cell { white-space: normal; }" in block
    assert "@media (min-width: 761px)" in block
    # 2.46.1: the cell's width alone let the column shrink to one mark, so six marks stacked and rows grew to 172 px.
    assert ".list--assets td.tools-cell .tools { min-width: 78px; }" in block
    assert ".list--assets th, .list--assets td { padding-inline: var(--s2); }" in block
