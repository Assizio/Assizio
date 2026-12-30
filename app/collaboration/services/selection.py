"""Selecting records on the lists and what a selection carries (#266; docs/NOTES-NOTIFY-SPEC.md X3, calls 17, 20 and 22).

The lists post the ticked ids (``ids``), \"select all on this page\" (``select_page``) and \"select all N matching\"
(``all_matching``) with the list's own filter query string (``query``). ``matching_ids`` re-runs that filter on the
server under the sender's scope, so a posted id outside the filter is never sent. Bulk tags go through
services/tags.apply_form_tags, which keeps to the person's tag limit, and every change is audited on its record.
Functions flush; callers commit.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from urllib.parse import parse_qsl, urlencode

from sqlalchemy import false, or_
from sqlalchemy.orm import Session
from starlette.datastructures import QueryParams
from starlette.responses import RedirectResponse

from app.ids import parse_id
from app.models import Asset, AssetTag, Contract, ServiceRequestItem, SendTemplate, Tag, User, today_utc
from app.register.services.assets import like_pattern
from app.platform.services import access, audit, permissions
from app.register.services import asset_filters, contract_filters, filter_values, register_lists
from app.collaboration.services import records
from app.register.services import search_scope
from app.collaboration.services import service_desk
from app.register.services import tags as tag_service
from app.reporting.services import coverage_dates

# The list page each selectable kind is listed on.
LIST_PATHS = {"asset": "/assets", "person": "/people", "contract": "/contracts"}
# Query parameters that belong to the selection or the form, never to the filter.
SKIP = frozenset({"ids", "select", "select_page", "all_matching", "page", "query", "csrf_token", "op", "tag",
                  "next", "reference"})
DISCUSSION = "Discussion"
MAX_QUERY_PAIRS = 200


def clean_query(raw: object) -> str:
    """The filter part of a list's query string: the filter and sort parameters only, in the order given."""
    pairs = [(k, v) for k, v in parse_qsl(str(raw or ""), keep_blank_values=True)
             if k not in SKIP and k.isascii()]
    return urlencode(pairs) if len(pairs) <= MAX_QUERY_PAIRS else "expr=unavailable"


def safe_next(raw: object, fallback: str = "/") -> str:
    """A same-site path to go back to after a form (the record page); anything else goes to ``fallback``."""
    text = str(raw or "")
    if not text.startswith("/") or text.startswith("//") or "\\" in text or len(text) > 300:
        return fallback
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return fallback
    return text


def select_redirect(request, path: str) -> RedirectResponse | None:
    """The list's selection buttons are plain GET submits carrying the filter (``query``). They redirect to the
    list with the filter in its own parameters, the ticked ids, and ``select_page=1`` or ``all_matching=1``, so the
    list shows the selection with no script. Returns None for every other request."""
    params = request.query_params
    if "query" not in params or not ("all_matching" in params or params.get("select") == "page"):
        return None
    pairs = parse_qsl(clean_query(params.get("query")), keep_blank_values=False)
    pairs += [("ids", str(pid)) for pid in (parse_id(value) for value in params.getlist("ids")) if pid is not None][:500]
    if params.get("select") == "page":
        pairs.append(("select_page", "1"))
    else:
        pairs.append(("all_matching", "1"))
    return RedirectResponse(path + "?" + urlencode(pairs), status_code=303)


def list_state(db: Session, user: User, kind: str, request, total: int, path: str,
               compared_at: datetime | None = None) -> dict | None:
    """What the list's bulk bar needs, or None when this person may neither send nor tag (call 21 and the spec's
    X3 rule: the boxes show only for people who may send or tag). ``compared_at`` is the time a tool filter was
    measured at: the bar's query always carries it, so a change applies to the assets the list showed (#850)."""
    can_send = permissions.may_send_records(db, user) and getattr(user, "role", None) != "staff"
    can_tag = kind == "asset" and permissions.can(db, user, "assets", "edit")
    if not (can_send or can_tag):
        return None
    tags: list[Tag] = []
    if can_tag:
        limit = access.current(db)
        tags = [t for t in tag_service.all_tags(db) if limit is None or t.id in limit]
    ticked = {pid for pid in (parse_id(v) for v in request.query_params.getlist("ids")) if pid is not None}
    query = clean_query(request.url.query)
    if compared_at is not None:
        query = urlencode([(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k != "comparison_at"]
                          + [("comparison_at", coverage_dates.stamp(compared_at))])
    stages, open_batches = {}, []
    if can_tag:  # 3.13.0 (#201, #204): the bulk stage change and "Add to disposal batch" are editors' actions
        from app import constants
        from app.register.services import disposal

        stages, open_batches = constants.LIFECYCLE_STAGES, disposal.open_batches(db, user.company_id)
    return {"kind": kind, "path": path, "query": query, "can_send": can_send,
            "can_tag": can_tag, "tags": tags, "ticked": ticked, "stages": stages, "open_batches": open_batches,
            "select_page": request.query_params.get("select_page") == "1",
            "all_matching": request.query_params.get("all_matching") == "1", "matching": total}


def _asset_filter(db: Session, user: User, raw: str):
    """The asset list's filter from a posted query, measured as the list measured it: the reader's company settings
    and the comparison time the list sent (#850). A tool filter without a usable time is refused, because the assets
    it was showing can no longer be told."""
    from app.register.services import list_views

    scope = search_scope.scope_for(user)
    params = list_views.explicit(db, user, "assets", QueryParams(raw))
    flt = asset_filters.parse(db, filter_values.permitted("assets", params, scope))
    if flt.problem:
        raise service_desk.SendError(flt.problem)
    if flt.tools:
        times = params.getlist("comparison_at")
        when = coverage_dates.parse(times[0]) if len(times) == 1 else None
        if when is None or not user.company_id or not scope.allows("asset"):
            raise service_desk.SendError("The list's comparison time is missing or not valid. Open the list again, "
                                         "then select the assets.")
        flt = coverage_dates.pinned(flt, user, scope, when)
    return flt


def _apply_asset_overlays(db: Session, user: User, query, raw: str):
    """Apply Wave 4 ``saved_query_id`` and Wave 6 ``coverage_policy_id``/``policy_bucket`` overlays (fail-closed)."""
    from sqlalchemy import Integer, any_, bindparam
    from sqlalchemy.dialects.postgresql import ARRAY
    from app.platform import extensions

    params = QueryParams(raw)
    raw_sq = (params.get("saved_query_id") or "").strip()
    if raw_sq:
        match_fn = extensions.load().capability("query.matching_asset_ids")
        if not callable(match_fn):
            raise service_desk.SendError("Saved intelligence queries require Assizio Intelligence.")
        try:
            sq_row, sq_ids = match_fn(db, user, raw_sq)
        except ValueError as exc:
            raise service_desk.SendError(str(exc)) from None
        if sq_row is None or sq_ids is None:
            raise service_desk.SendError("That saved query is not available for this asset list.")
        query = query.filter(
            Asset.id == any_(bindparam("sel_sq_ids", sorted(sq_ids), type_=ARRAY(Integer)))
            if sq_ids else false()
        )

    raw_cp = (params.get("coverage_policy_id") or "").strip()
    raw_bucket = (params.get("policy_bucket") or "").strip().lower()
    if raw_cp or raw_bucket:
        if not raw_cp:
            raise service_desk.SendError("policy_bucket requires coverage_policy_id.")
        cp_fn = extensions.load().capability("coverage.matching_policy_bucket_ids")
        if not callable(cp_fn):
            raise service_desk.SendError("Coverage policies require Assizio Intelligence.")
        try:
            cp_policy, cp_ev, cp_ids = cp_fn(db, user, raw_cp, raw_bucket or "review_now")
        except ValueError as exc:
            raise service_desk.SendError(str(exc)) from None
        if cp_policy is None or cp_ev is None or cp_ids is None:
            raise service_desk.SendError("That coverage policy is not available for this asset list.")
        query = query.filter(
            Asset.id == any_(bindparam("sel_cp_ids", sorted(cp_ids), type_=ARRAY(Integer)))
            if cp_ids else false()
        )
    return query


def still_matching(db: Session, user: User, sel: service_desk.Selection, raw: str) -> service_desk.Selection:
    """The reloaded assets that still meet the list's filter (#850); the others are dropped and counted."""
    flt = _asset_filter(db, user, raw)
    ids = [asset.id for asset in sel.records]
    if not ids:
        return sel
    base = asset_filters.apply(db.query(Asset.id).filter(Asset.id.in_(ids)), flt, db, today_utc())
    found = {row.id for row in _apply_asset_overlays(db, user, base, raw)}
    kept = [asset for asset in sel.records if asset.id in found]
    return service_desk.Selection(sel.kind, kept, sel.dropped + len(ids) - len(kept))


def _person_search(scope, needle: str):
    names = scope.list_search_fields("person")
    if not names:
        return false()
    pattern = like_pattern(needle)
    return or_(*(getattr(User, name).ilike(pattern, escape="\\") for name in names))


def matching_ids(db: Session, user: User, kind: str, query: str) -> list[int]:
    """Every record the list's filter finds for ``user`` (call 17). The filter is the same one the list runs: the
    asset filter for assets, the people search and the contract filter. Refused when more than MAX_SELECTION."""
    scope = search_scope.scope_for(user)
    from app.register.services import list_views

    key = {"asset": "assets", "contract": "contracts", "person": "people"}.get(kind, "")
    params = list_views.explicit(db, user, key, QueryParams(clean_query(query)))
    if kind == "asset":
        cleaned = clean_query(query)
        base = asset_filters.apply(db.query(Asset.id), _asset_filter(db, user, cleaned), db, today_utc())
        found = _apply_asset_overlays(db, user, base, cleaned).order_by(Asset.asset_tag)
        ids = [row.id for row in found.limit(service_desk.MAX_SELECTION + 1)]
    elif kind == "contract":
        try:
            scoped = filter_values.permitted("contracts", params, scope, strict=True)
            contract_flt = contract_filters.parse(db, scoped, strict=True)
        except ValueError as exc:
            raise service_desk.SendError(str(exc)) from None
        found = contract_filters.apply(db.query(Contract.id), contract_flt, today_utc())
        found = register_lists.apply(db, scope, "contracts", params, found)
        ids = [row.id for row in found.order_by(Contract.id).limit(service_desk.MAX_SELECTION + 1)]
    elif kind == "person":
        needle = (params.get("q") or "").strip()
        query_people = register_lists.apply(db, scope, "people", params, db.query(User.id))
        if needle:
            query_people = query_people.filter(_person_search(scope, needle))
        ids = [row.id for row in query_people.order_by(User.display_name, User.id).limit(service_desk.MAX_SELECTION + 1)]
    else:
        raise service_desk.SendError("Those records cannot be sent.")
    if len(ids) > service_desk.MAX_SELECTION:
        raise service_desk.SendError(f"Select at most {service_desk.MAX_SELECTION} records at a time. "
                                     "Narrow the filter first.")
    return ids


@dataclass
class TagPlan:
    tag: Tag
    op: str
    change: list
    unchanged: int
    refused: list
    revision: str


def selected_assets(db, user, ids, raw, all_matching, *, lock):
    """Reload the posted subset in one bounded query, including the original filter and current scope."""
    if not permissions.can(db, user, "assets", "edit"):
        raise service_desk.SendError("You cannot change asset tags.")
    if len(ids) > service_desk.RAW_ID_LIMIT:
        raise service_desk.SendError("Choose up to 500 assets.")
    query = asset_filters.apply(db.query(Asset), _asset_filter(db, user, raw), db)
    query = _apply_asset_overlays(db, user, query, raw)
    if not all_matching:
        wanted = {v for raw_id in ids if (v := parse_id(raw_id)) is not None}
        if len(wanted) > service_desk.MAX_SELECTION:
            raise service_desk.SendError("Choose up to 500 assets.")
        query = query.filter(Asset.id.in_(wanted))
    if lock:
        query = query.with_for_update().populate_existing()
    found = query.order_by(Asset.id).limit(service_desk.MAX_SELECTION + 1).all()
    if not found or len(found) > service_desk.MAX_SELECTION:
        raise service_desk.SendError("Choose between one and 500 visible assets.")
    return found


def tag_plan(db, user, assets, tag_id, op):
    if op not in ("add", "remove"):
        raise service_desk.SendError("Choose add or remove a tag.")
    tid = parse_id(tag_id)
    limit = search_scope.scope_for(user).tag_limit
    if tid is None or (limit is not None and tid not in limit):
        raise service_desk.SendError("Choose an available tag.")
    tag = db.query(Tag).filter(Tag.id == tid).with_for_update(read=True).one_or_none()
    if tag is None:
        raise service_desk.SendError("Choose an available tag.")
    manual, rules = defaultdict(set), defaultdict(set)
    ids = [a.id for a in assets]
    for aid, key, rule in db.query(AssetTag.asset_id, AssetTag.tag_id, AssetTag.rule_id).filter(AssetTag.asset_id.in_(ids)):
        (manual if rule is None else rules)[aid].add(key)
    change, refused = [], []
    for asset in assets:
        hand = manual[asset.id]
        if (tid in hand) == (op == "add"):
            continue
        wanted = hand ^ {tid}
        if len(wanted) > tag_service.MAX_PER_ASSET or (limit is not None and not (wanted | rules[asset.id]) & limit):
            refused.append(asset.asset_tag)
        else:
            change.append(asset)
    state = [user.id, tag.id, tag.name, op, ids, [a.id for a in change], refused,
             [(i, sorted(manual[i]), sorted(rules[i])) for i in ids]]
    rev = hashlib.sha256(json.dumps(state).encode()).hexdigest()
    return TagPlan(tag, op, change, len(ids) - len(change) - len(refused), refused, rev)


def apply_tag_plan(db, plan, actor):
    ids = [asset.id for asset in plan.change]
    if not ids:
        return
    if plan.op == "add":
        db.add_all(AssetTag(asset_id=i, tag_id=plan.tag.id) for i in ids)
    else:
        db.query(AssetTag).filter(AssetTag.asset_id.in_(ids), AssetTag.tag_id == plan.tag.id,
                                  AssetTag.rule_id.is_(None)).delete(synchronize_session=False)
    db.flush()
    tag_service.refresh_copies(db, ids)
    verb = "added to" if plan.op == "add" else "removed from"
    for asset in plan.change:
        audit.record(db, actor, "update", "asset", asset.id, f"Tag {plan.tag.name} {verb} the asset (selection)")
    db.flush()


def change_tags(db: Session, user: User, assets: list, tag_id: object, op: str, actor: str) -> tuple[int, int, list]:
    selected = selected_assets(db, user, [a.id for a in assets], "", False, lock=True)
    plan = tag_plan(db, user, selected, tag_id, op)
    apply_tag_plan(db, plan, actor)
    return len(plan.change), plan.unchanged, plan.refused


def delete_template(db: Session, template_id: object, actor: str) -> None:
    """Remove a custom send template (Admins). Built-in templates cannot be removed."""
    tid = parse_id(template_id)
    row = db.get(SendTemplate, tid) if tid is not None else None
    if row is None:
        raise service_desk.SendError("No such template.")
    name = row.name
    db.delete(row)
    db.flush()
    audit.record(db, actor, "delete", "setting", None, f"Deleted the send template {name}")


def request_chips(db: Session, user: User, kind: str, record_id: int, next_path: str) -> dict:
    """The context for _request_chips.html on a record page: its open requests with the date, recipients, ticket
    reference and the outcome of this record's item (call 20). Forms show only to people who may send."""
    column = getattr(ServiceRequestItem, records.KINDS[kind].column)
    rows = []
    for request in service_desk.open_requests(db, kind, record_id):
        item = (db.query(ServiceRequestItem)
                .filter(ServiceRequestItem.request_id == request.id, column == int(record_id)).first())
        outcome = {"confirmed": "confirmed by sync", "present": "still present"}.get(item.outcome if item else "", "")
        rows.append({"id": request.id, "sent": request.sent_at, "subject": request.subject,
                     "recipients": ", ".join(request.recipients or []), "reference": request.ticket_reference,
                     "outcome": outcome, "mail": service_desk.mail_status(db, request)})
    can_send = permissions.may_send_records(db, user) and getattr(user, "role", None) != "staff"
    return {"request_chips": rows, "chips_can_send": can_send, "chips_next": safe_next(next_path)}


def discussions(db, kind, ids):
    """Batch the comments and authors for a bounded, already authorised selection."""
    from app.models import Comment

    key = getattr(Comment, records.KINDS[kind].column)
    rows = (db.query(key, Comment.created_at, User.display_name, Comment.body)
            .outerjoin(User, User.id == Comment.author_id)
            .filter(key.in_(ids), Comment.deleted_at.is_(None))
            .order_by(key, Comment.created_at, Comment.id))
    lines = defaultdict(list)
    for ident, stamp, name, body in rows:
        author = name if name is not None else "removed person"
        lines[ident].append(f"{stamp:%d %b %Y %H:%M} {author}: {body}")
    return {key: "\n".join(values) for key, values in lines.items()}


def discussion(db: Session, kind: str, record_id: int) -> str:
    return discussions(db, kind, [record_id]).get(record_id, "")
