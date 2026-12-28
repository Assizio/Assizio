"""Stock-take pages (#95; docs/RECS-LABELS-SPEC.md calls 13 to 17 and 19, Task X3).

Routes: GET /stock-takes (the list and the start form), POST /stock-takes/new, GET /stock-takes/{stock_take_id} (the
scanning page while open or paused), POST .../seen, .../pause, .../resume, .../finish, GET .../results, GET
.../results.csv, POST .../move, POST .../missing, and POST /assets/{asset_id}/missing/clear. The router is
``stocktake`` in this domain's ROUTER_MODULES (app/register/routes/__init__.py). Every POST keeps require_csrf. A service refusal goes
back as a flash, a field message or a JSON answer for the scanning script, never a 500. The scanning page works with
script off; the camera is added by static/js/stocktake.js.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.ids import parse_id
from app.models import Asset, Location, StockTake, StockTakeItem, User, today_utc
from app.platform.services import modules
from app.deps import form_fields, form_values, get_db, user_dep
from app.security import require_csrf
from app.platform.services import csvio, site
from app.register.services import stocktake
from app.templating import render

router = APIRouter()
PAGE = "/stock-takes"
NAV = "stock_takes"  # the sidebar entry under Assets (the release owner adds it to app/platform/services/nav.py)
RECENT = 10  # the last seen shown on the scanning page
NO_STORE = {"Cache-Control": "no-store"}
SCAN_PERMISSIONS_POLICY = "camera=(self), microphone=(), geolocation=()"
HOW = {"scan": "Scanned", "typed": "Typed"}
FORBIDDEN_READ = "You cannot see stock-takes."
NOT_FOUND = "Stock-take not found"


def _when(value) -> str:
    return f"{value:%d %b %Y %H:%M}" if value else ""


def _stock_take(db: Session, user: User, stock_take_id: int) -> StockTake:
    """The stock-take, or not found: another company's reads as one that does not exist (#1008)."""
    st = db.get(StockTake, stock_take_id)
    if st is None or not stocktake.in_reach(db, user, st):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return st


def _page_redirect(stock_take_id: int) -> RedirectResponse:
    return RedirectResponse(f"{PAGE}/{stock_take_id}", status_code=303)


def _results_redirect(stock_take_id: int) -> RedirectResponse:
    return RedirectResponse(f"{PAGE}/{stock_take_id}/results", status_code=303)


def _ids(values: dict[str, list[str]]) -> list[int]:
    """The ticked asset ids: valid positive record ids, so a crafted value never reaches the service as an error."""
    return [pid for pid in (parse_id(v) for v in values.get("ids", [])) if pid is not None]


def _location_id(raw: str) -> int | None:
    value = (raw or "").strip()
    if value == "":
        return None
    parsed = parse_id(value)
    if parsed is not None:
        return parsed
    raise stocktake.StockTakeError("Choose a location from the list.")


def _json(payload: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers=NO_STORE)


# ---------------------------------------------------------------------------- list and start

@router.get(PAGE)
def stock_takes_list(request: Request, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("viewer")),
                     _module: None = Depends(modules.require("stocktakes"))) -> Response:
    if not stocktake.can_read(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, FORBIDDEN_READ)
    from sqlalchemy import Date, cast, select
    from app.models import Asset
    from app.register.services.list_filters import Field
    from app.register.services.queue_lists import queue
    from app.register.services.search_scope import scope_for

    fields = [Field("where", "Location", "text", StockTake.location_name),
              Field("started_by", "Started by", "text", StockTake.started_by),
              Field("started", "Started", "date", cast(StockTake.started_at, Date)),
              Field("status", "Status", "choice", StockTake.status, tuple(stocktake.STATUS_LABELS.items()))]
    labels = dict(started="Started", where="Where", status="Status", started_by="Started by", seen="Seen",
                  finished="Finished")
    context = queue(db, user, request, "stock_takes",
                    db.query(StockTake).filter(stocktake.company_clause(db, user)), fields, labels,
                    [StockTake.location_name, StockTake.started_by], [StockTake.started_at.desc(), StockTake.id.desc()])
    takes = context.pop("rows")
    scope = scope_for(user)
    visible = StockTakeItem.asset_id.in_(select(Asset.id).where(scope.asset_clause()))
    if scope.tag_limit is None:
        visible = visible | StockTakeItem.asset_id.is_(None)
    seen = dict(db.query(StockTakeItem.stock_take_id, func.count(StockTakeItem.id))
                .filter(StockTakeItem.stock_take_id.in_([st.id for st in takes]), visible)
                .group_by(StockTakeItem.stock_take_id).all())
    rows = [{"id": st.id, "status": stocktake.STATUS_LABELS.get(st.status, st.status), "state": st.status,
             "where": stocktake.where(st), "started_by": st.started_by, "started_at": _when(st.started_at),
             "finished_by": st.finished_by, "finished_at": _when(st.finished_at), "seen": seen.get(st.id, 0)}
            for st in takes]
    can_run = stocktake.can_run(db, user)
    locations = db.query(Location).order_by(Location.name).all() if can_run else []
    return render(request, "stock_takes.html", nav=NAV, title="Stock-takes", rows=rows, can_run=can_run,
                  locations=locations, **context)


@router.post(PAGE + "/new")
def start_stock_take(request: Request, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                     fields: dict[str, str] = Depends(form_fields),
                     _module: None = Depends(modules.require("stocktakes"))) -> Response:
    try:
        st = stocktake.start(db, user, _location_id(fields.get("location_id", "")))
        stock_take_id = st.id
        db.commit()
    except stocktake.StockTakeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    return _page_redirect(stock_take_id)


# ---------------------------------------------------------------------------- the scanning page

@router.get(PAGE + "/{stock_take_id}")
def stock_take_page(stock_take_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("viewer")),
                    _module: None = Depends(modules.require("stocktakes"))) -> Response:
    if not stocktake.can_read(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, FORBIDDEN_READ)
    st = _stock_take(db, user, stock_take_id)
    if st.status == "finished":
        return _results_redirect(st.id)
    res = stocktake.results(db, st, stocktake.company_of(db, user))
    names = {a.id: a for a in res.found + res.wrong_place}
    recent = []
    for item in list(reversed(res.seen))[:RECENT]:  # seen oldest first, so the newest come first
        asset = names.get(item.asset_id) if item.asset_id is not None else None
        recent.append({"tag": asset.asset_tag if asset else item.asset_tag, "name": asset.name if asset else "",
                       "when": _when(item.seen_at), "how": HOW.get(item.how, item.how)})
    page = render(request, "stock_take.html", nav=NAV, title=f"Stock-take {st.id}", st=st,
                  where=stocktake.where(st), status_label=stocktake.STATUS_LABELS.get(st.status, st.status),
                  started=_when(st.started_at), started_by=st.started_by, found=len(res.found),
                  wrong=len(res.wrong_place), total=len(res.seen), recent=recent,
                  can_run=stocktake.can_run(db, user))
    # #367: the app's default Permissions-Policy blocks the camera everywhere; this one page lets its own
    # origin use it for scanning (main.py only sets the default when a route has not set one).
    page.headers["Permissions-Policy"] = SCAN_PERMISSIONS_POLICY
    return page


@router.post(PAGE + "/{stock_take_id}/seen")
def record_seen_route(stock_take_id: int, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                      fields: dict[str, str] = Depends(form_fields),
                      _module: None = Depends(modules.require("stocktakes"))) -> Response:
    """A scanned code or a typed tag. A form post goes back to the scanning page with a flash; a request that
    accepts JSON (the script) gets {ok, message, tag, name, found, wrong, total}. The service decides scan or typed (``how``
    in the form is ignored)."""
    wants_json = "application/json" in request.headers.get("accept", "").lower()
    st = db.get(StockTake, stock_take_id)
    if st is None or not stocktake.in_reach(db, user, st):
        if wants_json:
            return _json({"ok": False, "message": "That stock-take does not exist."}, status.HTTP_404_NOT_FOUND)
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    try:
        asset, newly = stocktake.record_seen(db, user, st, fields.get("code", ""), site.register_address(db))
        tag, name = asset.asset_tag, asset.name
        db.commit()
    except stocktake.StockTakeError as exc:
        db.rollback()
        if wants_json:
            return _json({"ok": False, "message": str(exc)}, 422)
        request.session["flash"] = str(exc)
        return _page_redirect(stock_take_id)
    label = f"{tag} {name}".strip()
    message = f"{label} seen" if newly else f"{label} already seen"
    if wants_json:
        res = stocktake.results(db, st, stocktake.company_of(db, user))
        return _json({"ok": True, "message": message, "tag": tag, "name": name, "found": len(res.found),
                      "wrong": len(res.wrong_place), "total": len(res.seen)})
    request.session["flash"] = message
    return _page_redirect(stock_take_id)


@router.post(PAGE + "/{stock_take_id}/pause")
def pause_stock_take(stock_take_id: int, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                     _module: None = Depends(modules.require("stocktakes"))) -> Response:
    st = _stock_take(db, user, stock_take_id)
    try:
        stocktake.pause(db, user, st)
        db.commit()
    except stocktake.StockTakeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    return _page_redirect(stock_take_id)


@router.post(PAGE + "/{stock_take_id}/resume")
def resume_stock_take(stock_take_id: int, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                      _module: None = Depends(modules.require("stocktakes"))) -> Response:
    st = _stock_take(db, user, stock_take_id)
    try:
        stocktake.resume(db, user, st)
        db.commit()
    except stocktake.StockTakeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    return _page_redirect(stock_take_id)


@router.post(PAGE + "/{stock_take_id}/finish")
def finish_stock_take(stock_take_id: int, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                      fields: dict[str, str] = Depends(form_fields),
                      _module: None = Depends(modules.require("stocktakes"))) -> Response:
    """Finish needs the confirm box ticked (a form with no script). Then the results page."""
    st = _stock_take(db, user, stock_take_id)
    if fields.get("confirm") != "1":
        request.session["flash"] = "Tick the box to confirm the stock-take is finished, then finish it again."
        return _page_redirect(stock_take_id)
    try:
        stocktake.finish(db, user, st)
        db.commit()
    except stocktake.StockTakeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return _page_redirect(stock_take_id)
    return _results_redirect(stock_take_id)


# ---------------------------------------------------------------------------- results and evidence

def _row(line: stocktake.Line) -> dict:
    return {"id": line.asset_id, "tag": line.tag, "name": line.name, "location": line.location or "None",
            "seen_by": line.seen_by, "seen_at": _when(line.seen_at), "how": HOW.get(line.how, "")}


def _snapshot_note(rep: stocktake.Report) -> str:
    if rep.from_upgrade and rep.snapshot_at is not None:
        return ("This stock-take was finished before results were kept as they were. They were written down on "
                f"{_when(rep.snapshot_at)}, when the register was upgraded, so they show where assets were then, "
                "not on the day it finished.")
    return ""


@router.get(PAGE + "/{stock_take_id}/results")
def results_page(stock_take_id: int, request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("viewer")),
                 _module: None = Depends(modules.require("stocktakes"))) -> Response:
    if not stocktake.can_read(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, FORBIDDEN_READ)
    st = _stock_take(db, user, stock_take_id)
    from app.register.services import stock_results

    rep, context = stock_results.page(db, user, request, st)
    act = stocktake.can_act(db, user)
    return render(request, "stock_take_results.html", nav=NAV, title=f"Results of stock-take {st.id}", st=st,
                  where=stocktake.where(st), status_label=stocktake.STATUS_LABELS.get(st.status, st.status),
                  started=_when(st.started_at), started_by=st.started_by, finished=_when(st.finished_at),
                  finished_by=st.finished_by,
                  found=[_row(l) for l in rep.found], wrong=[_row(l) for l in rep.wrong_place],
                  missing=[_row(l) for l in rep.missing], removed=[_row(l) for l in rep.removed],
                  snapshot_note=_snapshot_note(rep), **context,
                  can_act=act, can_move=act and st.location_id is not None,
                  can_mark=act and st.status == "finished" and st.location_id is not None)


@router.get(PAGE + "/{stock_take_id}/results.csv")
def results_csv(stock_take_id: int, request: Request, db: Session = Depends(get_db),
                user: User = Depends(user_dep("viewer")),
                _module: None = Depends(modules.require("stocktakes"))) -> Response:
    if not stocktake.can_read(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, FORBIDDEN_READ)
    st = _stock_take(db, user, stock_take_id)
    from app.register.services import stock_results

    rows = stocktake.csv_rows(st, stock_results.page(db, user, request, st, download=True))
    filename = f"stock-take-{st.id}-{today_utc().isoformat()}.csv"
    return Response(content=csvio.to_csv(rows[0], rows[1:]), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post(PAGE + "/{stock_take_id}/move")
def move_wrong_place(stock_take_id: int, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                     values: dict[str, list[str]] = Depends(form_values),
                     _module: None = Depends(modules.require("stocktakes"))) -> Response:
    st = _stock_take(db, user, stock_take_id)
    try:
        moved = stocktake.move_here(db, user, st, _ids(values))
        where = stocktake.where(st)
        db.commit()
        request.session["flash"] = f"Moved {moved} asset{'' if moved == 1 else 's'} to {where}."
    except stocktake.StockTakeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    return _results_redirect(stock_take_id)


@router.post(PAGE + "/{stock_take_id}/missing")
def mark_missing(stock_take_id: int, request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                 values: dict[str, list[str]] = Depends(form_values),
                 _module: None = Depends(modules.require("stocktakes"))) -> Response:
    st = _stock_take(db, user, stock_take_id)
    try:
        marked = stocktake.mark_missing(db, user, st, _ids(values))
        db.commit()
        request.session["flash"] = f"Marked {marked} asset{'' if marked == 1 else 's'} as missing."
    except stocktake.StockTakeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    return _results_redirect(stock_take_id)


@router.post("/assets/{asset_id}/missing/clear")

def clear_missing_mark(asset_id: int, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf)) -> Response:
    asset = db.get(Asset, asset_id)  # the access hook hides an asset outside a limited person's tags
    if asset is None or asset.company_id != user.company_id:  # #851
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    try:
        stocktake.clear_missing(db, user, asset)
        db.commit()
        request.session["flash"] = "The missing mark is cleared."
    except stocktake.StockTakeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    return RedirectResponse(f"/assets/{asset_id}", status_code=303)


__all__ = ["router"]
