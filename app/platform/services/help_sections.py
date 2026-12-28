"""Help article sections (2.31.0): "On this page" for the help pages.

`sections(article)` takes a help article as rendered by its template (autoescaped Markup), wraps each `<h2>` and
what follows it, up to the next `<h2>`, in `<section class="hsec" id="s-...">`, and lists the headings with their
ids. The headings keep their plain `<h2>Text</h2>` markup, which tests and smoke scripts match. The article only
ever comes from the help templates, so its HTML is the templates' own; anything a user set (the organisation's
name) was escaped by Jinja before it reaches this function, and the ids are built from letters and digits only.
"""
from __future__ import annotations

import html
import re

from markupsafe import Markup

_H2 = re.compile(r"<h2>(.*?)</h2>", re.S)
_TAGS = re.compile(r"<[^>]+>")


def _anchor(text: str, taken: set[str]) -> str:
    base = "s-" + (re.sub(r"[^a-z0-9]+", "-", html.unescape(text).lower()).strip("-") or "section")
    anchor, n = base, 2
    while anchor in taken:
        anchor, n = f"{base}-{n}", n + 1
    taken.add(anchor)
    return anchor


def sections(article: Markup) -> dict:
    """The article with a section per heading, and [(id, heading text)] in page order."""
    parts = _H2.split(str(article))
    out, toc = [parts[0]], []
    taken: set[str] = set()
    for i in range(1, len(parts), 2):
        heading, body = parts[i], parts[i + 1]
        text = _TAGS.sub("", heading).strip()
        anchor = _anchor(text, taken)
        toc.append((anchor, Markup(text)))
        out.append(f'<section class="hsec" id="{anchor}">\n<h2>{heading}</h2>{body}</section>\n')
    return {"html": Markup("".join(out)), "toc": toc}
