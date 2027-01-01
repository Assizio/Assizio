"""Shared software list, evidence, exception and download views."""
from collections import defaultdict
from datetime import date, timedelta
from dataclasses import replace
from urllib.parse import urlencode

from fastapi import HTTPException, Response
from sqlalchemy import select

from app.connectors.services import freshness, software_catalogue as catalogue
from app.models import BusinessApplication, Company, SoftwareDecision, Supplier, User
from app.platform.services import access, audit, csvio, entitlements, permissions
from app.register.services import evidence_lists as lists, saas_catalogue as cloud
from app.register.services import software_corrections, software_links, software_query as query, supplier_directory, supplier_policy as policy
from app.reporting.services import coverage_dates
from app.templating import render

PRODUCT_LABELS = {"title": "Product", "publisher": "Publisher", "decision": "Decision", "flags": "Flags",
                  "people": "People", "devices": "Devices", "review": "Review",
                  "observations": "Observations", "sources": "Reporting sources", "usage": "Measured use",
                  "freshness": "Freshness"}
DEFAULT_COLUMNS = ("title", "decision", "flags", "people", "devices", "review")
DEVICE_LABELS = {"device": "Device", "source": "Reporting source", "version": "Version", "observed": "Observed",
                 "imported": "Imported", "freshness": "Freshness"}


def product_labels(delivery):
    if delivery == "saas":
        return {**PRODUCT_LABELS, "publisher": "Operator", "devices": "Linked assets"}
    return PRODUCT_LABELS


FIELDS = {"expr", "columns", "company_id", "context", "delivery", "tab", "q", "publisher", "version", "unknown_version",
          "source", "decision", "kind", "device", "freshness", "new", "asset_id", "comparison_at", "product",
          "page", "limit", "device_page", "search", "from_report", *cloud.EXTRA}


def decisions_for(db, scope):
    """The company's recorded decisions by product, in one query."""
    return {d.product: d for d in db.scalars(select(SoftwareDecision).where(SoftwareDecision.company_id == scope.company))}


def decision_of(product, recorded):
    """The decision badge: the company's recorded decision first, else the supplier policy outcome."""
    d = recorded.get(product.key)
    if d is not None:
        if d.needs_review:
            return "Needs review", "warn"
        return ("Approved", "ok") if d.decision == "approved" else ("Not approved", "bad")
    outcome = product.outcome
    if outcome == "review" and product.explanation == policy.NO_DECISION:
        # Nobody has decided yet: a quiet badge, kept apart from a decision sent back for review (#628).
        return "No decision", "muted"
    return (policy.OUTCOMES[outcome], "bad" if outcome == "denied" else "warn" if outcome == "review" else "ok")


def review_of(recorded, today):
    """The next review as (words, tone, iso date), or None when no date is set."""
    if recorded is None or recorded.next_review is None:
        return None
    days = (recorded.next_review - today).days
    if days < 0:
        return f"Overdue {-days}d", "warn", recorded.next_review.isoformat()
    if days == 0:
        return "Due today", "info", recorded.next_review.isoformat()
    if days <= 30:
        return f"Due in {days}d", "info", recorded.next_review.isoformat()
    return f"{recorded.next_review.day} {recorded.next_review:%b %Y}", "", recorded.next_review.isoformat()


def flags_of(product, recorded, saas=False):
    """Small info badges, only for facts the company has recorded or the SaaS evidence reports.

    Kept short (14 Dec 2026): "PII" when it handles personal data, "AI" when it has an AI feature or is an AI
    service. The product page spells both out."""
    flags = []
    if recorded is not None and recorded.personal_data == "yes":
        flags.append("PII")
    ai = recorded is not None and recorded.ai_use in ("feature", "service")
    if saas and not ai:
        ai = any(getattr(r, "detail", None) is not None and r.detail.ai in ("feature", "service") for r in product.rows)
    if ai:
        flags.append("AI")
    return flags


def product_context(params):
    for key in ("context", "delivery", "company_id"):
        if hasattr(params, "getlist") and len(params.getlist(key)) > 1:
            raise HTTPException(400, "Use one value per software filter.")
    context, delivery = params.get("context", "internal"), params.get("delivery", "installed")
    if context not in policy.CONTEXTS or delivery not in ("installed", "saas"):
        raise HTTPException(400, "Choose a supported use context and delivery type.")
    return {"context": context, "delivery": delivery}


def selection(request, db, user, *, report=False, detail=None, application_params=None, compact=False, memo=None):
    token = getattr(request.state, "api_token", None)
    if token is not None and token.service_account_id is not None:
        raise HTTPException(403, "A verified company and permitted tags are required.")
    values = request.query_params if application_params is None else application_params
    if getattr(request, "scope", {}).get("path") in ("/software", "/reports/software"):
        values = lists.resolve(db, user, "software_report" if report else "software", values)
    if detail and getattr(request, "scope", {}).get("path", "").startswith("/software/"):
        values = lists.resolve(db, user, "software_devices", values)
    if detail and "device_view" in values:
        if (values.getlist("device_view") != ["1"] or "search" in values
                or any(len(values.getlist(k)) > 1 for k in values)):
            raise HTTPException(400, "Choose a single device view.")
        from starlette.datastructures import QueryParams
        values = QueryParams({("search" if k == "q" else "q" if k == "product_q" else k): v
                              for k, v in values.items() if k != "device_view"})
    if set(values) - FIELDS or any(len(values.getlist(k)) != 1 for k in values):
        raise HTTPException(400, "Use one value per supported software filter.")
    if any(k in values and not values[k].strip() for k in ("expr", "columns")):
        raise HTTPException(400, "Supply a filter or selection of columns.")
    params = {k: v for k, v in values.items() if v}
    if params.get("from_report") not in (None, "1") or ("search" in params and not detail):
        raise HTTPException(400, "Choose compatible software filters.")
    if "asset_id" in params:
        supplier_directory._positive_id(params["asset_id"])
    scope = query.reader(db, user, params)
    context = product_context(params)["context"]
    now = coverage_dates.comparison_at(request)
    params.update(company_id=str(scope.company), context=context, comparison_at=coverage_dates.stamp(now))
    if report:
        params.update(tab="discovered", from_report="1")
    if detail and params.get("product", detail) != detail:
        raise HTTPException(400, "Choose one product.")
    return selected_products(db, user, scope, params, now, detail=detail, report=report, compact=compact, memo=memo)


def selected_products(db, user, scope, params, now, *, detail=None, report=False, compact=False, memo=None):
    """``compact`` is for lists and counts. A filter on particular assets still reads each installation."""
    compact = compact and not detail and not {"expr", "asset_id", "device"} & set(params)
    target = detail or params.get("product")
    items = cloud.products(db, scope, params, people=permissions.can(db, user, "people"), now=now,
                           compact=compact, memo=memo, only=target or None)
    selected = lists.matching(db, user, scope.company, params)
    if selected is not None:
        items = [replace(p, rows=rows) for p in items if (rows := [r for r in p.rows if r.asset_id in selected])]
    if target:
        items = [p for p in items if p.key == target]
    visible, omitted = query.filtered(items, params, report=report or params.get("from_report") == "1")
    if detail and not visible:
        raise HTTPException(404, "Product not found in this view.")
    return scope, params, visible, omitted


def source_evidence(product):
    """Keep the observation and import from the same latest permitted record for each source."""
    latest = {}
    for row in product.rows:
        previous = latest.get(row.source)
        if previous is None or (row.imported, row.asset_id) > (previous.imported, previous.asset_id):
            latest[row.source] = row
    return [dict(source=r.source, observed_at=coverage_dates.stamp(r.observed) if r.observed else None,
                 imported_at=coverage_dates.stamp(r.imported) if r.imported else None, state=r.state,
                 date_conflict=bool(r.observed and r.imported and r.observed > r.imported))
            for _, r in sorted(latest.items())]


def summary(product, params, recorded=None):
    """Product-grain read shared by reports, the existing v1 page and assistant answers."""
    filters = {k: v for k, v in params.items() if k not in {"page", "limit", "device_page", "product", "columns"}}
    return dict(company_id=int(params["company_id"]), product=product.key, title=product.title,
                publisher=product.publisher, kind=product.kind, context=params["context"],
                delivery=params.get("delivery", "installed"), decision=product.outcome,
                devices=len(product.devices), observations=product.observations, sources=product.sources,
                people=product.people, flags=flags_of(product, (recorded or {}).get(product.key)),
                review=(review_of((recorded or {}).get(product.key), date.today()) or ("", "", ""))[2],
                new_since_approval=product.new, comparison_at=params["comparison_at"],
                source_evidence=source_evidence(product),
                freshness=sorted({r.state for r in product.rows}), usage=cloud.panel(product).usage.status,
                internal_url=f"/software/{product.key}?" + urlencode(sorted(filters.items())))


def api_columns(params, *, devices=False):
    if "columns" not in params:
        return None
    labels = DEVICE_LABELS if devices else product_labels(params.get("delivery"))
    chosen = list(dict.fromkeys(params["columns"].split(",")))
    if any(k not in labels for k in chosen):
        raise HTTPException(400, "Choose columns from this view.")
    return chosen


def device_rows(product, search=""):
    result = defaultdict(list)
    for row in product.rows:
        if search.casefold() in f"{row.tag} {row.hostname}".casefold():
            result[row.asset_id].append(row)
    return [(key, sorted(rows, key=lambda r: (r.source.casefold(), r.version or "", r.imported)))
            for key, rows in sorted(result.items(), key=lambda pair: (pair[1][0].tag.casefold(), pair[0]))]


def download(db, user, scope, params, items, report):
    filters = urlencode({k: v for k, v in params.items() if k not in {"page", "device_page", "limit"}})
    if "columns" in params:
        api_columns(params)
        model = lists.model(db, user, "software_report" if report else "software", "/software", params,
                            product_labels(params.get("delivery")), len(items), required=("title",))
        fields = model["selected"]
        recorded = decisions_for(db, scope)
        def visible():
            for p in items:
                row = summary(p, params, recorded)
                yield [", ".join(row[k]) if isinstance(row[k], list) else row[k] for k in fields]
        text = csvio.to_csv(fields, visible())
        audit.record(db, user.email, "export", "software", None,
                     f"Visible software columns for company {scope.company} · {len(items)} products")
        db.commit()
        return Response(text, media_type="text/csv", headers={
            "Content-Disposition": 'attachment; filename="software-columns.csv"', "X-Software-Filters": filters})
    header = ["product", "title", "publisher", "kind", "decision", "devices", "observations", "asset_id",
              "tag", "hostname", "source", "version", "observed_at", "imported_at", "freshness", "filters",
              *("evidence_" + name for name in cloud.COLUMNS)]
    def rows():
        for p in items:
            common = [p.key, p.title, p.publisher, query.KINDS[p.kind], policy.OUTCOMES[p.outcome],
                      len(p.devices), len(p.rows)]
            if not p.rows:
                yield common + [""] * 8 + [filters] + [""] * len(cloud.COLUMNS)
            for r in p.rows:
                yield common + [r.asset_id, r.tag, r.hostname, r.source, r.version or "",
                                coverage_dates.stamp(r.observed), coverage_dates.stamp(r.imported),
                                freshness.LABELS[r.state], filters] + cloud.export_fields(r)
    text = csvio.to_csv(header, rows())
    name = "unapproved-software" if report else "software"
    audit.record(db, user.email, "export", "software", None,
                 f"Generated {name} CSV for company {scope.company} · {len(items)} products · "
                 f"{sum(len(p.rows) for p in items)} observations")
    db.commit()
    return Response(text, media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{name}.csv"', "X-Software-Filters": filters})


PRESET_VIEWS = (("Applications only", {"kind": "application"}),
                ("Needs review", {"tab": "discovered", "decision": "review"}),
                ("Not approved", {"tab": "discovered", "decision": "denied"}))


def area_tabs(db, user, scope, params, request, delivery, memo):
    """One tab row for the software area: Approved, Discovered, Installed and SaaS and AI, with counts where cheap."""
    now = coverage_dates.comparison_at(request)
    keep = {k: params[k] for k in ("company_id", "context", "comparison_at")}

    def count(**extra):
        return len(selected_products(db, user, scope, {**keep, **extra}, now, compact=True, memo=memo)[2])

    def href(**extra):
        return "/software?" + urlencode({**keep, **extra})

    if delivery == "saas":
        current = "saas"
    elif params.get("tab") == "approved":
        current = "approved"
    elif "delivery" in params:
        current = "installed"
    else:
        current = "discovered"
    discovered = count(tab="discovered")  # also the Installed count: installed delivery, discovered tab
    return [dict(label="Approved", href=href(tab="approved"), count=count(tab="approved"), current=current == "approved"),
            dict(label="Discovered", href=href(tab="discovered"), count=discovered, current=current == "discovered"),
            dict(label="Installed", href=href(delivery="installed"), count=discovered, current=current == "installed"),
            dict(label="SaaS and AI", href=href(delivery="saas"), count=count(delivery="saas"), current=current == "saas")]


def page(request, db, user, *, report=False, csv=False, detail=None, decision_errors=None, decision_values=None,
         application_error=None, application_params=None, correction=None):
    memo = {}
    scope, params, items, omitted = selection(request, db, user, report=report, detail=detail,
                                              application_params=application_params, compact=not csv, memo=memo)
    if csv:
        return download(db, user, scope, params, items, report)
    report = report or params.get("from_report") == "1"
    base = "/reports/software" if report else "/software"
    def url(path=base, **changes):
        args = {k: v for k, v in {**params, "page": None, "device_page": None, "search": None,
                                  **changes}.items() if v}
        return path + "?" + urlencode(args)

    delivery = params.get("delivery", "installed")

    def impact(product, row=None):
        args = dict(company_id=scope.company, direction="downstream", context=params["context"], delivery=delivery,
                    comparison_at=params["comparison_at"])
        if params.get("expr"):
            args.update(expr=params["expr"])
        if delivery == "saas":
            p = items[0]
            info = p.rows[0].detail
            args.update(product=product)
            if info.tenant_id:
                args.update(tenant_id=info.tenant_id)
            if info.workspace_id:
                args.update(workspace_id=info.workspace_id)
            return f"/explore/supplier/{p.supplier_id}?" + urlencode(args)
        if row:
            args.update({"version": row.version} if row.version else {"unknown_version": 1})
        elif params.get("version") or params.get("unknown_version"):
            args.update({k: params[k] for k in ("version", "unknown_version") if k in params})
        return f"/explore/product/{product}?" + urlencode(args)

    companies = ([db.get(Company, scope.company)] if not supplier_directory._can_switch(user, scope.unrestricted)
                 else db.scalars(select(Company).order_by(Company.name_key)).all())
    recorded = decisions_for(db, scope)
    today = coverage_dates.comparison_at(request).date()
    can_decide = (
        not report
        and scope.unrestricted
        and permissions.can(db, user, "suppliers", "edit")
        and permissions.can(db, user, "assets", "edit")
        and access.current(db) is None
    )
    view = dict(nav="software_report" if report else "area_software", section_tabs=[], scope=scope, report=report,
                recorded=recorded, can_decide=can_decide, today=today,
                decision_of=lambda p: decision_of(p, recorded), review_of=lambda p: review_of(recorded.get(p.key), today),
                flags_of=lambda p: flags_of(p, recorded.get(p.key), delivery == "saas"),
                params=params, base=base, url=url, policy=policy, kinds=query.KINDS, states=freshness.LABELS,
                companies=companies, impact=impact, delivery=delivery, cloud=cloud,
                manage_evidence=(
                    scope.unrestricted
                    and user.role == "admin"
                    and permissions.can(db, user, "suppliers", "edit")
                    and request.app.state.extensions.has("ee.intelligence")
                    and entitlements.active_can_read(entitlements.INTELLIGENCE)
                ))
    index = supplier_directory._positive_id(params.get("device_page" if detail else "page", "1"))
    size = 100 if detail else 50
    start = (index - 1) * size
    if detail:
        p, = items
        devices = device_rows(p, params.get("search", ""))
        rec = recorded.get(p.key)
        can_link = (
            scope.unrestricted
            and permissions.can(db, user, "assets", "edit")
            and p.kind != "unknown"
            and (bool(p.rows) or (rec is not None and rec.pre_install))
        )
        ids = software_links.reviewed_apps(db, scope, [p.key]).get(p.key, set())
        apps = db.scalars(select(BusinessApplication).where(
            BusinessApplication.company_id == scope.company,
            True if (can_link or can_decide) else BusinessApplication.id.in_(ids)).order_by(BusinessApplication.name_key)).all()
        active_owner_apps = (
            db.scalars(
                select(BusinessApplication)
                .join(User, User.id == BusinessApplication.owner_id)
                .where(
                    BusinessApplication.company_id == scope.company,
                    User.company_id == scope.company,
                    User.is_active.is_(True),
                )
                .order_by(BusinessApplication.name_key)
            ).all()
            if can_decide
            else []
        )
        suppliers = (
            db.scalars(select(Supplier).order_by(Supplier.name)).all()
            if can_decide
            else []
        )
        owners = db.scalars(select(User).where(User.company_id == scope.company, User.is_active.is_(True))
                            .order_by(User.display_name)).all() if can_link and permissions.can(db, user, "people") else []
        labels = {**DEVICE_LABELS, "version": "Evidence" if delivery == "saas" else "Version"}
        labels["darktrace_last_seen"] = "Last seen by Darktrace"
        controls = lists.model(db, user, "software_devices", "/software/" + p.key,
                               {**{k: v for k, v in params.items() if k not in {"q", "search", "device_page"}},
                                "device_view": "1", "product_q": params.get("q", ""), "q": params.get("search", "")},
                               labels, len(devices), required=("device",), defaults=list(DEVICE_LABELS))
        dates = {}
        if controls and "darktrace_last_seen" in controls["selected"]:
            from app.register.services import link_evidence
            dates = link_evidence.source_dates(db, scope)
        history_rows = catalogue.decision_history(db, scope.company, rec.id) if rec is not None else []
        values = decision_values or dict(
            decision=rec.decision if rec else "approved",
            next_review=(rec.next_review.isoformat() if rec and rec.next_review else ""
                         if rec else (today + timedelta(days=365)).isoformat()),
            personal_data=(rec.personal_data or "") if rec else "", ai_use=(rec.ai_use or "") if rec else "",
            notes=(rec.notes or "") if rec else "",
            conditions=(rec.conditions or "") if rec else "",
            service_desk_ref=(rec.service_desk_ref or "") if rec else "",
            service_desk_url=(rec.service_desk_url or "") if rec else "",
            business_app_id=str(rec.business_app_id) if rec and rec.business_app_id else "",
            supplier_id=str(rec.supplier_id) if rec and rec.supplier_id else "",
        )
        correctable = can_decide and delivery == "installed" and p.kind != "unknown" and bool(p.rows)
        corrections = software_corrections.current(db, scope, p.key) if correctable else []
        return render(request, "software_product.html",
                      status_code=application_error.status_code if application_error else (
                          422 if decision_errors or (correction and correction.get("errors")) else 200),
                      correctable=correctable, corrections=corrections, correction=correction or {},
                      application_error=application_error.detail if application_error else None,
                      decision_errors=decision_errors or [], decision_values=values, decision=rec,
                      decision_history=history_rows, suppliers=suppliers, active_owner_apps=active_owner_apps,
                      decision_open=can_decide and delivery == "installed" and p.kind != "unknown",
                      **view, product=p, devices=devices[start:start+size],
                      controls=controls, labels=labels, dates=dates,
                      total=len(devices), index=index, more=start+size < len(devices), can_link=can_link,
                      apps=apps, linked=ids, owners=owners, path="/software/" + p.key,
                      activity=cloud.panel(p), profile=supplier_directory.profile_url(p.profile, scope.company, params["context"], delivery)
                      if p.profile and p.rows else None)
    labels = {"source": "Source", "version": "Version", "device": "Device", "decision": "Decision",
              "freshness": "Freshness", "new": "New since approval", "unknown_version": "Missing version",
              "asset_id": "Device ID", "publisher": "Operator" if delivery == "saas" else "Publisher", "product": "Product key",
              "kind": "Kind", "evidence_kind": "Evidence", "ai": "AI", "purpose": "Reported use",
              "tenant_id": "Tenant", "workspace_id": "Workspace"}
    choices = {"decision": policy.OUTCOMES, "freshness": freshness.LABELS, "kind": query.KINDS,
               "new": {"1": "Yes"}, "unknown_version": {"1": "Yes"}, "evidence_kind": cloud.EVIDENCE,
               "ai": cloud.AI, "purpose": cloud.PURPOSES}
    chips = [dict(label=labels[k], value=choices.get(k, {}).get(v, v), remove_href=url(**{k: None}))
             for k, v in params.items() if k in labels]
    hidden = [(k, v) for k, v in params.items() if k in {"asset_id", "kind", "product", "comparison_at", "tab", "delivery", "expr", "columns"}]
    labels = product_labels(delivery)
    controls = lists.model(db, user, "software_report" if report else "software", base, params, labels,
                           len(items), required=("title",),
                           defaults=[k for k in labels if k in DEFAULT_COLUMNS],
                           full_export_url=url(base + ".csv", columns=None))
    if controls:
        controls["visible_export_url"] = url(base + ".csv", columns=",".join(controls["selected"]))
        # The first-view shortcuts live in the ribbon's view picker, ahead of the person's own saved views.
        controls["views"] = [dict(label=label, href=url(**changes), shared=False, current=False)
                             for label, changes in PRESET_VIEWS] + list(controls.get("views") or [])
    return render(request, "software_list.html", **view, rows=items[start:start+size], total=len(items),
                  area_tabs=None if report else area_tabs(db, user, scope, params, request, delivery, memo),
                  controls=controls, labels=labels,
                  company=db.get(Company, scope.company), hidden=hidden, chips=chips,
                  omitted=omitted, installations=sum(len(p.devices) for p in items),
                  observations=sum(p.observations for p in items), refused=sum(p.outcome == "denied" for p in items),
                  index=index, more=start+size < len(items), tab=params.get("tab", "discovered"))


def report(request, db, user, *, csv):
    scope = query.reader(db, user, request.query_params)
    if "delivery" not in request.query_params and not query.has_feed(db, scope):
        if scope.company != user.company_id:
            raise HTTPException(400, "Choose your own company for legacy software summaries.")
        return None
    return page(request, db, user, report=True, csv=csv)
