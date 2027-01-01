"""Markers that disqualify a response or record from confirming source evidence."""

_INCOMPLETE = ("partial", "truncated", "isPartial", "isTruncated", "is_partial", "is_truncated", "incomplete")


def incomplete(row: dict) -> bool:
    """Validate explicit flags, leaving provider-specific paging and counts to the reader."""
    return ("error" in row or row.get("errors", []) != []
            or any(row.get(key, False) is not False for key in _INCOMPLETE))
