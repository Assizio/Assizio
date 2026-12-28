"""Warranty lookups with the maker of a device (2.46.0, FINAL; issue #79, docs/CONNECTORS-FIXES-2.46.0-SPEC.md).

Only Lenovo documents its warranty API publicly, so only Lenovo is built (design call 11); ``MAKERS`` names it and a
later maker adds a client and a line. Facts read on supportapi.lenovo.com (3 Dec 2026): production endpoint
https://SupportAPI.lenovo.com/, header ``ClientID: {ClientToken}`` (401 without it), POST /v2.5/warranty with the form
field ``Serial`` holding a comma-separated list, a list of answers each with ``Serial``, ``Warranty`` (ID, Name,
Description, Type, Start, End) and ``Contract`` (Start, End, ...); error codes 100 (not found) and 101 (several
records). Not documented, so read tolerantly: the batch size, the date format and the error code's key name.

Only serial numbers are sent (design call 12), in batches of ``BATCH`` (call 13). The client ID goes only into the
ClientID header of calls to Lenovo's address and never into a message, a log line or a return value.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from app.connectors.base import ConnectorError, HttpClient

LENOVO_URL = "https://supportapi.lenovo.com/v2.5/warranty"
BATCH = 20
TEST_SERIAL = "TESTCONNECTION0"
SERIAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,59}")  # no comma, space or anything a list could split on
MAX_COVER = 20


@dataclass
class MakerAnswer:
    """What the maker said about one serial: status found, not_found, ambiguous or error."""
    serial: str
    status: str
    start: date | None = None
    end: date | None = None
    cover: list[dict] = field(default_factory=list)
    note: str = ""


def parse_day(value) -> date | None:
    """A date from ``YYYY-MM-DD`` or an ISO date-time starting with it; None for anything else."""
    text = str(value or "").strip()
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})(?:$|[T ])", text)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _error_code(obj: dict) -> int | None:
    for key, value in obj.items():
        if "error" in str(key).lower() or str(key).lower() == "code":
            try:
                code = int(str(value).strip())
            except (TypeError, ValueError):
                continue
            if code in (100, 101):
                return code
    return None


def read_answer(obj: dict, serial: str) -> MakerAnswer:
    """One Lenovo answer object as a MakerAnswer (design call 14: latest end, earliest start, over both lists)."""
    entries = []
    for key in ("Warranty", "Contract"):
        items = obj.get(key)
        if isinstance(items, list):
            entries += [(key, item) for item in items if isinstance(item, dict)]
    starts, ends = [], []
    cover: list[dict] = []
    for kind, item in entries:
        start, end = parse_day(item.get("Start")), parse_day(item.get("End"))
        if start:
            starts.append(start)
        if end:
            ends.append(end)
        if len(cover) < MAX_COVER and (start or end):
            name = " ".join(str(item.get("Name") or item.get("Description") or item.get("SLA") or kind).split())[:120]
            cover.append({"name": name, "type": " ".join(str(item.get("Type") or kind).split())[:20],
                          "start": start.isoformat() if start else "", "end": end.isoformat() if end else ""})
    if ends or starts:
        return MakerAnswer(serial, "found", min(starts) if starts else None, max(ends) if ends else None, cover)
    code = _error_code(obj)
    if code == 101:
        return MakerAnswer(serial, "ambiguous", note="Lenovo found several records for this serial number.")
    return MakerAnswer(serial, "not_found", note="Lenovo has no warranty for this serial number.")


class LenovoClient:
    maker = "lenovo"
    label = "Lenovo"

    def __init__(self, http: HttpClient, client_id: str):
        self._http = http
        self._client_id = client_id

    def __repr__(self) -> str:
        return "LenovoClient()"

    def _post(self, serials: list[str]) -> list[dict]:
        try:
            resp = self._http.post(LENOVO_URL, headers={"ClientID": self._client_id, "Accept": "application/json"},
                                   data={"Serial": ",".join(serials)})
        except ConnectorError as exc:
            raise ConnectorError(f"Lenovo did not answer: {str(exc).replace(self._client_id, '[key]')}") from None
        if resp.status_code == 401:
            raise ConnectorError("Lenovo refused the client ID (HTTP 401). Check the key and that it holds the "
                                 "warranty role.")
        if resp.status_code >= 400:
            raise ConnectorError(f"Lenovo answered HTTP {resp.status_code}.")
        try:
            body = resp.json()
        except ValueError:
            raise ConnectorError("Lenovo's answer was not JSON.") from None
        if isinstance(body, dict):
            body = [body]
        if not isinstance(body, list):
            raise ConnectorError("Lenovo's answer was not a list.")
        return [item for item in body if isinstance(item, dict)]

    def lookup(self, serials: list[str]) -> dict[str, MakerAnswer]:
        """Answers keyed by the serial as sent. Serials Lenovo did not answer for are left out."""
        clean = [s for s in serials if SERIAL_RE.fullmatch(s)]
        out: dict[str, MakerAnswer] = {}
        for start in range(0, len(clean), BATCH):
            batch = clean[start:start + BATCH]
            wanted = {s.upper(): s for s in batch}
            for obj in self._post(batch):
                sent = wanted.get(str(obj.get("Serial") or "").strip().upper())
                if sent is None and len(batch) == 1:
                    sent = batch[0]
                if sent is not None and sent not in out:
                    out[sent] = read_answer(obj, sent)
        return out

    def test(self) -> str:
        """One lookup of a serial that belongs to no device (design call 17); a readable answer means the key works."""
        self._post([TEST_SERIAL])
        return "Connected: Lenovo accepted the client ID."


MAKERS = {"lenovo": LenovoClient}
MAKER_LABELS = {"lenovo": "Lenovo"}
