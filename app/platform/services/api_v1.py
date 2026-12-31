"""Read API v1 wire types. Callers own scoping, ordering and row serialisation."""
from typing import Generic, TypeVar, TypedDict

from fastapi import Response

T = TypeVar("T")
MAX_LIMIT = 500


class Page(TypedDict, Generic[T]):
    items: list[T]
    page: int
    limit: int
    total: int


class CursorPage(TypedDict, Generic[T]):
    items: list[T]
    limit: int
    next_cursor: str | None
    has_more: bool


class Error(TypedDict):
    # HTTP errors use text. FastAPI validation errors retain their location and type.
    detail: str | list[dict]


def bounds(page: int = 1, limit: int = 100) -> tuple[int, int]:
    return max(1, page), min(max(limit, 1), MAX_LIMIT)


def page_response(response: Response | None, items: list[T], *, page: int, limit: int, total: int) -> Page[T]:
    """Use the same normalised bounds as the query. Direct tool calls have no HTTP response."""
    if response is not None and page * limit < total:
        response.headers["X-Next-Page"] = str(page + 1)
    return {"items": items, "page": page, "limit": limit, "total": total}


def cursor_page_response(
    response: Response | None,
    items: list[T],
    *,
    limit: int,
    next_cursor: str | None,
    has_more: bool,
) -> CursorPage[T]:
    """Keyset cursor response matching ``Page`` conventions with ``X-Next-Cursor`` header."""
    if response is not None and next_cursor:
        response.headers["X-Next-Cursor"] = next_cursor
    return {"items": items, "limit": limit, "next_cursor": next_cursor, "has_more": has_more}
