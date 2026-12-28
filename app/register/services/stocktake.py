"""Stock-take (#95, docs/RECS-LABELS-SPEC.md calls 13 to 19): start, pause, resume and finish a stock-take, record
what is seen (a scanned short link or a typed tag), and work out found, wrong place and missing.

Access: running needs Editors and up or a custom role with the action "Run stock-takes" (call 17); seeing an asset
needs it to be inside the person's tag limit (the access hook hides stock-take items on other assets, so a limited
person sees only their part). Moving and marking missing need edit on assets.

Company (#851, #1008): a stock-take belongs to the company of the person who started it. For everyone else it does not
exist: not in the list, by its address, or in the activity log. Everyone reads, records and changes only their own
company's assets in it. One with no company (the upgrade could not tell) shows only while the register has one company.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import unquote, urlsplit

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import constants
from app.models import Asset, Location, StockTake, StockTakeItem, StockTakeResult, User, today_utc, utcnow
from app.platform.services import access, audit, companies, permissions
from app.register.services import asset_merge

STATUS_LABELS = {"open": "In progress", "paused": "Paused", "finished": "Finished"}
MAX_RAW = 500
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


class StockTakeError(Exception):
    """A refused action; the message is safe to show."""


def can_run(db: Session, user: User | None) -> bool:
    if user is None or not getattr(user, "is_active", False):
        return False
    grants = permissions.grants_of(db, user)
    if grants is not None:
        return "run_stock_takes" in grants.actions and grants.can("assets", "view")
    return getattr(user, "role", None) in ("editor", "admin")


def company_of(db: Session, user: User) -> int:
    """The company whose assets ``user`` works with here; 0, which matches nothing, for an account with none."""
    return companies.own_company(db, user) or 0


def company_clause(db: Session, user: User):
    """SQL on StockTake: the stock-takes of ``user``'s company (#1008)."""
    ours = StockTake.company_id == company_of(db, user)
    return ours if companies.several(db) else or_(ours, StockTake.company_id.is_(None))


def in_reach(db: Session, user: User, st: StockTake) -> bool:
    """The stock-take is one of ``user``'s company's, as ``company_clause`` lists them."""
    if st.company_id is None:
        return not companies.several(db)
    return companies.in_reach(db, user, st.company_id)


def can_read(db: Session, user: User | None) -> bool:
    if user is None or getattr(user, "role", None) in (None, "staff"):
        return False
    return permissions.can(db, user, "assets", "view")


def can_act(db: Session, user: User | None) -> bool:
    """Move wrong-place assets and mark missing ones (call 15)."""
    return can_run(db, user) and permissions.can(db, user, "assets", "edit")


def start(db: Session, user: User, location_id: int | None) -> StockTake:
    if not can_run(db, user):
        raise StockTakeError("You cannot run stock-takes.")
    location = None
    if location_id not in (None, "", 0):
        location = db.get(Location, int(location_id))
        if location is None:
            raise StockTakeError("Choose a location from the list.")
    st = StockTake(company_id=companies.own_company(db, user), location_id=location.id if location else None,
                   location_name=location.name if location else "", status="open", started_by=user.email[:254],
                   started_at=utcnow())
    db.add(st)
    db.flush()
    audit.record(db, user.email, "create", "stock_take", st.id, f"Started stock-take {st.id} at {where(st)}")
    return st


def where(st: StockTake) -> str:
    return st.location_name or "any location"


def _need_open(st: StockTake) -> None:
    if st.status == "finished":
        raise StockTakeError("This stock-take is finished.")


def _need_whole(db: Session, user: User, st: StockTake) -> None:
    """#369: a person limited by tag may change a stock-take's state only when every asset seen in it is inside their
    limit. Says nothing about how many assets are hidden."""
    limit = access.limit_for(db, user)
    if limit is None:
        return
    with access.unlimited(db):
        ids = {i for (i,) in db.query(StockTakeItem.asset_id).filter(StockTakeItem.stock_take_id == st.id,
                                                                   StockTakeItem.asset_id.isnot(None)).all()}
    if ids - access.visible_among(db, limit, ids):
        raise StockTakeError("This stock-take includes assets outside your access, so only someone whose access "
                             "is not limited by tag can do that.")


def _need_own(db: Session, user: User, st: StockTake) -> None:
    """Refused for another company's stock-take (#1008). The routes answer not found before this is reached."""
    if not in_reach(db, user, st):
        raise StockTakeError("That stock-take does not exist.")


def pause(db: Session, user: User, st: StockTake) -> None:
    if not can_run(db, user):
        raise StockTakeError("You cannot run stock-takes.")
    db.refresh(st, with_for_update=True)
    _need_own(db, user, st)
    _need_open(st)
    _need_whole(db, user, st)
    st.status = "paused"
    audit.record(db, user.email, "update", "stock_take", st.id, f"Paused stock-take {st.id}")
    db.flush()


def resume(db: Session, user: User, st: StockTake) -> None:
    if not can_run(db, user):
        raise StockTakeError("You cannot run stock-takes.")
    db.refresh(st, with_for_update=True)
    _need_own(db, user, st)
    _need_open(st)
    _need_whole(db, user, st)
    st.status = "open"
    audit.record(db, user.email, "update", "stock_take", st.id, f"Resumed stock-take {st.id}")
    db.flush()


def tag_from(raw: str, base_url: str) -> tuple[str | None, str]:
    """The asset tag in a scanned code or a typed value, and how it came ("scan" or "typed"). A scanned code counts only
    when it is this register's short link (call 14); anything else gives None."""
    value = (raw or "").strip()[:MAX_RAW]
    if "://" in value:
        parts, base = urlsplit(value), urlsplit(base_url or "")
        if not base.netloc or (parts.scheme, parts.netloc.lower()) != (base.scheme, base.netloc.lower()):
            return None, "scan"
        prefix = base.path.rstrip("/") + "/a/"
        if not parts.path.startswith(prefix):
            return None, "scan"
        tag = unquote(parts.path[len(prefix):])
        return (tag if _TAG_RE.fullmatch(tag) else None), "scan"
    return (value.upper() if _TAG_RE.fullmatch(value) else None), "typed"


def record_seen(db: Session, user: User, st: StockTake, raw: str, base_url: str,
                now: datetime | None = None) -> tuple[Asset, bool]:
    """Record the asset in ``raw`` as seen. Returns (asset, newly seen). Raises StockTakeError with words to show."""
    if not can_run(db, user):
        raise StockTakeError("You cannot run stock-takes.")
    db.refresh(st, with_for_update=True)
    _need_own(db, user, st)
    if st.status != "open":
        raise StockTakeError("Resume the stock-take first." if st.status == "paused" else "This stock-take is finished.")
    tag, how = tag_from(raw, base_url)
    if tag is None:
        if how == "scan" and not base_url:  # #1008: never guessed from the request
            raise StockTakeError("The register's address is not set, so label links cannot be read. Type the asset tag.")
        raise StockTakeError("That is not one of this register's labels." if how == "scan"
                             else "Type an asset tag, such as HW-000123.")
    # Case-insensitive, as the label short link is (app/register/routes/labels.py); the access hook hides other tags' assets.
    asset = (db.query(Asset).filter(func.lower(Asset.asset_tag) == tag.lower(),
                                    Asset.company_id == company_of(db, user)).first())
    if asset is None:
        raise StockTakeError(f"No asset {tag} that you can see.")
    # An old label of a merged asset means the one that took its place (docs/ASSET-MERGE-SPEC.md), when the person
    # may see it.
    asset = asset_merge.visible_survivor(db, asset) or asset
    existing = db.query(StockTakeItem).filter(StockTakeItem.stock_take_id == st.id,
                                              StockTakeItem.asset_id == asset.id).first()
    if existing is not None:
        return asset, False
    try:
        with db.begin_nested():  # a double scan at the same moment loses the race here, not as a server error (#405)
            db.add(StockTakeItem(stock_take_id=st.id, asset_id=asset.id, asset_tag=asset.asset_tag,
                                 seen_at=now or utcnow(), seen_by=user.email[:254], how=how))
            db.flush()
    except IntegrityError:
        return asset, False
    return asset, True


@dataclass
class Results:
    found: list[Asset]
    wrong_place: list[Asset]
    missing: list[Asset]
    seen: list[StockTakeItem]


def results(db: Session, st: StockTake, company_id: int | None = None) -> Results:
    """Found, wrong place and missing (call 15), within what the reader may see. ``company_id`` keeps it to one
    company's assets (#851), as every page and action does; None, for seeding, takes the whole register."""
    seen = (db.query(StockTakeItem).filter(StockTakeItem.stock_take_id == st.id)
            .order_by(StockTakeItem.seen_at, StockTakeItem.id).all())
    ids = [i.asset_id for i in seen if i.asset_id is not None]
    theirs = [Asset.company_id == company_id] if company_id is not None else []
    assets = {a.id: a for a in db.query(Asset).filter(Asset.id.in_(ids), *theirs).all()} if ids else {}
    seen = [i for i in seen if i.asset_id is None or i.asset_id in assets]
    found, wrong = [], []
    for item in seen:
        if item.asset_id is None:
            continue
        a = assets.get(item.asset_id)
        if a is None:
            continue
        if st.location_id is None or a.location_id == st.location_id:
            found.append(a)
        else:
            wrong.append(a)
    missing: list[Asset] = []
    if st.location_id is not None:
        q = (db.query(Asset).filter(Asset.location_id == st.location_id,
                                    Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES)))
        q = q.filter(*theirs)
        if ids:
            q = q.filter(Asset.id.notin_(ids))
        missing = q.order_by(Asset.asset_tag).all()
    key = lambda a: a.asset_tag  # noqa: E731
    return Results(sorted(found, key=key), sorted(wrong, key=key), missing, seen)


def finish(db: Session, user: User, st: StockTake, now: datetime | None = None) -> None:
    """Finish: one audit event per seen asset (the History line, call 16); seen assets stop being missing."""
    if not can_run(db, user):
        raise StockTakeError("You cannot run stock-takes.")
    db.refresh(st, with_for_update=True)
    _need_own(db, user, st)
    _need_open(st)
    _need_whole(db, user, st)
    now = now or utcnow()
    st.status, st.finished_by, st.finished_at = "finished", user.email[:254], now
    with access.unlimited(db):
        company = company_of(db, user)
        write_snapshot(db, st, now, company)
        items = results(db, st, company).seen  # another company's assets are never changed or recorded
        for item in items:
            if item.asset_id is None:
                continue
            audit.record(db, user.email, "update", "asset", item.asset_id,
                         f"Seen in stock-take {st.id} at {where(st)} on {item.seen_at:%d %b %Y}")
            asset = db.get(Asset, item.asset_id)
            if asset is not None and asset.missing_since is not None:
                asset.missing_since, asset.missing_stock_take_id = None, None
    audit.record(db, user.email, "update", "stock_take", st.id, f"Finished stock-take {st.id} at {where(st)}: "
                 f"{len(items)} seen")
    db.flush()


@dataclass
class Line:
    """One asset's line in a stock-take: from the live register while it is open, from the snapshot once finished."""
    asset_id: int | None
    tag: str
    name: str
    location: str  # where the asset was recorded, "" for nowhere
    seen_at: datetime | None
    seen_by: str
    how: str


@dataclass
class Report:
    found: list[Line]
    wrong_place: list[Line]
    missing: list[Line]
    removed: list[Line]
    from_snapshot: bool
    snapshot_at: datetime | None = None
    from_upgrade: bool = False


def _line(asset: Asset, item: StockTakeItem | None) -> Line:
    return Line(asset.id, asset.asset_tag, asset.name, asset.location.name if asset.location is not None else "",
                item.seen_at if item else None, item.seen_by if item else "", item.how if item else "")


def write_snapshot(db: Session, st: StockTake, now: datetime, company_id: int | None = None) -> None:
    """#495: write every asset's outcome, with the labels as they are now, as the stock-take is finished. Call it with
    no access limit on ``db`` so the whole stock-take is written."""
    db.query(StockTakeResult).filter(StockTakeResult.stock_take_id == st.id).delete()
    res = results(db, st, company_id)
    seen = {i.asset_id: i for i in res.seen}
    shown = set()
    for outcome, assets in (("found", res.found), ("wrong_place", res.wrong_place), ("missing", res.missing)):
        for a in assets:
            line = _line(a, seen.get(a.id))
            shown.add(a.id)
            db.add(StockTakeResult(stock_take_id=st.id, asset_id=a.id, outcome=outcome, asset_tag=line.tag[:40],
                                   asset_name=line.name[:300], location_name=line.location[:200],
                                   seen_at=line.seen_at, seen_by=line.seen_by, how=line.how))
    for item in res.seen:
        if item.asset_id is None:  # seen, then the asset was deleted: kept by its tag
            db.add(StockTakeResult(stock_take_id=st.id, asset_id=None, outcome="removed", asset_tag=item.asset_tag,
                                   seen_at=item.seen_at, seen_by=item.seen_by, how=item.how))
    st.snapshot_at, st.snapshot_from_upgrade = now, False
    db.flush()


def report(db: Session, st: StockTake, company_id: int) -> Report:
    """What the results page and CSV show, within what the reader may see. A finished stock-take comes from its
    snapshot (#495), so later moves, retirements and deletions do not change it; an open or paused one is live."""
    if st.status != "finished" or st.snapshot_at is None:
        res = results(db, st, company_id)
        seen = {i.asset_id: i for i in res.seen}
        return Report([_line(a, seen.get(a.id)) for a in res.found], [_line(a, seen.get(a.id)) for a in res.wrong_place],
                      [_line(a, None) for a in res.missing], [], False)
    rows = (db.query(StockTakeResult).filter(StockTakeResult.stock_take_id == st.id)
            .order_by(StockTakeResult.asset_tag, StockTakeResult.id).all())
    ids = [r.asset_id for r in rows if r.asset_id is not None]
    # The access hook hides assets outside a limited reader's tags; an asset that no longer exists cannot be placed
    # inside them, so only an unlimited reader sees those lines.
    visible = ({i for (i,) in db.query(Asset.id).filter(Asset.id.in_(ids), Asset.company_id == company_id).all()}
               if ids else set())
    limited = access.current(db) is not None
    out: dict[str, list[Line]] = {"found": [], "wrong_place": [], "missing": [], "removed": []}
    for r in rows:
        if r.asset_id is not None and r.asset_id not in visible:
            continue
        if r.asset_id is None and (limited or (ids and not visible)):
            continue
        out[r.outcome].append(Line(r.asset_id, r.asset_tag, r.asset_name, r.location_name, r.seen_at, r.seen_by, r.how))
    return Report(out["found"], out["wrong_place"], out["missing"], out["removed"], True, st.snapshot_at,
                  st.snapshot_from_upgrade)


def _wrong_place_assets(db: Session, st: StockTake, company_id: int) -> dict[int, Asset]:
    ids = [line.asset_id for line in report(db, st, company_id).wrong_place if line.asset_id is not None]
    assets = (db.query(Asset).filter(Asset.id.in_(ids)).order_by(Asset.id)
              .populate_existing().with_for_update().all()) if ids else []
    return {a.id: a for a in assets if a.location_id != st.location_id and a.lifecycle_stage != "disposed"}


def _missing_assets(db: Session, st: StockTake, company_id: int) -> dict[int, Asset]:
    if st.status == "finished" and st.snapshot_at is not None:
        ids = [l.asset_id for l in report(db, st, company_id).missing if l.asset_id is not None]
        assets = (db.query(Asset).filter(Asset.id.in_(ids)).order_by(Asset.id)
                  .populate_existing().with_for_update().all()) if ids else []
        return {a.id: a for a in assets
                if a.location_id == st.location_id and a.lifecycle_stage not in constants.INACTIVE_STAGES}
    return {a.id: a for a in results(db, st, company_id).missing}


def move_here(db: Session, user: User, st: StockTake, asset_ids) -> int:
    """Move wrong-place assets of a finished or open stock-take with a location to its location. Audited per asset."""
    if not can_act(db, user):
        raise StockTakeError("You cannot change assets.")
    db.refresh(st, with_for_update=True)
    _need_own(db, user, st)
    if st.location_id is None:
        raise StockTakeError("This stock-take has no location to move assets to.")
    wrong = _wrong_place_assets(db, st, company_of(db, user))
    moved = 0
    for rid in {int(i) for i in asset_ids or []}:
        asset = wrong.get(rid)
        if asset is None:
            continue
        before = asset.location.name if asset.location is not None else "none"
        asset.location_id = st.location_id
        audit.record(db, user.email, "update", "asset", asset.id,
                     f"Moved to {where(st)} after stock-take {st.id}", {"location": [before, where(st)]})
        moved += 1
    db.flush()
    return moved


def mark_missing(db: Session, user: User, st: StockTake, asset_ids, today: date | None = None) -> int:
    """Mark missing assets of a finished stock-take (call 15). Audited per asset."""
    if not can_act(db, user):
        raise StockTakeError("You cannot change assets.")
    db.refresh(st, with_for_update=True)
    _need_own(db, user, st)
    if st.status != "finished":
        raise StockTakeError("Finish the stock-take first.")
    missing = _missing_assets(db, st, company_of(db, user))
    today, marked = today or today_utc(), 0
    for rid in {int(i) for i in asset_ids or []}:
        asset = missing.get(rid)
        if asset is None:
            continue
        asset.missing_since, asset.missing_stock_take_id = today, st.id
        audit.record(db, user.email, "update", "asset", asset.id, f"Marked missing after stock-take {st.id} at {where(st)}")
        marked += 1
    db.flush()
    return marked


def clear_missing(db: Session, user: User, asset: Asset) -> None:
    if not permissions.can(db, user, "assets", "edit"):
        raise StockTakeError("You cannot change assets.")
    if asset.missing_since is None:
        return
    asset.missing_since, asset.missing_stock_take_id = None, None
    audit.record(db, user.email, "update", "asset", asset.id, "Cleared the missing mark")
    db.flush()


def csv_rows(st: StockTake, rep: Report | Results) -> list[list[str]]:
    if isinstance(rep, Results):  # the live lists, as before #495
        seen = {i.asset_id: i for i in rep.seen}
        rep = Report([_line(a, seen.get(a.id)) for a in rep.found], [_line(a, seen.get(a.id)) for a in rep.wrong_place],
                     [_line(a, None) for a in rep.missing], [], False)
    rows = [["Result", "Tag", "Name", "Recorded location", "Seen at", "Seen by", "How"]]
    for label, lines in (("Found", rep.found), ("Wrong place", rep.wrong_place), ("Missing", rep.missing),
                         ("Seen, asset since removed", rep.removed)):
        for line in lines:
            rows.append([label, line.tag, line.name, line.location,
                         f"{line.seen_at:%Y-%m-%d %H:%M}" if line.seen_at else "", line.seen_by, line.how])
    return rows


__all__ = ["STATUS_LABELS", "StockTakeError", "can_run", "can_read", "can_act", "start", "where", "pause", "resume",
           "tag_from", "record_seen", "Results", "results", "Line", "Report", "write_snapshot", "report", "finish", "move_here", "mark_missing", "clear_missing",
           "csv_rows", "company_of", "company_clause", "in_reach"]
