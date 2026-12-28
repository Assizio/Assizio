"""Parsing record ids from forms and query strings (2.12.0 review fix).

PostgreSQL's integer columns stop at 2,147,483,647. A larger id typed or crafted into a form made
the database refuse the query (DataError), which the app could only answer with an error page,
losing what the person had typed. Every id read from a request goes through parse_id first, so
an impossible id is simply "not found" and the form can say so in place.
"""
from __future__ import annotations

MAX_ID = 2_147_483_647  # PostgreSQL integer


def parse_id(raw: object) -> int | None:
    """The id as an int when ``raw`` is ASCII digits within PostgreSQL's integer range, else None.

    ``str.isdigit`` alone accepts superscripts and other Unicode digits that ``int`` refuses, so
    the ASCII check comes first.
    """
    text = str(raw if raw is not None else "").strip()
    if not text or not text.isascii() or not text.isdigit() or len(text) > 10:
        return None
    value = int(text)
    return value if 0 < value <= MAX_ID else None
