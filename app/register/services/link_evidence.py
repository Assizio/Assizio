"""Why each Explorer link is there (3.14.0, #582 Show the evidence behind each dependency in Explorer).

One relationship between two records can rest on several edges of the graph (``EntityLink``), one per origin: a person
recorded it, a connector imported it, a device saw the traffic, or a rule inferred it. This module turns each edge into
the same few facts and the same words, so the canvas (through ``/api/explorer/graph``) and the list beside it (the
server-built page) say the same thing about the same link.

Rules:
- Kind, from the origin. ``manual`` is *recorded* (a person entered it), unless it came from an accepted assistant
  suggestion (``metadata_json.source == "ai_suggestion"``), which is *inferred*. ``connector:register`` is *recorded*
  too: the register's own fields (owner, contract, supplier) that people or imports filled in. ``connector:certs`` is
  *inferred*: a certificate matched to a host by name. Any other ``connector:<kind>`` is *imported*.
  ``observed:<source>`` is *observed*: a connection a device saw that a person accepted (3.13.0, #185).
- Dates. A recorded link shows when it was recorded; an imported or inferred one when it was first seen and last
  confirmed; an observed one how many days of its window it was seen and when it was last observed. A date that is not
  held says "date unknown", never a guess.
- Older evidence: a link whose evidence comes from a machine (imported, observed, inferred) and was last confirmed more
  than OLDER_AFTER_DAYS ago, a ``stale`` edge, or an observation marked fading. A recorded link is never older: it
  stands until someone changes it.
- Review state: recorded by a person; accepted after review (an observed connection or an assistant suggestion a person
  accepted); kept in step by each sync or with the record; or matched automatically and not reviewed. No person's
  name: the reader of the graph may not see the people list.
- Access: this module never decides what is shown. It describes edges whose two ends the caller has already checked
  the reader may open (the Explorer walk, or the server-built page's nodes).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime

from sqlalchemy import Integer, and_, any_, func, literal, or_, select, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session

from app import constants
from app.models import Asset, EntityLink

OLDER_AFTER_DAYS = 30
KIND_LABELS = {"recorded": "Recorded", "imported": "Imported", "observed": "Observed", "inferred": "Inferred"}
KIND_ORDER = {"recorded": 0, "imported": 1, "observed": 2, "inferred": 3}
SOURCE_LABELS = {  # the words for each connector, rule and observing source
    "vcenter": "vCenter", "azure": "Azure", "entra": "Microsoft Entra and Microsoft 365",
    "certs": "certificate host names", "register": "the register's own records",
    "darktrace": "Darktrace", "defender": "Microsoft Defender", "collector": "the on-site collector",
}
AI_SOURCE = "ai_suggestion"  # app/collaboration/services/suggestion_actions.py SOURCE
# The 2.42.0 page walk (explorer.build) names its links in words; the relationship each maps to in the graph.
OLD_LABEL_RELATIONSHIPS = {
    "Owner": "owned_by", "Custodian": "owned_by", "Assigned to": "used_by", "Covered by": "governed_by",
    "Holds licence": "used_by", "Depends on": "depends_on", "Hosted on": "hosted_on", "Installed on": "hosted_on",
    "Part of": "member_of", "Supports": "supports",
}


def _day(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def say_date(value: date | None) -> str:
    """3 Dec 2026, or "date unknown"."""
    return f"{value.day} {value:%b %Y}" if value is not None else "date unknown"


def _kind(origin: str, meta: dict) -> tuple[str, str]:
    """(kind, source key) for an origin."""
    origin = origin or ""
    if origin == constants.EDGE_ORIGIN_MANUAL:
        return ("inferred", "assistant") if meta.get("source") == AI_SOURCE else ("recorded", "person")
    if origin.startswith(constants.EDGE_ORIGIN_OBSERVED_PREFIX):
        return "observed", origin[len(constants.EDGE_ORIGIN_OBSERVED_PREFIX):]
    key = origin.split(":", 1)[1] if ":" in origin else origin
    if key == "register":
        return "recorded", key
    if key == "certs":
        return "inferred", key
    return "imported", key


def describe(origin: str, status: str, confidence: float | None, first_seen_at, last_seen_at, meta: dict | None,
             today: date) -> dict:
    """One edge's evidence: its kind, source, dates, review state, whether it is older, and one sentence of it."""
    meta = meta if isinstance(meta, dict) else {}
    kind, source = _kind(origin, meta)
    source_label = SOURCE_LABELS.get(source, source.replace("_", " ") or "an unnamed source")
    first, last = _day(first_seen_at), _day(last_seen_at)
    stale = status == "stale"
    if kind == "observed":
        first = _day(meta.get("first_seen")) or first
        last = _day(meta.get("last_observed") or meta.get("last_seen")) or last
    if kind == "recorded" and source == "person":
        headline, dates, review = "Recorded by hand", f"Recorded {say_date(first)}", "Entered by a person"
    elif kind == "recorded":
        headline = "Recorded in the register's own records"
        dates = f"First recorded {say_date(first)}, last confirmed {say_date(last)}"
        review = "Kept in step with the record"
    elif kind == "imported":
        headline = f"Imported from {source_label}"
        dates = f"First seen {say_date(first)}, last confirmed {say_date(last)}"
        review = "Kept in step by each sync"
    elif kind == "observed":
        headline = f"Observed by {source_label}"
        days, window = meta.get("days_seen"), meta.get("window_days")
        seen = f"Seen on {days} of {window} days, last observed {say_date(last)}" if isinstance(days, int) and \
            isinstance(window, int) else f"Last observed {say_date(last)}"
        dates, review = seen, "Accepted after review" if meta.get("accepted_by") else "Not reviewed"
    elif source == "assistant":
        headline, dates, review = "Inferred from an assistant suggestion", f"Accepted {say_date(first)}", \
            "Accepted after review"
    else:
        headline = f"Inferred from {source_label}"
        dates = f"First seen {say_date(first)}, last confirmed {say_date(last)}"
        review = "Matched automatically, not reviewed"
    machine = kind != "recorded"
    older = stale or bool(meta.get("fading")) or (
        machine and (last is None or (today - last).days > OLDER_AFTER_DAYS))
    parts = [headline, dates, review]
    if stale:
        parts.append(f"No longer reported since {say_date(last)}")
    elif older:
        parts.append("Older evidence" if last is not None else "Older evidence: when it was last confirmed is unknown")
    if confidence is not None and confidence < 1 and machine:
        parts.append(f"Confidence {round(confidence * 100)}%")
    return {
        "origin": origin, "kind": kind, "kind_label": KIND_LABELS[kind], "source": source,
        "source_label": source_label, "status": status, "confidence": confidence,
        "first_seen": first.isoformat() if first else None, "last_seen": last.isoformat() if last else None,
        "dates": dates, "review": review, "older": older, "text": ". ".join(parts) + ".",
    }


def order(sources: list[dict]) -> list[dict]:
    """Current evidence first, then by kind (recorded, imported, observed, inferred) and newest first."""
    return sorted(sources, key=lambda s: (s["older"], KIND_ORDER[s["kind"]], -(_ordinal(s["last_seen"])),
                                          s["origin"]))


def _ordinal(value: str | None) -> int:
    day = _day(value)
    return day.toordinal() if day else 0


def _row_dict(row, today: date) -> dict:
    result = describe(row.origin, row.status, row.confidence, row.first_seen_at, row.last_seen_at,
                      row.metadata_json, today)
    meta = row.metadata_json if isinstance(row.metadata_json, dict) else {}
    state = meta.get("decision_state") or meta.get("review_state")
    if result["kind"] == "observed" and state in ("withdrawn", "needs_review", "dismissed", "excluded"):
        review = {"withdrawn": "Withdrawn", "needs_review": "Needs review", "dismissed": "Disputed",
                  "excluded": "Excluded"}[state]
        result.update(review=review, older=True, text=f"{result['source_label']} · {review}. Historical evidence only.")
    return result


def confirmed(link):
    """Only a reviewed directional observation may take part in an active impact path."""
    meta = link.metadata_json
    from app.collaboration import models
    decision = getattr(models, "RelationshipDecision", None)
    reviewed = func.coalesce(meta["accepted_by"].as_string(), "") != ""
    if decision is not None:
        # The latest revision supersedes all earlier approvals, including after withdrawal or undo.
        current = (select(decision.state).where(decision.company_id == link.company_id,
                   decision.client_id == link.source_id, decision.server_id == link.target_id)
                   .order_by(decision.revision.desc()).limit(1).correlate(link).scalar_subquery())
        reviewed = func.coalesce(current == "accepted", and_(link.origin != "observed:darktrace", reviewed))
    return or_(~link.origin.startswith(constants.EDGE_ORIGIN_OBSERVED_PREFIX),
               and_(link.source_type == "asset", link.target_type == "asset",
                    link.relationship_type == "depends_on", reviewed,
                    func.coalesce(meta["decision_state"].as_string(), "accepted") == "accepted",
                      func.coalesce(meta["review_state"].as_string(), "accepted") == "accepted"))


def observations(rows, decisions, syncs, today):
    """Union actual days for a directed pair. Keep each connector's own dates and ports."""
    from datetime import timedelta

    from app.platform import extensions

    helper = extensions.load().capability("observed.window_helpers")
    if callable(helper):
        STALE_AFTER_DAYS, window_start = helper()
    else:
        STALE_AFTER_DAYS = 14
        window_start = lambda d: d - timedelta(days=13)  # noqa: E731
    grouped = defaultdict(lambda: defaultdict(list))
    for r in rows:
        grouped[r.client_id, r.server_id][r.origin, r.instance_id].append(r)
    result = {}
    for pair, sources in grouped.items():
        decision = decisions.get(pair)
        state = decision.state if decision else "unreviewed"
        basis = set(decision.evidence_ids) if decision else set()
        days = {r.day for items in sources.values() for r in items
                if not r.staged and window_start(today) <= r.day <= today}
        support = []
        for (origin, instance), items in sorted(sources.items()):
            first = min(r.day for r in items)
            last = max(r.day for r in items)
            ports = sorted({r.port for r in items})
            labels = {"pending": "Proposed", "accepted": "Accepted", "manual": "Manual",
                      "needs_review": "Needs review", "dismissed": "Disputed", "excluded": "Excluded",
                      "withdrawn": "Withdrawn", "snoozed": "Snoozed", "cancelled": "Cancelled"}
            review = labels.get(state, "Not reviewed")
            original = [r for r in items if r.evidence_id in basis and not r.staged]
            if all(r.staged for r in items):
                review = "Observing only"
            elif state == "accepted" and not original:
                review = "Later corroboration"
            stale = (today - last).days >= STALE_AFTER_DAYS
            if stale:
                review = "Stale"
            descriptor = describe("observed:" + origin, "stale" if stale else "active", None, first, last, {}, today)
            sync = syncs.get((origin, instance))
            coverage = ", ".join(sorted({r.coverage for r in items}))
            distinct = len({r.day for r in items})
            text = (f"{descriptor['source_label']} ({instance}) · {review} · Client {pair[0]} to server {pair[1]}, "
                    f"TCP {', '.join(map(str, ports))}. First seen {say_date(first)}, last seen {say_date(last)}. "
                    f"{distinct} distinct days from this source, {len(days)} across eligible sources. "
                    f"Last successful sync {sync.isoformat() + ' UTC' if sync else 'unknown'}. Coverage {coverage}.")
            descriptor.update(text=text, review=review, ports=ports, days_seen=distinct,
                              pair_days=len(days), coverage=coverage, original_support=bool(original),
                              last_good_at=sync.isoformat() if sync else None)
            support.append(descriptor)
        result[pair] = support
    return result


ORIGINS = {"darktrace": "Darktrace", "defender": "Defender observed traffic", "collector": "Collector"}


def ledger():
    from app.platform import extensions

    fn = extensions.load().capability("evidence.module")
    return fn() if callable(fn) else None


def source_dates(db, scope):
    """Latest observed time by asset and source. A missing source never implies a quiet asset."""
    service = ledger()
    if not service or not scope.allowed():
        return {}
    from app.connectors.services.saas_identity import visible_assets
    ids = set(db.scalars(visible_assets(db, scope)))
    dates = defaultdict(dict)
    for row in service.visible(db, scope, ids):
        for ident in row.pair:
            seen = dates[ident]
            seen[row.origin] = max(seen.get(row.origin, row.observed_at), row.observed_at)
    return dates


def ledger_sources(db, company, ids, today):
    from app.platform.services import access
    from app.connectors.services.software_catalogue import Scope
    from importlib.util import find_spec

    service = ledger()
    if not service or not ids:
        return {}
    tags = access.current(db)
    scope = Scope(company, read=True, unrestricted=tags is None, tags=tags or frozenset())
    rows = service.visible(db, scope, ids)
    if not rows:
        return {}
    from app.connectors.models import RelationshipFeed as Feed
    keys = {(r.origin, r.instance_id) for r in rows}
    syncs = {(o, i): at for o, i, at in db.execute(select(Feed.origin, Feed.instance_id, Feed.last_good_at)
             .where(Feed.company_id == company, tuple_(Feed.origin, Feed.instance_id).in_(keys)))}
    decisions = {}
    if find_spec("app.collaboration.services.relationship_decisions") is not None:
        from app.collaboration.services import relationship_decisions
        if hasattr(relationship_decisions, "decisions_for_pairs"):
            decisions = relationship_decisions.decisions_for_pairs(db, company, {r.pair for r in rows})
    return observations(rows, decisions, syncs, today)


def contacts(db, scope, company, roots, today, origin=None):
    """Possible contacts are a separate, non-traversable list. Recheck both ends in the ledger."""
    if not roots or not scope.allows("asset") or ledger() is None:
        return []
    from app.connectors.models import RelationshipFact as Fact
    if db.scalar(select(Fact.evidence_id).where(Fact.company_id == company, Fact.reset_id.is_(None)).limit(1)) is None:
        return []
    root_arr = literal(sorted(int(r) for r in roots), ARRAY(Integer))
    visible = select(Asset.id).where(Asset.company_id == company, scope.asset_clause())
    query = select(Fact.client_id, Fact.server_id).where(
        Fact.company_id == company, Fact.reset_id.is_(None),
        or_(Fact.server_id == any_(root_arr), Fact.client_id == any_(root_arr)),
        Fact.client_id.in_(visible), Fact.server_id.in_(visible)).distinct()
    pairs = {(a, b) for a, b in db.execute(query)}
    if not pairs:
        return []
    ids = {i for pair in pairs for i in pair}
    names = dict(db.execute(select(Asset.id, Asset.name).where(Asset.id.in_(ids),
                 Asset.company_id == company, scope.asset_clause())).all())
    sources = ledger_sources(db, company, ids, today)
    return [dict(client=a, server=b, client_name=names[a], server_name=names[b], sources=sources[a, b])
            for a, b in sorted(pairs) if a in names and b in names and (a, b) in sources
            and (not origin or any(s["source"] == origin for s in sources[a, b]))]


CONTACT_COLUMNS = {"pair": "Client to server", "evidence": "Supporting observations",
                   "darktrace_last_seen": "Last seen by Darktrace", "days": "Distinct eligible days"}


def contact_cells(contact):
    sources = contact["sources"]
    return {"pair": f"{contact['client_name']} ({contact['client']}) → {contact['server_name']} ({contact['server']})",
            "evidence": " / ".join(s["text"] for s in sources),
            "darktrace_last_seen": max((s["last_seen"] for s in sources if s["source"] == "darktrace"),
                                       default="No visible observation"),
            "days": sources[0]["pair_days"]}


def enrich(db, company, triples, out, today):
    pairs = {(a, b): (st, a, tt, b, rel) for st, a, tt, b, rel in triples
             if st == tt == "asset" and rel == "depends_on"}
    if not pairs:
        return
    for pair, sources in ledger_sources(db, company, {i for ends in pairs for i in ends}, today).items():
        if pair in pairs:
            key = pairs[pair]
            out[key] = [s for s in out[key] if s["kind"] != "observed"] + sources


def for_triples(db: Session, company_id: int, triples: set[tuple], today: date) -> dict[tuple, list[dict]]:
    """Every edge (any status, any origin) of ``company_id`` for each (source_type, source_id, target_type, target_id,
    relationship_type), described and ordered. One statement, however many triples."""
    if not triples:
        return {}
    link = EntityLink
    rows = db.execute(select(link.source_type, link.source_id, link.target_type, link.target_id,
                             link.relationship_type, link.origin, link.status, link.confidence, link.first_seen_at,
                             link.last_seen_at, link.metadata_json)
                      .where(link.company_id == company_id,
                             tuple_(link.source_type, link.source_id, link.target_type, link.target_id,
                                    link.relationship_type).in_(sorted(triples)))
                      .order_by(link.id)).all()
    out: dict[tuple, list[dict]] = defaultdict(list)
    for row in rows:
        out[(row.source_type, row.source_id, row.target_type, row.target_id, row.relationship_type)].append(
            _row_dict(row, today))
    enrich(db, company_id, triples, out, today)
    return {key: order(value) for key, value in out.items()}


def _refs(db: Session, keys) -> list[tuple[str, int]]:
    """The graph refs of the page walk's nodes: an asset is "asset" or "certificate" by its category."""
    from app.platform.services import entity_registry

    out: list[tuple[str, int]] = []
    asset_ids = [int(i) for kind, i in keys if kind == "asset"]
    if asset_ids:
        for aid, category in db.execute(select(Asset.id, Asset.category).where(Asset.id.in_(asset_ids))).all():
            out.append((entity_registry.entity_type_for_asset(category), aid))
    out += [(kind, int(i)) for kind, i in keys if kind in ("person", "contract", "licence")]
    return out


def for_page(db: Session, graph, company_id: int, today: date) -> dict:
    """The evidence for each link of the server-built page (``explorer.build``): {Edge: [source, ...]}. Two statements:
    the assets' categories, then every edge of ``company_id`` (the centre's, as the graph API walks one company's
    edges) between the page's nodes. A link the graph holds no edge for (an Azure subscription, which is not a record)
    has none."""
    refs = _refs(db, [n.key for n in graph.nodes])
    if not refs:
        return {}
    by_old = {(("asset" if t in ("asset", "certificate") else t), str(i)): (t, i) for t, i in refs}
    link = EntityLink
    rows = db.execute(select(link.source_type, link.source_id, link.target_type, link.target_id,
                             link.relationship_type, link.origin, link.status, link.confidence, link.first_seen_at,
                             link.last_seen_at, link.metadata_json)
                      .where(link.company_id == company_id,
                             tuple_(link.source_type, link.source_id).in_(refs),
                             tuple_(link.target_type, link.target_id).in_(refs),
                             or_(link.status == "active", link.status == "stale"))
                      .order_by(link.id)).all()
    directed = defaultdict(list)
    for row in rows:
        directed[row.source_type, row.source_id, row.target_type, row.target_id, row.relationship_type].append(
            _row_dict(row, today))
    enrich(db, company_id, set(directed), directed, today)
    pairs = defaultdict(list)
    for (st, sid, tt, tid, rel), sources in directed.items():
        pairs[frozenset({(st, sid), (tt, tid)})].extend((rel, s, (st, sid)) for s in sources)
    out = {}
    for edge in graph.edges:
        a, b = by_old.get(edge.a), by_old.get(edge.b)
        if a is None or b is None:
            continue
        found = pairs.get(frozenset({a, b}), [])
        wanted = OLD_LABEL_RELATIONSHIPS.get(edge.label)
        chosen = [s for rel, s, source in found if (wanted is None or rel == wanted)
                  and (rel != "depends_on" or source == a)]
        if chosen:
            out[edge] = order(chosen)
    return out
