"""app/connectors/paging.py: a listing is published only when both reads agree (#733). Synthetic pages, no vendor."""
import pytest

from app.connectors.base import ConnectorError
from app.connectors.paging import stable_listing


def listing(*reads):
    """Each read is a list of pages. An exception in a read is raised where it stands."""
    remaining = iter(reads)

    def pages():
        for page in next(remaining):
            if isinstance(page, Exception):
                raise page
            yield [{"id": identity} for identity in page]

    result = stable_listing(pages, lambda row: row["id"], "Devices")
    assert next(remaining, None) is None, "a read was not used"
    return [row["id"] for row in result]


def test_complete_reads_return_every_record_in_order():
    assert listing([["b", "a"]]) == ["a", "b"]  # one page needs no second read
    assert listing([["c", "a"], ["b"]], [["a", "b"], ["c"]]) == ["a", "b", "c"]
    assert listing([]) == []


@pytest.mark.parametrize("second,message", [
    ([["a", "b"]], "ended early"),
    ([["a", "b"], ["d"]], "changed between reads"),
    ([["a", "b"], ["b"]], "changed between reads"),
])
def test_a_short_or_changed_second_read_publishes_nothing(second, message):
    with pytest.raises(ConnectorError, match=message):
        listing([["a", "b"], ["c"]], second)


@pytest.mark.parametrize("pages,message", [
    ([["a", "b"], ["b"]], "repeated a page or record"),
    ([["a", None]], "missing record identifier"),
    ([["a", " "]], "missing record identifier"),
])
def test_repeated_or_unidentified_records_publish_nothing(pages, message):
    with pytest.raises(ConnectorError, match=message):
        listing(pages)


def test_a_failed_page_fails_the_listing_on_either_read():
    failed = ConnectorError("Devices: HTTP 503")
    with pytest.raises(ConnectorError, match="503"):
        listing([["a"], failed])
    with pytest.raises(ConnectorError, match="503"):
        listing([["a"], ["b"]], [["a"], failed])
