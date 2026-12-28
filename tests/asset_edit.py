"""Open and submit asset forms in single-edit journeys."""
import re

from lxml.html import HtmlElement, document_fromstring

from tests.html_query import one


def asset_form(page: str) -> HtmlElement:
    return one(document_fromstring(page).xpath("//form[@method='post' and @data-hidden-fields]"), "asset form")


def asset_revision(page: str, path: str) -> str:
    """Keep the empty fallback for requests that do not return an edit form."""
    if not page.strip():
        return ""
    fields = document_fromstring(page).xpath(
        "//form[@method='post' and @action=$path]//input[@type='hidden' and @name='revision']", path=path
    )
    if not fields:
        return ""
    value = one(fields, "asset revision").get("value", "")
    return value if re.fullmatch(r"[0-9a-f]+", value) else ""


def edit_asset(client, path, *, data, **kwargs):
    page = client.get(path)
    token = asset_revision(page.text, path)
    return client.post(path, data={**data, "revision": token}, **kwargs)
