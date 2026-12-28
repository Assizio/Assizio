"""Check listings where the vendor offers no verified unique sort parameter."""

from collections.abc import Callable, Iterable
from typing import TypeVar

from app.connectors.base import ConnectorError

T = TypeVar("T")


def stable_listing(pages: Callable[[], Iterable[list[T]]], key: Callable[[T], str | int | None],
                   what: str) -> list[T]:
    """Buffer one listing. Verify membership before publishing a multi-page result."""
    rows: dict[str | int, T] = {}
    multiple = False
    for index, page in enumerate(pages()):
        multiple = index > 0
        for row in page:
            identity = key(row)
            if type(identity) not in (str, int) or not identity or not str(identity).strip():
                raise ConnectorError(f"{what}: missing record identifier.")
            if identity in rows:
                raise ConnectorError(f"{what}: repeated a page or record.")
            rows[identity] = row
    if multiple:
        remaining = set(rows)
        for page in pages():
            for row in page:
                identity = key(row)
                if type(identity) not in (str, int) or identity not in remaining:
                    raise ConnectorError(f"{what}: listing changed between reads.")
                remaining.remove(identity)
        if remaining:
            raise ConnectorError(f"{what}: listing ended early on the second read.")
    return [rows[k] for k in sorted(rows, key=lambda k: (isinstance(k, str), k))]
