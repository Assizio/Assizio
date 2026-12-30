"""Jinja environment and display helpers shared by all routes."""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates
from jinja2 import BytecodeCache

from app import __version__, constants, hosting
from app.data_display import register_data_displays
from app.help_text import FIELD_HELP
from app.models import today_utc
from app.platform.services.help_sections import sections as help_sections

TEMPLATE_DIR = Path(__file__).parent / "templates"  # the shared base, macros and partials


def template_dirs() -> list[Path]:
    """Where Jinja looks for a template, in order: the shared directory first, then each domain package's own
    ``templates`` directory (issue #415), then any loaded extension template directories. Template names do not
    include the directory, so tests/test_domain_layout.py keeps every name in one directory."""
    from app.platform import extensions

    return [
        TEMPLATE_DIR,
        *sorted(p for p in Path(__file__).parent.glob("*/templates") if p.is_dir()),
        *extensions.load().template_dirs(),
    ]




class _NoSession:
    """Stands in for a missing database session when working out whether the reader is limited."""

    info: dict = {}


_NO_SESSION = _NoSession()
def days_until(value: date | datetime | None, today: date | None = None) -> int | None:
    """Whole days from today to `value` (negative when in the past); None if no date."""
    if value is None:
        return None
    if isinstance(value, datetime):
        value = value.date()
    return (value - (today or today_utc())).days


def expiry_badge(value: date | None, warn_days: int = constants.WARNING_DAYS, today: date | None = None) -> dict:
    """Return {"tone", "text"} for a date that expires: bad if past, warn if within warn_days, ok otherwise."""
    d = days_until(value, today)
    if d is None:
        return {"tone": "muted", "text": "Not set"}
    if d < 0:
        return {"tone": "warn", "text": f"Expired {-d} day{'s' if d != -1 else ''} ago"}
    if d == 0:
        return {"tone": "warn", "text": "Expires today"}
    if d <= warn_days:
        return {"tone": "warn", "text": f"{d} day{'s' if d != 1 else ''} left"}
    return {"tone": "ok", "text": f"{d} days left"}


def review_badge(value: date | None, today: date | None = None) -> dict:
    """Calm urgency badge for review dates (#702, DDR-028): bad if overdue, warn within 30 days, info for 31-90 days,
    and quiet plain text beyond 90 days (no green pill)."""
    d = days_until(value, today)
    if d is None:
        return {"tone": "muted", "text": "Not set", "quiet": True}
    if d < 0:
        return {"tone": "bad", "text": f"Overdue {-d} day{'s' if d != -1 else ''}", "quiet": False}
    if d == 0:
        return {"tone": "warn", "text": "Due today", "quiet": False}
    if d <= 30:
        return {"tone": "warn", "text": f"{d} day{'s' if d != 1 else ''} left", "quiet": False}
    if d <= 90:
        return {"tone": "info", "text": f"{d} days left", "quiet": False}
    return {"tone": "", "text": f"{d} days left", "quiet": True}


def countdown_badge(value: date | None, *, kind: str = "expiry", today: date | None = None) -> dict[str, str]:
    """Return {"tone", "text"} for contract, renewal and supplier review countdowns (#702).

    Calm urgency scale:
    - Past due (< 0 days): ``bad`` (danger red badge)
    - Due soon (0..30 days): ``warn`` (amber badge)
    - 31..90 days: ``info`` (subtle neutral/info indicator)
    - > 90 days: ``quiet`` (muted plain text, no pill)
    - Unset: ``quiet`` ("Not set")
    """
    d = days_until(value, today)
    if d is None:
        return {"tone": "quiet", "text": "Not set"}
    if d < 0:
        days = -d
        unit = "day" if days == 1 else "days"
        if kind == "notice":
            text = f"Missed {days:,} {unit} ago"
        elif kind == "review":
            text = f"{days:,} {unit} overdue"
        else:
            text = f"Expired {days:,} {unit} ago"
        return {"tone": "bad", "text": text}
    if d == 0:
        text = "Expires today" if kind == "expiry" else "Due today"
        return {"tone": "warn", "text": text}
    unit = "day" if d == 1 else "days"
    text = f"{d:,} {unit} left"
    if d <= 30:
        return {"tone": "warn", "text": text}
    if d <= 90:
        return {"tone": "info", "text": text}
    return {"tone": "quiet", "text": text}


def fmt_date(value: date | datetime | None) -> str:
    """UK style, 18 Nov 2026. Empty string when unset."""
    if value is None:
        return ""
    return value.strftime("%d %b %Y").lstrip("0")


def fmt_datetime(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.strftime("%d %b %Y %H:%M UTC").lstrip("0")


def _this_year(value) -> bool:
    from datetime import timezone
    return value.year == datetime.now(timezone.utc).year


def fmt_date_dense(value: date | datetime | None) -> str:
    """DDR-020: a dense table drops the year from this year's dates, 13 Dec; other years keep it, 18 Nov 2025."""
    if value is None:
        return ""
    return value.strftime("%d %b").lstrip("0") if _this_year(value) else fmt_date(value)


def fmt_datetime_dense(value: datetime | None) -> str:
    """DDR-020: as fmt_date_dense, with the time: 13 Dec 16:45 UTC."""
    if value is None:
        return ""
    return value.strftime("%d %b %H:%M UTC").lstrip("0") if _this_year(value) else fmt_datetime(value)


def fmt_money(value: Decimal | float | None, currency: str = "GBP") -> str:
    """Amount with the sign before the symbol: a debt reads '-£100.00', not '£-100.00'."""
    if value is None:
        return ""
    symbol = {"GBP": "£", "USD": "$", "EUR": "€"}.get(currency, currency + " ")
    sign = "-" if value < 0 else ""
    return f"{sign}{symbol}{abs(value):,.2f}"


def _field_label(category: str, field: str, default: str) -> str:
    """Template helper: the label for a field on a given category (some categories rename fields)."""
    return constants.CATEGORY_FIELD_LABELS.get(category, {}).get(field, default)


def _hidden_fields(category: str) -> tuple[str, ...]:
    """Template helper: asset fields that do not apply to a category."""
    return constants.CATEGORY_HIDDEN_FIELDS.get(category, ())


class _MemoryBytecodeCache(BytecodeCache):
    """Compiled templates shared by every app built in this process (a test run builds one per test).

    Jinja checks each entry against the template source's checksum, so an edited template is compiled again.
    """

    def __init__(self) -> None:
        self._store: dict[str, bytes] = {}

    def load_bytecode(self, bucket) -> None:
        data = self._store.get(bucket.key)
        if data is not None:
            bucket.bytecode_from_string(data)

    def dump_bytecode(self, bucket) -> None:
        self._store[bucket.key] = bucket.bytecode_to_string()


STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_HASHES: dict[tuple[str, int, int], str] = {}


def _resolve_static_file(path: str) -> Path:
    file = STATIC_DIR / path
    if file.is_file():
        return file
    head, sep, rest = path.partition("/")
    if sep and head and rest:
        from app.platform import extensions

        for mount_name, directory in extensions.load().static_dirs():
            if mount_name == head:
                base = directory.resolve()
                candidate = (base / rest).resolve()
                if candidate.is_relative_to(base) and candidate.is_file():
                    return candidate
    return file


def static_url(path: str) -> str:
    """The address of a stylesheet or script under /static/ with a hash of its content (#311, 3.0.1). The hash
    changes whenever the file does, so the long cache main.py sets on versioned addresses never shows a page with an
    older file after an upgrade. Templates call it with a literal path: {{ static_url('js/app.js') }}."""
    file = _resolve_static_file(path)
    try:
        info = file.stat()
    except OSError:
        return f"/static/{path}"
    key = (path, info.st_mtime_ns, info.st_size)
    digest = _STATIC_HASHES.get(key)
    if digest is None:
        digest = hashlib.sha256(file.read_bytes()).hexdigest()[:12]
        _STATIC_HASHES[key] = digest
    return f"/static/{path}?v={digest}"


_BYTECODE_CACHE = _MemoryBytecodeCache()


def build_templates(app_name: str) -> Jinja2Templates:
    from app.register.services.entra_states import STATE_LABELS as ENTRA_STATE_LABELS  # 2.13.0; imported here to keep start-up order
    from app.register.services.list_view import chips as list_chips, list_url  # 2.25.0: the lists' filter bar links

    templates = Jinja2Templates(directory=[str(p) for p in template_dirs()])
    env = templates.env
    env.autoescape = True
    env.bytecode_cache = _BYTECODE_CACHE
    register_data_displays(env)
    env.globals.update(
        app_name=app_name,
        static_url=static_url,  # 3.0.1 (#311)
        CATEGORIES=constants.CATEGORIES,
        LIFECYCLE_STAGES=constants.LIFECYCLE_STAGES,
        RATING_LABELS=constants.RATING_LABELS,
        LINK_RELATIONS=constants.LINK_RELATIONS,
        CONTRACT_KINDS=constants.CONTRACT_KINDS,
        RENEWAL_STATUSES=constants.RENEWAL_STATUSES,
        APP_STATUSES=constants.APP_STATUSES,  # 3.10.0 (#520 Slice 1C): business applications
        APP_HOSTING_TYPES=constants.APP_HOSTING_TYPES,
        DISPOSAL_METHODS=constants.DISPOSAL_METHODS,
        SANITISATION_LEVELS=constants.SANITISATION_LEVELS,  # 3.13.0 (#204)
        DISPOSAL_EVIDENCE_KINDS=constants.DISPOSAL_EVIDENCE_KINDS,
        ROLES=constants.ROLES,
        ROLE_LABELS=constants.ROLE_LABELS,  # 2.20.0: the access levels as shown on pages
        ROLE_NAMES=constants.ROLE_NAMES,  # 2.20.0: short names, for badges in lists
        WARNING_DAYS=constants.WARNING_DAYS,
        YES_NO_UNKNOWN=constants.YES_NO_UNKNOWN,
        APPLICATION_TYPES=constants.APPLICATION_TYPES,
        CATEGORY_HIDDEN_FIELDS=constants.CATEGORY_HIDDEN_FIELDS,
        CATEGORY_FIELD_LABELS=constants.CATEGORY_FIELD_LABELS,
        CATEGORY_DETAIL_FIELDS=constants.CATEGORY_DETAIL_FIELDS,
        REQUEST_DECISIONS=constants.REQUEST_DECISIONS,
        REVIEW_STAGES=constants.REVIEW_STAGES,
        REVIEW_OUTCOMES=constants.REVIEW_OUTCOMES,
        SUPPLIER_REVIEW_OUTCOMES=constants.SUPPLIER_REVIEW_OUTCOMES,
        OUTBOUND_SCHEDULES=constants.OUTBOUND_SCHEDULES,
        FIELD_HELP=FIELD_HELP,
        ENTRA_STATE_LABELS=ENTRA_STATE_LABELS,
        app_version=__version__,
        field_label=_field_label,
        hidden_fields=_hidden_fields,
        expiry_badge=expiry_badge,
        review_badge=review_badge,
        countdown_badge=countdown_badge,
        days_until=days_until,
        list_url=list_url,
        list_chips=list_chips,
        help_sections=help_sections,  # 2.31.0: "On this page" for the help articles
    )
    from jinja2 import pass_context

    @pass_context
    def _service_panel(*args, **kwargs):
        from app.platform import extensions

        fn = extensions.load().capability("services.panel")
        return fn(*args, **kwargs) if callable(fn) else None

    env.globals["service_panel"] = _service_panel
    from app.platform.services.access_reviews import cell_status, rights_in_words  # DDR-017, and codes as words

    env.globals["review_status"] = cell_status
    env.globals["SERVICE_STATUSES"] = constants.SERVICE_STATUSES
    env.filters["date"] = fmt_date
    env.filters["datetime"] = fmt_datetime
    env.filters["date_dense"] = fmt_date_dense
    env.filters["datetime_dense"] = fmt_datetime_dense
    env.filters["money"] = fmt_money
    env.filters["rights"] = rights_in_words
    env.filters["thousands"] = "{:,}".format  # 2.29.0: counts in the report panels, 1,284 rather than 1284
    return templates


def _category_context(request: Request, context: dict) -> None:
    """Per-request category data from the categories table (1.4.0), under the names templates
    already used for the constants: CATEGORIES, CATEGORY_HIDDEN_FIELDS, CATEGORY_FIELD_LABELS,
    CATEGORY_DETAIL_FIELDS, field_label() and hidden_fields(), plus category_registry.
    If the database cannot be read (an error page during an outage) the built-in constants stay.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from app.register.services.categories import registry

    db = getattr(request.state, "db", None)
    if db is None:
        return
    try:
        reg = registry(db)
    except SQLAlchemyError:
        db.rollback()
        return
    context.setdefault("category_registry", reg)
    context.setdefault("CATEGORIES", reg.categories)
    context.setdefault("CATEGORY_HIDDEN_FIELDS", reg.hidden_fields)
    context.setdefault("CATEGORY_FIELD_LABELS", reg.field_labels)
    context.setdefault("CATEGORY_DETAIL_FIELDS", reg.detail_fields)
    context.setdefault("field_label", reg.field_label)
    context.setdefault("hidden_fields", reg.hidden)


def _palette_help(role: str | None, telemetry_notice: bool = True) -> list[tuple[str, str]]:
    """(slug, title) of the help pages the palette offers: every page, for any level above Staff."""
    if not role or role == "staff":
        return []
    from app.platform.routes.help import PAGES  # imported here: routes.help imports this module

    return [
        (slug, "Backups" if slug == "backups-telemetry" and not telemetry_notice else title)
        for slug, (title, _summary) in PAGES.items()
    ]


def _visible_areas(db, nav_counts: dict) -> list[str] | None:
    """The asset areas with something this reader may see (#272, docs/PEOPLE-AREAS-SPEC.md call 11), from the
    categories the navigation counts statement read; None (every area) when it was not read (error pages, Staff)."""
    present = nav_counts.get("asset_categories")
    if db is None or present is None:
        return None
    from app.register.services import areas

    return areas.areas_holding(present, db)


def _modules_on(db, role: str | None) -> frozenset[str] | None:
    """The optional modules that are on (#520), or None (every one) without a database, signed out or for Staff."""
    if db is None or not role or role == "staff":
        return None
    from sqlalchemy.exc import SQLAlchemyError

    from app.platform.services import modules

    try:
        return modules.enabled_keys(db)
    except SQLAlchemyError:
        db.rollback()
        return None


def _setup_mode_state(nav_counts: dict, user, role: str | None, *, limited: bool, status_code: int):
    """Setup Mode state for built-in Admins (shown as the persistent calm top rail, #697).

    Popped from ``nav.counts()`` so the persistent top rail costs zero extra SQL queries per page.
    """
    enabled = nav_counts.pop("_impl_enabled", None)
    started_at = nav_counts.pop("_impl_started_at", None)
    exited_at = nav_counts.pop("_impl_exited_at", None)
    baselined_at = nav_counts.pop("_impl_baselined_at", None)
    company_name = nav_counts.pop("_impl_company_name", None)
    if user is None or role != "admin" or limited or status_code >= 400 or enabled is None:
        return None
    from app.platform.services import implementation_mode

    return implementation_mode.State(
        company_id=int(user.company_id),
        company_name=str(company_name or ""),
        enabled=bool(enabled),
        started_at=started_at,
        exited_at=exited_at,
        baselined_at=baselined_at,
    )


def render(request: Request, name: str, status_code: int = 200, **context):
    """Render a template with the standard context (user, csrf token, flash message, branding).

    `status_code` sets the HTTP status and is also available to the template.
    `branding` (services.branding.Branding, loaded once per request) is in every context;
    `app_name` is its product name, for templates that predate 1.2.0.
    Error pages (status >= 400) neither pop the flash nor mint a CSRF token: the flash
    survives for the page the user reaches next (e.g. after a redirect to /login), and
    an error page holds no form to protect.
    """
    from app.security import csrf_token
    from app.platform.services import nav, problem_reports as pr_service, telemetry as telemetry_service
    from app.platform.services.branding import for_request
    from app.platform.services.sso import current_policy

    templates = request.app.state.templates
    context["status_code"] = status_code
    branding = context.setdefault("branding", for_request(request))
    context.setdefault("app_name", branding.product_name)  # older templates use app_name in titles
    _category_context(request, context)
    if status_code >= 400:
        token = request.session.get("csrf") or ""
        flash = None  # left in the session for the next normal page; showing it here too would repeat it
    else:
        token = csrf_token(request)
        flash = request.session.pop("flash", None)
    user = getattr(request.state, "user", None)
    role = getattr(user, "role", None)
    # 2.44.0: a person limited by tag is refused the admin pages and the audit log (docs/TAG-ACCESS-SPEC.md, design
    # call 6), so their navigation and palette are an Editor's without the audit log.
    from app.platform.services import access

    db_now = getattr(request.state, "db", None)
    limited = role in ("viewer", "editor", "admin", "custom") and db_now is not None and access.current(
        db_now) is not None
    if limited and role == "admin":
        role = "editor"
    # 2.47.0: a custom role's permissions, read for this request, decide its navigation and the can() helper.
    from app.platform.services import permissions

    grants = permissions.grants_of(db_now, user) if role == "custom" and db_now is not None else None
    nav_key = context.pop("nav", "")
    setup_company_id = user.company_id if (user is not None and role == "admin" and not limited) else None
    nav_counts = (
        nav.counts(getattr(request.state, "db", None), role, company_id=setup_company_id)
        if status_code < 400
        else {}
    )
    from app.platform.services import entitlements as entitlement_service

    entitlement_state = entitlement_service.current(request)
    # 3.10.0 (#520): the optional modules that are on (services/modules), read once per request; None (all on) when
    # the database cannot be read, as on an error page during an outage.
    modules_on = _modules_on(db_now, role)
    setup_mode_state = _setup_mode_state(nav_counts, user, role, limited=limited, status_code=status_code)
    app_settings = getattr(request.app.state, "settings", None)
    problem_reports_on = pr_service.available(app_settings)
    telemetry_notice_on = telemetry_service.notice_available(app_settings)
    nav_groups = nav.for_user(
        role,
        nav_key,
        limited=limited,
        grants=grants,
        areas=_visible_areas(db_now, nav_counts),
        modules=modules_on,
        entitlements=entitlement_state.visible_modules(),
        problem_reports=problem_reports_on,
        telemetry_notice=telemetry_notice_on,
    )
    base = {
        "request": request,
        "user": user,
        "csrf_token": token,
        "flash": flash,
        "nav": nav_key,
        # 2.24.0: the grouped sidebar, its count badges and the settings tabs (app/platform/services/nav.py).
        "nav_groups": nav_groups,
        # 3.0.0: the rail, the contextual panel, the settings list and the path bar (services/nav.shell).
        "shell": nav.shell(
            nav.staff_groups(nav_key, problem_reports=problem_reports_on) if role == "staff" else nav_groups,
            nav_counts, nav.COUNT_TONES) if user else None,
        # 2.47.0: can(area, level) for pages: a custom role's grants, else the built-in rules (permissions.can).
        "can": (lambda area, level="view": (grants.can(area, level) if grants is not None else
                                           permissions.can(None, user, area, level))),
        "access_limited": limited,
        "nav_counts": nav_counts,
        "nav_count_tones": nav.COUNT_TONES,
        "nav_count_labels": nav.COUNT_LABELS,
        "staff_links": nav.staff_links(problem_reports=problem_reports_on),
        # 3.1.0 (Issue 320): an asset area's pages are tabs on the area's page.
        "section_tabs": nav.section_tabs(nav_groups, nav_key),
        # 2.32.0: the command palette's pages (none for Staff or signed out) and the help pages it offers.
        "palette_pages": nav.palette_for_groups(nav_groups),
        # 3.10.0 (#520): module_on("checkouts") hides a module's buttons and entry points while it is off.
        "module_on": lambda key: modules_on is None or key in modules_on,
        # Open-Core entitlements (#957): entitled("intelligence") / entitled("identity").
        "entitlements": entitlement_state,
        "entitled": entitlement_state.can_read,
        # #1006: whether we run this register's server (HOSTED_MODE). Pages say so, and name our support team, only then.
        "hosted": hosting.hosted(),
        "problem_reports_enabled": problem_reports_on,
        "telemetry_notice_enabled": telemetry_notice_on,
        "palette_help": _palette_help(role, telemetry_notice=telemetry_notice_on),
        # 2.2.0: which sign-in methods are on (services/sso.SignInPolicy), for the sign-in page.
        "sign_in_policy": current_policy(request.app),
        # 4.5.0 (#697): Admin Setup / Implementation Mode banner state.
        "setup_mode": setup_mode_state,
    }
    base.update(context)
    return templates.TemplateResponse(request, name, base, status_code=status_code)


def template_names() -> dict[str, Path]:
    """Every template's name (as render() and {% include %} spell it) mapped to its file, over all the template
    directories. The first directory that has a name wins, as for Jinja."""
    found: dict[str, Path] = {}
    for directory in template_dirs():
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                found.setdefault(path.relative_to(directory).as_posix(), path)
    return found


def busy_page(request: Request, message: str, retry_after: int):
    """The existing error page answered 503 with Retry-After: the server is working at its limit, try again shortly
    (#494, PDF renders). It holds no form, so it reads nothing from the session."""
    response = render(request, "error.html", status_code=503, message=message)
    response.headers["Retry-After"] = str(retry_after)
    return response
