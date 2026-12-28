"""Only metadata from a complete, unambiguous page may enter the evidence store."""
import json
from datetime import datetime
from pathlib import Path

import pytest

from app.connectors.services.saas_import import parse_batch


FIXTURE = Path(__file__).parent / "fixtures" / "saas_observations.json"
SAMPLE = json.loads(FIXTURE.read_bytes())["records"][0]


def page(*records):
    return json.dumps({"version": 1, "records": records}).encode()


def test_metadata_page_replay_and_utc():
    first, second, network, installed = parse_batch(FIXTURE.read_bytes())
    assert first.account_ref is first.device_ref is None
    assert (first.ownership, first.purpose, first.sanction) == ("customer", "internal", "unsanctioned")
    assert second.window_start < first.window_end
    assert installed.delivery == "installed" and installed.metric is None
    assert network.device_ref == "pc-a" and network.purpose == "customer"
    equivalent = dict(SAMPLE, last_activity="2026-12-07T15:21:00+01:00")
    assert parse_batch(page(SAMPLE, equivalent)) == (first,)
    assert first.last_activity == datetime(2026, 12, 7, 14, 21)
    with pytest.raises(ValueError, match="Conflicting"):
        parse_batch(page(SAMPLE, dict(SAMPLE, value=13)))


@pytest.mark.parametrize("change", [
    {"company_id": 2}, {"supplier_id": 1}, {"asset_id": 1}, {"decision": "approved"},
    {"prompt": "private"}, {"message": "private"}, {"upload": "private"}, {"product_ref": " "},
    {"kind": "assignment"}, {"kind": "network"}, {"kind": "configuration"},
    {"kind": "installation", "delivery": "installed", "workspace_id": None, "tenant_id": None, "ownership": "unknown"},
    {"value": True}, {"value": -1}, {"value": 0}, {"value": 1.2}, {"unit": "launches"},
    {"metric": "refresh"}, {"window_start": None}, {"window_end": SAMPLE["window_start"]},
    {"last_activity": SAMPLE["window_end"]}, {"observed_at": "2026-12-12T00:00:00"},
    {"window_end": "2026-12-11T00:00:00Z"}, {"observed_at": "0001-01-01T00:00:00+01:00"},
])
def test_invalid_metadata_refuses_whole_page_without_echo(change):
    with pytest.raises(ValueError, match="^Invalid evidence metadata in record 2[.]$"):
        parse_batch(page(SAMPLE, dict(SAMPLE, record_id="next", **change)))


@pytest.mark.parametrize("data", [
    b'{"version":true,"records":[{}]}', b'{"version":1,"version":1,"records":[{}]}',
    b'{"version":1,"records":[]}', b'{"version":1,"records":[{}],"source":"spoof"}',
    b'[]', b'\xff', b" " * (4_194_304 + 1),
], ids=["boolean", "duplicate", "empty", "source", "shape", "encoding", "oversized"])
def test_malformed_page(data):
    with pytest.raises(ValueError):
        parse_batch(data)
