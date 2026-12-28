"""The UTC comparison carried from coverage reports to the filtered list and its evidence download."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from itertools import batched
from urllib.parse import urlencode

from fastapi import HTTPException, Request

from app.connectors.services import sightings
from app.models import utcnow
from app.platform.services import csvio


def comparison_at(request: Request) -> datetime:
    """Pin the threshold only. The current register and access checks still apply on every request."""
    raw = request.query_params.get("comparison_at")
    if raw is None:
        return utcnow().replace(microsecond=0)
    when = parse(raw)
    if when is None:
        raise HTTPException(400, "Use a valid UTC comparison time from the report.")
    return when


def parse(raw: str) -> datetime | None:
    """A comparison time exactly as ``stamp`` writes it and not in the future, or None."""
    try:
        when = datetime.fromisoformat(raw.removesuffix("Z"))
        if raw == stamp(when) and when.tzinfo is None and when.year > 1 and when <= utcnow():
            return when
    except ValueError:
        pass
    return None


def stamp(value: datetime | None) -> str:
    return value.isoformat() + "Z" if value is not None else "Unknown"


def for_list(request, flt, user, scope):
    """Carry the same scope and clock into the list, type counts, paging and both CSV exports."""
    expected = request.query_params.getlist(sightings.EXPECTED_PARAM)
    if expected and (expected != ["1"] or not flt.tools.expected_only):
        raise HTTPException(400, "Expected devices only requires a Not seen by tool.")
    if not flt.tools:
        return flt
    # Service accounts use a stand-in person with the first company's ID. That is not an access grant.
    token = getattr(request.state, "api_token", None)
    if (token is not None and token.service_account_id is not None) or not user.company_id or not scope.allows("asset"):
        raise HTTPException(403, "This comparison is not available to you.")
    return pinned(flt, user, scope, comparison_at(request))


def pinned(flt, user, scope, when: datetime):
    """The filter measured at ``when`` with the reader's company settings and access: the list, and (#850) a bulk
    selection made from it."""
    return replace(flt, tools=replace(flt.tools, company_id=user.company_id, compared_at=when,
                                      empty_scope=scope.tag_limit == frozenset()))


def windows(db, tools):
    periods = sightings.periods(db, tools.company_id)
    return [(kind, sightings.TOOL_LABELS[kind], periods[kind], sightings.cutoff(periods[kind], tools.compared_at))
            for kind in dict.fromkeys((*tools.seen, *tools.not_seen, *tools.seen_any))]


def list_context(db, flt, request):
    params = [(k, v) for k, v in request.query_params.multi_items() if k not in ("comparison_at", "evidence")]
    params.append(("comparison_at", stamp(flt.tools.compared_at)))
    back = "/reports/coverage-gaps?comparison_at=" + stamp(flt.tools.compared_at)
    if flt.tools.expected_only:
        back += "&expected_only=1"
    if len(flt.tools.seen) == len(flt.tools.not_seen) == 1 and not flt.tools.seen_any:
        back += "&" + urlencode([(sightings.SEEN_PARAM, flt.tools.seen[0]),
                                 (sightings.NOT_SEEN_PARAM, flt.tools.not_seen[0])])
    return {"windows": windows(db, flt.tools), "query": urlencode(params), "back": back,
            "csv": "/export/assets.csv?" + urlencode(params + [("evidence", "coverage")])}


def evidence_csv(db, flt, assets):
    """A separate long-form export keeps the normal asset register CSV suitable for re-import."""
    tools = flt.tools
    periods = windows(db, tools)
    query = urlencode(flt.query_pairs())
    header = ["asset_tag", "name", "filters", "comparison_utc", "tool", "evidence", "period_days",
              "inclusive_cutoff_utc", "last_non_retired_import_utc", "device_activity_utc", "result"]

    def rows():
        # Keep the number of bound asset IDs below the database parameter limit.
        for batch in batched(assets, 500):
            found = sightings.for_assets(db, (a.id for a in batch), tools.compared_at, company_id=tools.company_id)
            for asset in batch:
                for kind, label, days, cutoff in periods:
                    item = found.get(asset.id, {}).get(kind)
                    yield [asset.asset_tag, asset.name, query, stamp(tools.compared_at), label, "Import listing", days,
                           stamp(cutoff), stamp(item.listed_at if item else None), stamp(item.activity_at if item else None),
                           item.state_label if item else "Never seen"]

    return csvio.to_csv(header, rows())
