"""What is wrong with a rendered form, for tests of failed submissions (#752).

``form_problems(page)`` reads the HTML the browser gets and returns a sentence for each fault that leaves somebody
without the error, the control or its name: the summary app.js moves focus to, its links and what they lead to, the
name of every control, and the name of every group.
"""
from __future__ import annotations

from lxml.html import HtmlElement, document_fromstring

from tests.html_query import text

SUMMARY_ID = "form-errors"  # the id app/static/js/app.js looks for, which form_errors() in _macros.html writes
_BUTTONS = {"submit", "button", "reset", "image"}


def _ids(doc: HtmlElement) -> dict[str, list[HtmlElement]]:
    found: dict[str, list[HtmlElement]] = {}
    for node in doc.xpath("//*[@id]"):
        found.setdefault(node.get("id"), []).append(node)
    return found


def _named(node: HtmlElement) -> str:
    """How a problem refers to a control or a group."""
    for key in ("id", "name", "class"):
        if node.get(key):
            return f"<{node.tag} {key}={node.get(key)!r}>"
    return f"<{node.tag}>"


def _referenced(node: HtmlElement, attribute: str, ids) -> list[HtmlElement]:
    return [target for key in (node.get(attribute) or "").split() for target in ids.get(key, [])]


def _takes_focus(node: HtmlElement) -> bool:
    if node.get("disabled") is not None or node.get("hidden") is not None or node.get("type") == "hidden":
        return False
    return node.get("tabindex") is not None or node.tag in ("input", "select", "textarea", "button") \
        or node.tag == "a" and node.get("href") is not None


def _controls(doc: HtmlElement) -> list[HtmlElement]:
    """Every field a person fills in. Buttons name themselves and hidden inputs are never met."""
    return [node for node in doc.iter("input", "select", "textarea")
            if node.get("type", "").lower() not in _BUTTONS | {"hidden"}]


def accessible_name(control: HtmlElement, doc: HtmlElement) -> str:
    """The name a screen reader gives a field. A placeholder is not one: it goes as soon as something is typed."""
    ids = _ids(doc)
    referenced = " ".join(text(node) for node in _referenced(control, "aria-labelledby", ids)).strip()
    if referenced or (control.get("aria-label") or "").strip():
        return referenced or control.get("aria-label").strip()
    labels = doc.xpath("//label[@for=$key]", key=control.get("id")) if control.get("id") else []
    labels += [label for label in control.iterancestors("label") if label.get("for") is None]
    return " ".join(text(label) for label in labels).strip() or (control.get("title") or "").strip()


def _summary_problems(doc: HtmlElement, ids) -> list[str]:
    found = ids.get(SUMMARY_ID, [])
    if len(found) != 1:
        return [f"{len(found)} error summaries with the id {SUMMARY_ID}, so a failed save moves focus to none"]
    summary = found[0]
    problems = []
    if summary.get("role") != "alert":
        problems.append("the error summary is not announced (role=alert)")
    if summary.get("tabindex") != "-1":
        problems.append("the error summary cannot take focus (tabindex=-1)")
    if not text(summary):
        problems.append("the error summary is empty")
    for link in summary.xpath(".//a[starts-with(@href, '#')]"):
        href = link.get("href")
        targets = ids.get(href[1:], [])
        if len(targets) != 1:
            problems.append(f"the error link {href} has {len(targets)} targets")
            continue
        target = targets[0]
        if not _takes_focus(target):
            problems.append(f"the error link {href} leads to something that cannot take focus")
        # The right control says it is invalid and points at the same sentence. A group says it for its choices.
        if target.get("aria-invalid") != "true":
            problems.append(f"the target of {href} is not marked invalid")
        if text(link) not in [text(node) for node in _referenced(target, "aria-describedby", ids)]:
            problems.append(f"the target of {href} is not described by its error")
    return problems


def form_problems(page: str, *, failed: bool = True) -> list[str]:
    """Every fault in a rendered page with a form. ``failed`` is whether a submission was refused."""
    doc = document_fromstring(page)
    ids = _ids(doc)
    if failed:
        problems = _summary_problems(doc, ids)
    else:
        problems = ["an error summary on a form nobody submitted"] if SUMMARY_ID in ids else []
    for key, nodes in ids.items():
        if len(nodes) > 1 and key != SUMMARY_ID:
            problems.append(f"{len(nodes)} elements share the id {key}")
    for control in _controls(doc):
        if not accessible_name(control, doc):
            problems.append(f"{_named(control)} has no name")
    for node in doc.xpath("//*[@aria-describedby or @aria-labelledby]"):
        for attribute in ("aria-describedby", "aria-labelledby"):
            problems += [f"{_named(node)} has {attribute}={key!r}, which is not on the page"
                         for key in (node.get(attribute) or "").split() if key not in ids]
    for group in doc.iter("fieldset"):
        legend = group.find("legend")
        if (legend is None or not text(legend)) and not (group.get("aria-label") or "").strip() \
                and not _referenced(group, "aria-labelledby", ids):
            problems.append(f"{_named(group)} has no legend")
    for group in doc.xpath("//*[@role='group' or @role='radiogroup']"):
        if group.tag != "fieldset" and not (group.get("aria-label") or "").strip() \
                and not any(text(node) for node in _referenced(group, "aria-labelledby", ids)):
            problems.append(f"{_named(group)} is a group with no name")
    return problems
