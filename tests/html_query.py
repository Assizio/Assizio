"""Queries for rendered application HTML. Preserve order and duplicates unless a caller says otherwise."""
from __future__ import annotations

import re

from lxml.html import HtmlElement, document_fromstring


def text(node: HtmlElement) -> str:
    """Decode entities once and fold layout whitespace without splitting words at inline markup."""
    return " ".join(node.text_content().split())


def one(nodes: list[HtmlElement], description: str) -> HtmlElement:
    assert len(nodes) == 1, f"Expected one {description}, found {len(nodes)}"
    return nodes[0]


def legends(page: str) -> list[HtmlElement]:
    """A group label must be the first element of its own fieldset."""
    doc = document_fromstring(page)
    labels = doc.xpath("//legend")
    for label in labels:
        group = label.getparent()
        assert group.tag == "fieldset" and group.xpath("./*[1]") == [label], text(label)
        assert text(label), "Empty fieldset legend"
    return labels


def legend_texts(page: str) -> list[str]:
    return [text(label) for label in legends(page)]


def filter_group(page: str, title: str) -> HtmlElement:
    groups = [label.getparent() for label in legends(page)
              if text(label) == title and label.xpath("ancestor::form[@data-builder-values]")]
    group = one(groups, f"filter group {title!r}")
    form = one(group.xpath("ancestor::form"), "filter values form")
    assert form.get("method") == "get" and "action" in form.attrib and "fb-values" in form.classes
    for box in group.xpath(".//input[@type='checkbox']"):
        label = box.getparent()
        assert label.tag == "label" and box.get("id") and label.get("for") == box.get("id"), title
    return group


def assert_section_purposes(page: str) -> None:
    """The nested Tags picker labels a control. Each form section needs its own purpose."""
    labels = legends(page)
    assert labels, "No form sections"
    for group in labels[0].getroottree().iter("fieldset"):
        label = group.find("legend")
        assert label is not None, "Missing section legend"
        if label.get("id") == "tags-legend" and group.get("id") == "tags" and group.xpath("ancestor::fieldset"):
            continue
        purpose = one(label.xpath("following-sibling::*[1][self::p]"), f"purpose after {text(label)!r}")
        assert "form-purpose" in purpose.classes and text(purpose), text(label)
        assert not (label.tail or "").strip(), text(label)


def asset_tags(page: str, pattern: str = r"[A-Z]+-\d{6}") -> list[str]:
    """Read the tag column in display order. An empty result has no assets table."""
    doc = document_fromstring(page)
    tables = [table for table in doc.iter("table") if "list--assets" in table.classes]
    tags = []
    rows = one(tables, "assets table").xpath("./tbody/tr") if tables else []
    for row in rows:
        cell = one([td for td in row.findall("td") if "c-tag" in td.classes], "asset tag cell")
        mark = one([node for node in cell.xpath(".//*") if "tag" in node.classes], "tag mark")
        value = text(mark)
        assert text(cell) == value and re.fullmatch(pattern, value), text(cell)
        tags.append(value)
    assert len(tags) == sum("c-tag" in cell.classes for cell in doc.iter("td")), "Tag outside the assets table"
    return tags


def linked_cells(page: str, table_class: str, href: str) -> dict[str, str]:
    """Read a single linked row in a simple table by its column headings."""
    table = one([t for t in document_fromstring(page).iter("table") if table_class in t.classes], table_class)
    headers = table.xpath("./thead/tr/th[@scope='col']")
    names = [text(header) for header in headers]
    assert names and len(names) == len(set(names)), names
    row = one(table.xpath("./tbody/tr[td//a[@href=$url]]", url=href), f"row linking to {href}")
    cells = row.findall("td")
    assert len(cells) == len(names), (names, [text(cell) for cell in cells])
    return dict(zip(names, map(text, cells), strict=True))
