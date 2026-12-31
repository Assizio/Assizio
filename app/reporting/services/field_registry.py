"""Unified Core SQL query field registry (Wave 18, Item 13).

Assizio Core (``app/``, Apache 2.0) owns the canonical query types, scalar NULL/blank-string
SQL semantics, all Core register entities, and all 9 custom asset field types. Commercial
packages under ``ee/`` extend this registry declaratively through ``Extension.query_entities``
and ``Extension.query_fields`` — Core never imports ``ee``.

Canonical NULL / blank-string rule (uniform across lists, exports, query builder, and reports):
- For ``string`` and ``enum`` values, ``NULL`` and empty/whitespace-only strings (``btrim(col) = ''``)
  are treated identically as blank by ``is_blank`` / ``is_null`` / ``not_exists`` and
  ``is_not_blank`` / ``is_not_null`` / ``exists``.
- For ``checkbox`` custom fields, unstored JSONB keys evaluate as ``false`` (unticked) rather than ``NULL``.
- Negative comparisons (``neq``, ``not_in``, ``not_contains``) include blank/``NULL`` rows so
  filters like ``status != retired`` or ``owner != Alice`` do not silently hide unassigned records.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Callable

from sqlalchemy import (
    Date,
    Float,
    Integer,
    String,
    and_,
    case,
    cast,
    exists,
    false,
    func,
    literal,
    null,
    or_,
    select,
    union,
    union_all,
)
from sqlalchemy.orm import aliased

from app import constants
from app.models import (
    Asset,
    AssetCheckout,
    AssetTag,
    BusinessApplication,
    BusinessApplicationAsset,
    Company,
    CompanyTenant,
    Contract,
    ContractAsset,
    DeviceSecurity,
    DeviceSoftwarePosture,
    EntityLink,
    Integration,
    LicenceHolder,
    LicenceProduct,
    Location,
    SoftwareObservation,
    SourceRecord,
    Supplier,
    Tag,
    Team,
    TeamMember,
    User,
)
from app.platform import extensions
from app.platform.services import entity_registry
from app.platform.services import signals as governance_signals
from app.register.services import custom_fields, supplier_policy
from app.reporting.services import metrics

VALUE_TYPES = ("string", "enum", "boolean", "integer", "float", "date", "datetime")
OPERATORS = (
    "eq", "neq", "in", "not_in", "gt", "gte", "lt", "lte", "contains", "not_contains",
    "regex", "between", "exists", "not_exists", "older_than", "within", "next",
    "is_null", "is_not_null", "is_blank", "is_not_blank",
)
BLANK_OPS = ("is_null", "not_exists", "is_blank")
NOT_BLANK_OPS = ("is_not_null", "exists", "is_not_blank")
UNARY_OPS = (*BLANK_OPS, *NOT_BLANK_OPS)
AGGREGATIONS = ("count", "sum", "avg", "min", "max", "pct_true")

_ORDERED_OPS = (
    "eq", "neq", "gt", "gte", "lt", "lte", "between",
    "exists", "not_exists", "is_null", "is_not_null", "is_blank", "is_not_blank",
)
_DATE_OPS = (
    "eq", "neq", "gt", "gte", "lt", "lte", "between",
    "older_than", "within", "next",
    "exists", "not_exists", "is_null", "is_not_null", "is_blank", "is_not_blank",
)
TYPE_OPERATORS: dict[str, tuple[str, ...]] = {
    "string": (
        "eq", "neq", "in", "not_in", "contains", "not_contains", "regex",
        "exists", "not_exists", "is_null", "is_not_null", "is_blank", "is_not_blank",
    ),
    "enum": (
        "eq", "neq", "in", "not_in",
        "exists", "not_exists", "is_null", "is_not_null", "is_blank", "is_not_blank",
    ),
    "boolean": ("eq", "neq", "exists", "not_exists", "is_null", "is_not_null", "is_blank", "is_not_blank"),
    "integer": (
        "eq", "neq", "in", "not_in", "gt", "gte", "lt", "lte", "between",
        "exists", "not_exists", "is_null", "is_not_null", "is_blank", "is_not_blank",
    ),
    "float": _ORDERED_OPS,
    "date": _DATE_OPS,
    "datetime": _DATE_OPS,
}
TYPE_AGGREGATIONS: dict[str, tuple[str, ...]] = {
    "string": ("count",),
    "enum": ("count",),
    "boolean": ("pct_true",),
    "integer": ("count", "sum", "avg", "min", "max"),
    "float": ("sum", "avg", "min", "max"),
    "date": ("min", "max"),
    "datetime": ("min", "max"),
}
CRITICALITY_VALUES = ("critical", "high", "medium", "low", "unclassified")
SUPPLIER_DUE_DILIGENCE_SIGNALS = ("dpa_missing",)
COVERAGE_ROLES = ("inventory_source", "security_control", "none")

CUSTOM_PREFIX = "custom."


@dataclass(frozen=True)
class QueryContext:
    """What a run's SQL depends on: the day, the company, the reader's asset clause (tag limit), scope, and db."""

    today: date
    company_id: int | None
    asset_clause: Any
    scope: Any = None
    db: Any = None


@dataclass(frozen=True)
class QueryJoin:
    key: str
    label: str
    parent: str  # "" for the root, else another join's key
    area: str | None  # permissions area needed at view to read through it
    build: Callable[[QueryContext, dict], tuple[Any, list]]  # (ctx, aliases) -> (alias, [(target, onclause), ...])


@dataclass(frozen=True)
class QueryField:
    key: str
    label: str
    value_type: str
    column: Callable[[dict, QueryContext], Any] | None  # None for signal fields or EXISTS-only predicates
    join_path: tuple[str, ...] = ()
    operators: tuple[str, ...] = ()
    groupable: bool = True
    aggregatable: tuple[str, ...] | None = None
    choices: tuple[str, ...] = ()  # the closed list of values of an enum
    restricted: bool = False
    signal: str | None = None
    restricted_area: str | None = None  # the area a restricted field needs at edit, when not its record's own
    predicate: Callable[[dict, QueryContext, str, Any], Any] | None = None  # custom SQL predicate (to-many / JSONB)
    required_area: str | None = None  # extra view area required without a join_path entry
    requires_module: str | None = None  # optional module gate (e.g. "business_services")
    entitlement: str = ""  # optional commercial entitlement gate
    dynamic_source: tuple[str, tuple[str, ...]] | None = None  # (connector_kind, path_segments) for source.<k>.<path>

    @property
    def allowed_operators(self) -> tuple[str, ...]:
        return self.operators or TYPE_OPERATORS[self.value_type]

    @property
    def allowed_aggregations(self) -> tuple[str, ...]:
        return TYPE_AGGREGATIONS[self.value_type] if self.aggregatable is None else self.aggregatable

    @property
    def namespace(self) -> str:
        return self.key.rpartition(".")[0]


@dataclass(frozen=True)
class QueryEntity:
    key: str
    model: type | None
    area: str
    registry_key: str | None
    joins: dict[str, QueryJoin]
    fields: dict[str, QueryField]
    default_columns: tuple[str, ...]
    seed: Callable[[dict], tuple[str, Any]]  # (aliases) -> (Explorer centre type, id column)
    criteria: Callable[[QueryContext, dict], list]  # tenant and tag limit, always applied
    always_join: tuple[str, ...] = ()  # joins every query takes (as inner joins)
    label_override: str = ""
    plural_override: str = ""
    requires_module: str | None = None
    requires_action: str | None = None  # optional custom-role action gate (e.g. "see_reports")
    entitlement: str = ""  # optional commercial entitlement gate
    root_builder: Callable[..., Any] | None = None  # for virtual entities where model is None

    @property
    def label(self) -> str:
        if self.label_override:
            return self.label_override
        assert self.registry_key is not None
        return entity_registry.get(self.registry_key).label

    @property
    def plural(self) -> str:
        if self.plural_override:
            return self.plural_override
        assert self.registry_key is not None
        return entity_registry.get(self.registry_key).plural

    @property
    def namespaces(self) -> frozenset[str]:
        out: set[str] = set()
        for fld in self.fields.values():
            parts = fld.key.split(".")[:-1]
            out.update(".".join(parts[:i]) for i in range(1, len(parts) + 1))
        return frozenset(out)

    def join_chain(self, key: str) -> list[QueryJoin]:
        """The joins from the root to ``key``, root first."""
        chain = []
        while key:
            join = self.joins[key]
            chain.append(join)
            key = join.parent
        return chain[::-1]


@dataclass(frozen=True)
class QueryFieldContribution:
    """Fields, joins, or dynamic resolvers contributed by an extension to an existing entity."""

    entity: str
    joins: dict[str, QueryJoin] = field(default_factory=dict)
    fields: dict[str, QueryField] = field(default_factory=dict)
    dynamic_resolver: Callable[[QueryEntity, str], QueryField | None] | None = None


# ------------------------------------------------------------------ canonical SQL & blank helpers
def is_blank_expr(col, value_type: str = "string"):
    """Canonical blank test shared by query engine, register lists, exports, and reports.

    For ``string`` and ``enum`` values, ``NULL`` and empty/whitespace-only strings are both blank.
    For typed scalar columns (integer, float, date, datetime, boolean), ``NULL`` is blank.
    """
    if value_type in ("string", "enum", "text", "choice"):
        return or_(col.is_(None), func.btrim(cast(col, String), " \t\r\n") == "")
    return col.is_(None)


def apply_scalar_op(col, op: str, value: Any, ctx: QueryContext, value_type: str = "string"):
    """Canonical scalar SQL comparison shared across direct columns and EXISTS semi-joins.

    Negative comparisons (``neq``, ``not_in``, ``not_contains``) consistently include blank/``NULL``
    rows so unassigned or empty records are not silently dropped.
    """
    blank = is_blank_expr(col, value_type)
    if op in BLANK_OPS:
        return blank
    if op in NOT_BLANK_OPS:
        return ~blank
    if op == "eq":
        return col == value
    if op == "neq":
        if value_type == "boolean":
            return col.is_distinct_from(value)
        return or_(blank, col != value)
    if op == "in":
        return col.in_(list(value))
    if op == "not_in":
        return or_(blank, ~col.in_(list(value)))
    if op == "gt":
        return col > value
    if op == "gte":
        return col >= value
    if op == "lt":
        return col < value
    if op == "lte":
        return col <= value
    if op == "between":
        low, high = value
        return and_(col >= low, col <= high)
    if op == "contains":
        return func.lower(col).contains(str(value).lower(), autoescape=True)
    if op == "not_contains":
        return or_(blank, ~func.lower(col).contains(str(value).lower(), autoescape=True))
    if op == "regex":
        return col.op("~*")(value)
    is_dt = value_type == "datetime"
    if op == "older_than":
        cutoff_d = ctx.today - timedelta(days=int(value))
        cutoff = datetime.combine(cutoff_d, datetime.min.time()) if is_dt else cutoff_d
        return col < cutoff
    if op == "within":
        start_d = ctx.today - timedelta(days=int(value))
        if is_dt:
            start = datetime.combine(start_d, datetime.min.time())
            end_excl = datetime.combine(ctx.today + timedelta(days=1), datetime.min.time())
            return and_(col >= start, col < end_excl)
        return and_(col >= start_d, col <= ctx.today)
    if op == "next":
        end_d = ctx.today + timedelta(days=int(value))
        if is_dt:
            start = datetime.combine(ctx.today, datetime.min.time())
            end_excl = datetime.combine(end_d + timedelta(days=1), datetime.min.time())
            return and_(col >= start, col < end_excl)
        return and_(col >= ctx.today, col <= end_d)
    raise ValueError(f"Unsupported operator: {op}")


# ------------------------------------------------------------------ shared SQL builders
def crit_expr(col):
    return case({k: v.lower() for k, v in constants.RATING_LABELS.items()}, value=col, else_="unclassified")


def blank_expr(col):
    return func.coalesce(func.btrim(col), "") == ""


def days_until_expr(col, ctx: QueryContext):
    return cast(col - cast(literal(ctx.today), Date), Integer)


def company_clauses(col, ctx: QueryContext) -> list:
    return [] if ctx.company_id is None else [col == ctx.company_id]


def active_asset_expr():
    return metrics.active_clause()


def coverage_role_expr(col):
    from app.connectors import registry

    mapping = {kind: registry.capabilities(kind).coverage_role or "none" for kind in constants.CONNECTOR_KINDS}
    mapping["register"] = "inventory_source"
    return case(mapping, value=col, else_="none")


def same_company_source_record(sr, company_col):
    """Match SourceRecords belonging to the asset's company (guards moved assets)."""
    integ = aliased(Integration)
    linked = (
        select(integ.id)
        .where(
            integ.id == sr.integration_id,
            integ.kind == sr.source,
            integ.company_id == company_col,
        )
        .correlate(sr, Asset)
    )
    return or_(sr.integration_id.is_(None), exists(linked))


def to_one(model, fk: Callable[[dict], Any], pk: str = "id"):
    """Outer join onto an alias of ``model`` whose primary key equals ``fk(A)``."""
    def build(ctx: QueryContext, A: dict):
        alias = aliased(model)
        target_pk = alias.id if pk == "id" else alias.name_key
        return alias, [(alias, target_pk == fk(A))]
    return build


def to_company_user(fk: Callable[[dict], Any]):
    """Outer join to ``User`` scoped to the query's company."""
    def build(ctx: QueryContext, A: dict):
        alias = aliased(User)
        return alias, [(alias, and_(alias.id == fk(A), *company_clauses(alias.company_id, ctx)))]
    return build


def counted_subquery(name: str, stmt: Callable[[QueryContext], Any], parent_id: Callable[[dict], Any]):
    """Outer join onto a grouped subquery with columns ``key`` and ``n``."""
    def build(ctx: QueryContext, A: dict):
        sub = stmt(ctx).subquery(name)
        return sub, [(sub, sub.c.key == parent_id(A))]
    return build


def _asset_security(ctx: QueryContext, A: dict):
    sec = (
        select(
            DeviceSecurity.asset_id.label("asset_id"),
            func.sum(DeviceSecurity.critical).label("critical"),
            func.sum(DeviceSecurity.high).label("high"),
            func.sum(DeviceSecurity.eos).label("eos"),
        )
        .group_by(DeviceSecurity.asset_id)
        .subquery("q_security_sec")
    )
    pos = (
        select(
            DeviceSoftwarePosture.asset_id.label("asset_id"),
            cast(null(), Integer).label("critical"),
            cast(null(), Integer).label("high"),
            func.sum(DeviceSoftwarePosture.eos_software_count).label("eos"),
        )
        .group_by(DeviceSoftwarePosture.asset_id)
        .subquery("q_security_pos")
    )
    rows = union_all(select(sec), select(pos)).subquery("q_security_rows")
    sub = (
        select(
            rows.c.asset_id,
            func.sum(rows.c.critical).label("critical"),
            func.sum(rows.c.high).label("high"),
            func.max(rows.c.eos).label("eos"),
        )
        .group_by(rows.c.asset_id)
        .subquery("q_security")
    )
    return sub, [(sub, sub.c.asset_id == A[""].id)]


def _asset_next_contract(ctx: QueryContext, A: dict):
    rank = func.row_number().over(partition_by=ContractAsset.asset_id, order_by=(Contract.end_date, Contract.id))
    ranked = (
        select(ContractAsset.asset_id.label("asset_id"), Contract.id.label("contract_id"), rank.label("rank"))
        .join(Contract, Contract.id == ContractAsset.contract_id)
        .where(
            Contract.end_date.isnot(None),
            Contract.end_date >= ctx.today,
            Contract.status.not_in(governance_signals.CLOSED_CONTRACT_STATUSES),
            *company_clauses(Contract.company_id, ctx),
        )
        .subquery("q_ranked_contracts")
    )
    nxt = select(ranked.c.asset_id, ranked.c.contract_id).where(ranked.c.rank == 1).subquery("q_next_contract")
    alias = aliased(Contract)
    return alias, [(nxt, nxt.c.asset_id == A[""].id), (alias, alias.id == nxt.c.contract_id)]


def _held_devices(ctx: QueryContext):
    scoped = (active_asset_expr(), ctx.asset_clause, *company_clauses(Asset.company_id, ctx))
    pairs = union(
        select(Asset.id.label("asset_id"), Asset.owner_id.label("user_id")).where(Asset.owner_id.isnot(None), *scoped),
        select(Asset.id, Asset.custodian_id).where(Asset.custodian_id.isnot(None), *scoped),
        select(Asset.id, Asset.assigned_user_id).where(Asset.assigned_user_id.isnot(None), *scoped),
        select(AssetCheckout.asset_id, AssetCheckout.user_id)
        .join(Asset, Asset.id == AssetCheckout.asset_id)
        .where(AssetCheckout.returned_at.is_(None), AssetCheckout.user_id.isnot(None), *scoped),
    ).subquery("q_held_pairs")
    return select(pairs.c.user_id.label("key"), func.count().label("n")).group_by(pairs.c.user_id)


def _licence_company():
    listed = (
        select(CompanyTenant.company_id)
        .where(CompanyTenant.tenant_id == func.lower(LicenceProduct.tenant_id))
        .correlate(LicenceProduct)
        .scalar_subquery()
    )
    return func.coalesce(listed, select(func.min(Company.id)).scalar_subquery())


def _held_licences(ctx: QueryContext):
    return (
        select(LicenceHolder.user_id.label("key"), func.count(func.distinct(LicenceHolder.product_id)).label("n"))
        .join(LicenceProduct, LicenceProduct.id == LicenceHolder.product_id)
        .where(
            LicenceHolder.user_id.isnot(None),
            LicenceProduct.gone_at.is_(None),
            *company_clauses(_licence_company(), ctx),
        )
        .group_by(LicenceHolder.user_id)
    )


def _owned_apps(ctx: QueryContext):
    return (
        select(BusinessApplication.owner_id.label("key"), func.count().label("n"))
        .where(
            BusinessApplication.owner_id.isnot(None),
            BusinessApplication.status != "decommissioned",
            *company_clauses(BusinessApplication.company_id, ctx),
        )
        .group_by(BusinessApplication.owner_id)
    )


def _supplier_assets(ctx: QueryContext):
    return (
        select(Asset.supplier_id.label("key"), func.count().label("n"))
        .where(Asset.supplier_id.isnot(None), ctx.asset_clause, *company_clauses(Asset.company_id, ctx))
        .group_by(Asset.supplier_id)
    )


def _supplier_contracts(ctx: QueryContext):
    return (
        select(Contract.supplier_id.label("key"), func.count().label("n"))
        .where(Contract.supplier_id.isnot(None), *company_clauses(Contract.company_id, ctx))
        .group_by(Contract.supplier_id)
    )


def _contract_assets(ctx: QueryContext):
    return (
        select(ContractAsset.contract_id.label("key"), func.count(func.distinct(Asset.id)).label("n"))
        .join(Asset, Asset.id == ContractAsset.asset_id)
        .where(ctx.asset_clause, *company_clauses(Asset.company_id, ctx))
        .group_by(ContractAsset.contract_id)
    )


def _location_assets(ctx: QueryContext):
    return (
        select(Asset.location_id.label("key"), func.count().label("n"))
        .where(Asset.location_id.isnot(None), ctx.asset_clause, *company_clauses(Asset.company_id, ctx))
        .group_by(Asset.location_id)
    )


def _team_members_count(ctx: QueryContext):
    return (
        select(TeamMember.team_id.label("key"), func.count(func.distinct(TeamMember.user_id)).label("n"))
        .join(User, User.id == TeamMember.user_id)
        .where(*company_clauses(User.company_id, ctx))
        .group_by(TeamMember.team_id)
    )


def _team_assets_count(ctx: QueryContext):
    return (
        select(func.lower(func.btrim(Asset.owner_group)).label("key"), func.count().label("n"))
        .where(
            Asset.owner_group.isnot(None),
            func.btrim(Asset.owner_group) != "",
            ctx.asset_clause,
            *company_clauses(Asset.company_id, ctx),
        )
        .group_by(func.lower(func.btrim(Asset.owner_group)))
    )


def _pred_seen_by(A: dict, ctx: QueryContext, op: str, value: Any):
    from app.connectors.services import sightings

    sr = aliased(SourceRecord)
    non_device = [
        or_(sr.source != kind, ~sr.external_id.startswith(prefix, autoescape=True))
        for kind, prefixes in sightings.NON_DEVICE_PREFIXES.items()
        for prefix in prefixes
    ]
    base = [
        sr.asset_id == A[""].id,
        sr.retired_in_source.is_(False),
        same_company_source_record(sr, A[""].company_id),
        *non_device,
    ]
    if op == "eq":
        return exists(select(1).select_from(sr).where(*base, sr.source == value))
    if op == "neq":
        return ~exists(select(1).select_from(sr).where(*base, sr.source == value))
    if op == "in":
        return exists(select(1).select_from(sr).where(*base, sr.source.in_(list(value))))
    if op == "not_in":
        return ~exists(select(1).select_from(sr).where(*base, sr.source.in_(list(value))))
    if op in NOT_BLANK_OPS:
        return exists(select(1).select_from(sr).where(*base))
    return ~exists(select(1).select_from(sr).where(*base))


def _pred_tag_name(A: dict, ctx: QueryContext, op: str, value: Any):
    at = aliased(AssetTag)
    tg = aliased(Tag)
    if op in NOT_BLANK_OPS:
        return exists(select(1).select_from(at).where(at.asset_id == A[""].id))
    if op in BLANK_OPS:
        return ~exists(select(1).select_from(at).where(at.asset_id == A[""].id))
    if op == "neq":
        return ~exists(select(1).select_from(at).join(tg, tg.id == at.tag_id).where(at.asset_id == A[""].id, tg.name == value))
    if op == "not_in":
        return ~exists(select(1).select_from(at).join(tg, tg.id == at.tag_id).where(at.asset_id == A[""].id, tg.name.in_(list(value))))
    if op == "not_contains":
        return ~exists(
            select(1).select_from(at).join(tg, tg.id == at.tag_id)
            .where(at.asset_id == A[""].id, func.lower(tg.name).contains(str(value).lower(), autoescape=True))
        )
    return exists(
        select(1).select_from(at).join(tg, tg.id == at.tag_id)
        .where(at.asset_id == A[""].id, apply_scalar_op(tg.name, op, value, ctx))
    )


def _pred_software(attr: str):
    def build(A: dict, ctx: QueryContext, op: str, value: Any):
        if attr == "decision":
            from app.connectors.services import software_catalogue

            if ctx.db is None or ctx.company_id is None:
                return false()
            tag_limit = getattr(ctx.scope, "tag_limit", None)
            if tag_limit is not None and not tag_limit:
                return literal(True) if op in (*BLANK_OPS, "neq", "not_in") else false()
            sc_scope = software_catalogue.Scope(
                identity="person",
                read=True,
                company=int(ctx.company_id),
                tags=tag_limit or frozenset(),
                unrestricted=tag_limit is None,
            )
            matching_assets: set[int] = set()
            for ev in software_catalogue.evidence(ctx.db, sc_scope):
                if ev.asset_id is None or ev.decision is None:
                    continue
                if op in (*NOT_BLANK_OPS, *BLANK_OPS):
                    matching_assets.add(ev.asset_id)
                elif op in ("eq", "neq") and ev.decision == value:
                    matching_assets.add(ev.asset_id)
                elif op in ("in", "not_in") and ev.decision in value:
                    matching_assets.add(ev.asset_id)
            if op in (*BLANK_OPS, "neq", "not_in"):
                return ~A[""].id.in_(sorted(matching_assets)) if matching_assets else literal(True)
            return A[""].id.in_(sorted(matching_assets)) if matching_assets else false()

        obs = aliased(SoftwareObservation)
        sr = aliased(SourceRecord)
        base = [
            sr.asset_id == A[""].id,
            sr.retired_in_source.is_(False),
            same_company_source_record(sr, A[""].company_id),
            obs.integration_id == sr.integration_id,
            obs.device == sr.external_id,
            obs.closed_at.is_(None),
            *company_clauses(obs.company_id, ctx),
        ]
        col = getattr(obs, attr)
        stmt = select(1).select_from(sr).join(obs, and_(*base[3:])).where(base[0], base[1], base[2])
        if op in NOT_BLANK_OPS:
            return exists(stmt.where(~is_blank_expr(col, "string")))
        if op in BLANK_OPS:
            return ~exists(stmt.where(~is_blank_expr(col, "string")))
        if op == "neq":
            return ~exists(stmt.where(col == value))
        if op == "not_in":
            return ~exists(stmt.where(col.in_(list(value))))
        if op == "not_contains":
            return ~exists(stmt.where(func.lower(col).contains(str(value).lower(), autoescape=True)))
        return exists(stmt.where(apply_scalar_op(col, op, value, ctx)))

    return build


def _pred_business_app(attr: str):
    def build(A: dict, ctx: QueryContext, op: str, value: Any):
        ba = aliased(BusinessApplication)
        baa = aliased(BusinessApplicationAsset)
        el = aliased(EntityLink)
        linked = or_(
            exists(select(1).select_from(baa).where(baa.asset_id == A[""].id, baa.application_id == ba.id)),
            exists(
                select(1).select_from(el).where(
                    el.status == "active",
                    *company_clauses(el.company_id, ctx),
                    or_(
                        and_(
                            el.source_type == "asset",
                            el.source_id == A[""].id,
                            el.target_type == "business_app",
                            el.target_id == ba.id,
                        ),
                        and_(
                            el.target_type == "asset",
                            el.target_id == A[""].id,
                            el.source_type == "business_app",
                            el.source_id == ba.id,
                        ),
                    ),
                )
            ),
        )
        col = (
            crit_expr(ba.criticality)
            if attr == "criticality"
            else func.coalesce(ba.processes_pii, False)
            if attr == "has_pii"
            else getattr(ba, attr)
        )
        stmt = select(1).select_from(ba).where(*company_clauses(ba.company_id, ctx), linked)
        if op in NOT_BLANK_OPS:
            return exists(stmt)
        if op in BLANK_OPS:
            return ~exists(stmt)
        if op == "neq":
            return ~exists(stmt.where(col == value))
        if op == "not_in":
            return ~exists(stmt.where(col.in_(list(value))))
        if op == "not_contains":
            return ~exists(stmt.where(func.lower(col).contains(str(value).lower(), autoescape=True)))
        vtype = "boolean" if attr == "has_pii" else "string"
        return exists(stmt.where(apply_scalar_op(col, op, value, ctx, vtype)))

    return build


# ------------------------------------------------------------------ all 9 custom asset field types
def _valid_iso_date_clause(txt):
    """PostgreSQL predicate validating YYYY-MM-DD calendar dates including leap years (no DataError on cast)."""
    yr = cast(func.substr(txt, 1, 4), Integer)
    mo = cast(func.substr(txt, 6, 2), Integer)
    dy = cast(func.substr(txt, 9, 2), Integer)
    is_leap = and_(yr % 4 == 0, or_(yr % 100 != 0, yr % 400 == 0))
    feb_max = case((is_leap, 29), else_=28)
    max_day = case(
        (mo.in_((4, 6, 9, 11)), 30),
        (mo == 2, feb_max),
        else_=31,
    )
    return and_(
        txt.op("~")(r"^\d{4}-\d{2}-\d{2}$"),
        mo >= 1,
        mo <= 12,
        dy >= 1,
        dy <= max_day,
    )


def custom_field_sql_column(cf: custom_fields.FieldInfo, asset_model=Asset):
    """Return the typed SQL column expression for one of the 9 custom field types.

    - ``text``, ``long_text``, ``url``, ``choice``, ``yes_no_unknown`` -> JSONB text
    - ``checkbox`` -> ``CASE WHEN lower(btrim(txt)) = 'true' THEN true ELSE false END``
      (unstored keys and malformed values safely evaluate to false, never raising DataError)
    - ``number`` -> regex-guarded float cast (finite numbers + scientific notation, never overflows)
    - ``date`` -> calendar-validated ISO date cast (impossible dates like 2026-02-31 yield NULL)
    - ``person`` -> bounded 32-bit integer user id cast (1..9 digits)
    """
    path = asset_model.attributes[("custom", cf.key)]
    txt = path.as_string()
    if cf.type == "checkbox":
        return case((func.lower(func.btrim(txt)) == "true", True), else_=False)
    if cf.type == "number":
        return case(
            (txt.op("~")(r"^-?(?:[0-9]{1,15}(?:\.[0-9]{1,12})?|[0-9]{1,10}(?:\.[0-9]{1,10})?[eE][+-]?[0-9]{1,2})$"), cast(txt, Float)),
            else_=None,
        )
    if cf.type == "date":
        return case((_valid_iso_date_clause(txt), cast(txt, Date)), else_=None)
    if cf.type == "person":
        return case((txt.op("~")(r"^[0-9]{1,9}$"), cast(txt, Integer)), else_=None)
    return txt


def _custom_checkbox_predicate(cf: custom_fields.FieldInfo):
    """Consistent checkbox semantics across query_engine and list_filters: unticked/absent = blank/false."""
    def build(A: dict, ctx: QueryContext, op: str, value: Any):
        col = custom_field_sql_column(cf, A[""])
        if op in BLANK_OPS:
            return col.is_(False)
        if op in NOT_BLANK_OPS:
            return col.is_(True)
        if op == "eq":
            return col.is_(bool(value))
        if op == "neq":
            return col.is_(not bool(value))
        return apply_scalar_op(col, op, value, ctx, "boolean")

    return build


def custom_field_to_query_field(cf: custom_fields.FieldInfo) -> QueryField:
    """Convert a ``custom_fields.FieldInfo`` (any of the 9 types) into a ``QueryField``."""
    key = f"{CUSTOM_PREFIX}{cf.key}"

    def _col(A: dict[str, Any], _c: QueryContext) -> Any:
        return custom_field_sql_column(cf, A[""])

    if cf.type in ("text", "long_text", "url"):
        return QueryField(
            key=key,
            label=cf.label,
            value_type="string",
            column=_col,
            groupable=cf.type != "long_text",
        )
    if cf.type == "choice":
        return QueryField(
            key=key,
            label=cf.label,
            value_type="enum",
            column=_col,
            choices=tuple(cf.choices),
        )
    if cf.type == "yes_no_unknown":
        return QueryField(
            key=key,
            label=cf.label,
            value_type="enum",
            column=_col,
            choices=tuple(constants.YES_NO_UNKNOWN),
        )
    if cf.type == "checkbox":
        return QueryField(
            key=key,
            label=cf.label,
            value_type="boolean",
            column=_col,
            predicate=_custom_checkbox_predicate(cf),
        )
    if cf.type == "number":
        return QueryField(
            key=key,
            label=cf.label,
            value_type="float",
            column=_col,
        )
    if cf.type == "date":
        return QueryField(
            key=key,
            label=cf.label,
            value_type="date",
            column=_col,
        )
    if cf.type == "person":
        return QueryField(
            key=key,
            label=cf.label,
            value_type="integer",
            column=_col,
            required_area="people",
        )
    return QueryField(
        key=key,
        label=cf.label,
        value_type="string",
        column=_col,
    )


def resolve_custom_field(entity: QueryEntity, key: str, db=None) -> QueryField | None:
    """Resolve ``custom.<field_key>`` on the ``asset`` entity across all 9 custom field types."""
    if entity.key != "asset" or not isinstance(key, str) or not key.startswith(CUSTOM_PREFIX):
        return None
    cf_key = key[len(CUSTOM_PREFIX):]
    if not cf_key or db is None:
        return None
    for cf in custom_fields.definitions(db):
        if cf.key == cf_key and cf.is_active:
            return custom_field_to_query_field(cf)
    return None


def custom_fields_for_entity(entity_key: str, db) -> dict[str, QueryField]:
    """All active custom fields for ``entity_key`` as ``QueryField`` objects."""
    if entity_key != "asset" or db is None:
        return {}
    return {
        f"{CUSTOM_PREFIX}{cf.key}": custom_field_to_query_field(cf)
        for cf in custom_fields.active_fields(db)
    }


# ------------------------------------------------------------------ Core entity declarations
def _qf(key, label, value_type, column, join_path=(), **kw) -> QueryField:
    return QueryField(key, label, value_type, column, tuple(join_path), **kw)


def _joins(*items: QueryJoin) -> dict[str, QueryJoin]:
    return {j.key: j for j in items}


def supplier_fields(prefix: str, join: tuple[str, ...]) -> list[QueryField]:
    S = join[-1] if join else ""
    return [
        _qf(f"{prefix}name", "Supplier", "string", lambda A, c: A[S].name, join),
        _qf(
            f"{prefix}criticality",
            "Supplier criticality",
            "enum",
            (lambda A, c: crit_expr(A[S].criticality))
            if not join
            else (lambda A, c: case((A[S].id.is_(None), None), else_=crit_expr(A[S].criticality))),
            join,
            choices=CRITICALITY_VALUES,
            restricted=True,
        ),
        _qf(
            f"{prefix}processes_personal_data",
            "Supplier processes personal data",
            "boolean",
            (lambda A, c: func.coalesce(A[S].processes_personal_data, False))
            if not join
            else (lambda A, c: A[S].processes_personal_data),
            join,
            restricted=True,
        ),
        _qf(
            f"{prefix}dpa_in_place",
            "Data processing agreement in place",
            "boolean",
            (lambda A, c: func.coalesce(A[S].dpa_in_place, False))
            if not join
            else (lambda A, c: A[S].dpa_in_place),
            join,
            restricted=True,
        ),
    ]


def owner_fields(join_owner: str, join_team: str, team_column: Callable[[dict, QueryContext], Any]) -> list[QueryField]:
    return [
        _qf("owner.name", "Owner", "string", lambda A, c: A[join_owner].display_name, (join_owner,)),
        _qf("owner.email", "Owner email", "string", lambda A, c: A[join_owner].email, (join_owner,)),
        _qf("owner.is_active", "Owner active", "boolean", lambda A, c: A[join_owner].is_active, (join_owner,)),
        _qf("owner.team", "Owner team", "string", team_column, (join_team,)),
    ]


_ASSET = QueryEntity(
    "asset",
    Asset,
    "assets",
    "asset",
    joins=_joins(
        QueryJoin("owner", "Owner", "", "people", to_company_user(lambda A: A[""].owner_id)),
        QueryJoin(
            "owner_team",
            "Owner team",
            "",
            None,
            to_one(Team, lambda A: func.lower(func.btrim(A[""].owner_group)), pk="name_key"),
        ),
        QueryJoin("assigned_user", "Assigned person", "", "people", to_company_user(lambda A: A[""].assigned_user_id)),
        QueryJoin("custodian", "Custodian", "", "people", to_company_user(lambda A: A[""].custodian_id)),
        QueryJoin("location", "Location", "", "assets", to_one(Location, lambda A: A[""].location_id)),
        QueryJoin("supplier", "Supplier", "", "suppliers", to_one(Supplier, lambda A: A[""].supplier_id)),
        QueryJoin("security", "Security tools", "", None, _asset_security),
        QueryJoin("contract", "Next contract to end", "", "contracts", _asset_next_contract),
        QueryJoin(
            "contract.supplier",
            "Supplier of the next contract",
            "contract",
            "suppliers",
            to_one(Supplier, lambda A: A["contract"].supplier_id),
        ),
    ),
    fields={
        f.key: f
        for f in (
            _qf("id", "Id", "integer", lambda A, c: A[""].id, groupable=False),
            _qf("asset_tag", "Asset tag", "string", lambda A, c: A[""].asset_tag, groupable=False),
            _qf("name", "Name", "string", lambda A, c: A[""].name, groupable=False),
            _qf("hostname", "Hostname", "string", lambda A, c: A[""].hostname, groupable=False),
            _qf("serial_number", "Serial number", "string", lambda A, c: A[""].serial_number, groupable=False),
            _qf("category", "Category", "string", lambda A, c: A[""].category),
            _qf("subtype", "Subtype", "string", lambda A, c: A[""].subtype),
            _qf("manufacturer", "Manufacturer", "string", lambda A, c: A[""].manufacturer),
            _qf("model", "Model", "string", lambda A, c: A[""].model),
            _qf("os_name", "Operating system", "string", lambda A, c: A[""].os_name),
            _qf("os_version", "OS version", "string", lambda A, c: A[""].os_version),
            _qf("department", "Department", "string", lambda A, c: A[""].department),
            _qf("source", "Source", "string", lambda A, c: A[""].source),
            _qf("discovered", "Discovered by connector", "boolean", lambda A, c: func.coalesce(A[""].discovered, False)),
            _qf(
                "lifecycle_stage",
                "Stage",
                "enum",
                lambda A, c: A[""].lifecycle_stage,
                choices=tuple(constants.LIFECYCLE_STAGES),
            ),
            _qf(
                "days_in_stage",
                "Days in stage",
                "integer",
                lambda A, c: cast(cast(literal(c.today), Date) - cast(A[""].stage_changed_at, Date), Integer),
            ),
            _qf("active", "Active", "boolean", lambda A, c: active_asset_expr()),
            _qf("criticality", "Criticality", "enum", lambda A, c: crit_expr(A[""].criticality), choices=CRITICALITY_VALUES),
            _qf(
                "has_pii",
                "Holds personal data",
                "boolean",
                lambda A, c: func.coalesce(A[""].contains_personal_data, False),
            ),
            _qf("classification", "Classification", "string", lambda A, c: A[""].classification),
            _qf("is_classified", "Classified", "boolean", lambda A, c: ~blank_expr(A[""].classification)),
            _qf(
                "has_owner",
                "Has an owner",
                "boolean",
                lambda A, c: or_(A[""].owner_id.isnot(None), ~blank_expr(A[""].owner_group)),
            ),
            _qf("purchase_date", "Purchase date", "date", lambda A, c: A[""].purchase_date),
            _qf("purchase_cost", "Purchase cost", "float", lambda A, c: cast(A[""].purchase_cost, Float)),
            _qf("next_review", "Next owner confirmation", "date", lambda A, c: A[""].next_review),
            _qf("warranty_end", "Warranty end", "date", lambda A, c: A[""].warranty_end),
            _qf("support_end", "Support end", "date", lambda A, c: A[""].support_end),
            _qf("end_of_life", "End of life", "date", lambda A, c: A[""].end_of_life),
            _qf("last_seen", "Last seen", "datetime", lambda A, c: A[""].last_seen),
            _qf("created_at", "Added", "datetime", lambda A, c: A[""].created_at),
            *owner_fields(
                "owner",
                "owner_team",
                lambda A, c: func.coalesce(A["owner_team"].name, func.nullif(func.btrim(A[""].owner_group), "")),
            ),
            _qf("location.name", "Location", "string", lambda A, c: A["location"].name, ("location",)),
            _qf("assigned_user.name", "Assigned person", "string", lambda A, c: A["assigned_user"].display_name, ("assigned_user",)),
            _qf("assigned_user.email", "Assigned person email", "string", lambda A, c: A["assigned_user"].email, ("assigned_user",)),
            _qf("assigned_user.department", "Assigned person department", "string", lambda A, c: A["assigned_user"].department, ("assigned_user",)),
            _qf("assigned_user.is_active", "Assigned person active", "boolean", lambda A, c: A["assigned_user"].is_active, ("assigned_user",)),
            _qf(
                "assigned_user.entra_account_state",
                "Assigned person Microsoft account",
                "enum",
                lambda A, c: A["assigned_user"].entra_account_state,
                ("assigned_user",),
                choices=("enabled", "disabled", "not_found"),
            ),
            _qf("custodian.name", "Custodian", "string", lambda A, c: A["custodian"].display_name, ("custodian",)),
            _qf("custodian.email", "Custodian email", "string", lambda A, c: A["custodian"].email, ("custodian",)),
            _qf("custodian.is_active", "Custodian active", "boolean", lambda A, c: A["custodian"].is_active, ("custodian",)),
            *supplier_fields("supplier.", ("supplier",)),
            _qf(
                "security.critical_vulns",
                "Critical vulnerabilities",
                "integer",
                lambda A, c: func.coalesce(A["security"].c.critical, 0),
                ("security",),
            ),
            _qf(
                "security.high_vulns",
                "High vulnerabilities",
                "integer",
                lambda A, c: func.coalesce(A["security"].c.high, 0),
                ("security",),
            ),
            _qf(
                "security.eos_software",
                "Software past end of support",
                "integer",
                lambda A, c: func.coalesce(A["security"].c.eos, 0),
                ("security",),
            ),
            _qf("contract.name", "Next contract to end", "string", lambda A, c: A["contract"].name, ("contract",)),
            _qf("contract.end_date", "Next contract ends", "date", lambda A, c: A["contract"].end_date, ("contract",)),
            _qf(
                "contract.days_to_expiry",
                "Days until the next contract ends",
                "integer",
                lambda A, c: days_until_expr(A["contract"].end_date, c),
                ("contract",),
            ),
            *supplier_fields("contract.supplier.", ("contract", "contract.supplier")),
            # Cross-entity semi-join predicates (to-many safe)
            _qf(
                "source.seen_by",
                "Seen by connector",
                "enum",
                None,
                choices=constants.CONNECTOR_KINDS,
                groupable=False,
                aggregatable=(),
                predicate=_pred_seen_by,
            ),
            _qf("tag.name", "Tag", "string", None, groupable=False, aggregatable=(), predicate=_pred_tag_name),
            _qf(
                "software.title",
                "Installed software title",
                "string",
                None,
                groupable=False,
                aggregatable=(),
                predicate=_pred_software("title"),
            ),
            _qf(
                "software.publisher",
                "Installed software publisher",
                "string",
                None,
                groupable=False,
                aggregatable=(),
                predicate=_pred_software("publisher"),
            ),
            _qf(
                "software.version",
                "Installed software version",
                "string",
                None,
                groupable=False,
                aggregatable=(),
                predicate=_pred_software("version"),
            ),
            _qf(
                "software.decision",
                "Installed software decision",
                "enum",
                None,
                choices=tuple(supplier_policy.OUTCOMES),
                groupable=False,
                aggregatable=(),
                predicate=_pred_software("decision"),
            ),
            _qf(
                "business_app.name",
                "Linked business app",
                "string",
                None,
                groupable=False,
                aggregatable=(),
                predicate=_pred_business_app("name"),
            ),
            _qf(
                "business_app.criticality",
                "Linked business app criticality",
                "enum",
                None,
                choices=CRITICALITY_VALUES,
                groupable=False,
                aggregatable=(),
                predicate=_pred_business_app("criticality"),
            ),
            _qf(
                "business_app.has_pii",
                "Linked business app processes personal data",
                "boolean",
                None,
                groupable=False,
                aggregatable=(),
                predicate=_pred_business_app("has_pii"),
            ),
            _qf(
                "business_app.status",
                "Linked business app status",
                "enum",
                None,
                choices=tuple(constants.APP_STATUSES),
                groupable=False,
                aggregatable=(),
                predicate=_pred_business_app("status"),
            ),
        )
    },
    default_columns=("asset_tag", "name", "category", "criticality", "has_pii", "owner.name", "owner.team"),
    seed=lambda A: ("asset", A[""].id),
    criteria=lambda ctx, A: [*entity_registry.get("asset").criteria(ctx.company_id), ctx.asset_clause],
)

_BUSINESS_APP = QueryEntity(
    "business_app",
    BusinessApplication,
    "assets",
    "business_app",
    joins=_joins(
        QueryJoin("owner", "Owner", "", "people", to_company_user(lambda A: A[""].owner_id)),
        QueryJoin("owner_team", "Owner team", "", "people", to_one(Team, lambda A: A[""].owner_team_id)),
        QueryJoin("supplier", "Supplier", "", "suppliers", to_one(Supplier, lambda A: A[""].supplier_id)),
    ),
    fields={
        f.key: f
        for f in (
            _qf("id", "Id", "integer", lambda A, c: A[""].id, groupable=False),
            _qf("name", "Name", "string", lambda A, c: A[""].name, groupable=False),
            _qf("status", "Status", "enum", lambda A, c: A[""].status, choices=tuple(constants.APP_STATUSES)),
            _qf("active", "Active", "boolean", lambda A, c: A[""].status != "decommissioned"),
            _qf("hosting_type", "Hosting", "enum", lambda A, c: A[""].hosting_type, choices=tuple(constants.APP_HOSTING_TYPES)),
            _qf("criticality", "Criticality", "enum", lambda A, c: crit_expr(A[""].criticality), choices=CRITICALITY_VALUES),
            _qf("has_pii", "Processes personal data", "boolean", lambda A, c: func.coalesce(A[""].processes_pii, False)),
            _qf("data_classification", "Data classification", "string", lambda A, c: A[""].data_classification),
            _qf("is_classified", "Classified", "boolean", lambda A, c: ~blank_expr(A[""].data_classification)),
            _qf(
                "has_owner",
                "Has an owner",
                "boolean",
                lambda A, c: or_(A[""].owner_id.isnot(None), A[""].owner_team_id.isnot(None)),
            ),
            _qf("last_owner_confirmed_at", "Owner last confirmed", "datetime", lambda A, c: A[""].last_owner_confirmed_at),
            *owner_fields("owner", "owner_team", lambda A, c: A["owner_team"].name),
            *supplier_fields("supplier.", ("supplier",)),
        )
    },
    default_columns=("name", "status", "criticality", "has_pii", "owner.name", "owner.team", "supplier.name"),
    seed=lambda A: ("business_app", A[""].id),
    criteria=lambda ctx, A: entity_registry.get("business_app").criteria(ctx.company_id),
)

_SUPPLIER = QueryEntity(
    "supplier",
    Supplier,
    "suppliers",
    "supplier",
    joins=_joins(
        QueryJoin("assets", "Assets", "", "assets", counted_subquery("q_supplier_assets", _supplier_assets, lambda A: A[""].id)),
        QueryJoin(
            "contracts",
            "Contracts",
            "",
            "contracts",
            counted_subquery("q_supplier_contracts", _supplier_contracts, lambda A: A[""].id),
        ),
    ),
    fields={
        f.key: f
        for f in (
            _qf("id", "Id", "integer", lambda A, c: A[""].id, groupable=False),
            *(
                QueryField(
                    f.key,
                    "Name" if f.key == "name" else f.label.replace("Supplier ", "").capitalize(),
                    f.value_type,
                    f.column,
                    (),
                    choices=f.choices,
                    restricted=f.restricted,
                )
                for f in supplier_fields("", ())
            ),
            _qf("country", "Country", "string", lambda A, c: A[""].country),
            _qf(
                "review_outcome",
                "Review outcome",
                "enum",
                lambda A, c: A[""].review_outcome,
                choices=tuple(constants.SUPPLIER_REVIEW_OUTCOMES),
                restricted=True,
            ),
            _qf("next_review_date", "Next review", "date", lambda A, c: A[""].next_review_date, restricted=True),
            _qf(
                "review_overdue",
                "Review overdue (A.5.19 to A.5.22)",
                "boolean",
                lambda A, c: or_(A[""].next_review_date.is_(None), A[""].next_review_date < c.today),
                restricted=True,
            ),
            _qf("assets.count", "Number of assets", "integer", lambda A, c: func.coalesce(A["assets"].c.n, 0), ("assets",)),
            _qf("contracts.count", "Number of contracts", "integer", lambda A, c: func.coalesce(A["contracts"].c.n, 0), ("contracts",)),
        )
    },
    default_columns=("name", "country", "processes_personal_data", "dpa_in_place", "next_review_date"),
    seed=lambda A: ("supplier", A[""].id),
    criteria=lambda ctx, A: entity_registry.get("supplier").criteria(ctx.company_id),
)

_CONTRACT = QueryEntity(
    "contract",
    Contract,
    "contracts",
    "contract",
    joins=_joins(
        QueryJoin("owner", "Owner", "", "people", to_company_user(lambda A: A[""].owner_id)),
        QueryJoin("supplier", "Supplier", "", "suppliers", to_one(Supplier, lambda A: A[""].supplier_id)),
        QueryJoin("assets", "Assets", "", "assets", counted_subquery("q_contract_assets", _contract_assets, lambda A: A[""].id)),
    ),
    fields={
        f.key: f
        for f in (
            _qf("id", "Id", "integer", lambda A, c: A[""].id, groupable=False),
            _qf("name", "Name", "string", lambda A, c: A[""].name, groupable=False),
            _qf("reference", "Reference", "string", lambda A, c: A[""].reference, groupable=False),
            _qf("kind", "Kind", "enum", lambda A, c: A[""].kind, choices=tuple(constants.CONTRACT_KINDS)),
            _qf("status", "Status", "enum", lambda A, c: A[""].status, choices=tuple(constants.RENEWAL_STATUSES)),
            _qf("start_date", "Starts", "date", lambda A, c: A[""].start_date),
            _qf("end_date", "Ends", "date", lambda A, c: A[""].end_date),
            _qf("days_to_expiry", "Days until it ends", "integer", lambda A, c: days_until_expr(A[""].end_date, c)),
            _qf("annual_cost", "Annual cost", "float", lambda A, c: cast(A[""].annual_cost, Float)),
            _qf("auto_renew", "Renews automatically", "boolean", lambda A, c: func.coalesce(A[""].auto_renew, False)),
            _qf("owner.name", "Owner", "string", lambda A, c: A["owner"].display_name, ("owner",)),
            *supplier_fields("supplier.", ("supplier",)),
            _qf("assets.count", "Number of assets", "integer", lambda A, c: func.coalesce(A["assets"].c.n, 0), ("assets",)),
        )
    },
    default_columns=("name", "kind", "status", "end_date", "annual_cost", "supplier.name"),
    seed=lambda A: ("contract", A[""].id),
    criteria=lambda ctx, A: entity_registry.get("contract").criteria(ctx.company_id),
)

_PERSON = QueryEntity(
    "person",
    User,
    "people",
    "person",
    joins=_joins(
        QueryJoin("held_devices", "Assets held", "", "assets", counted_subquery("q_held_devices", _held_devices, lambda A: A[""].id)),
        QueryJoin("held_licences", "Licences held", "", "licences", counted_subquery("q_held_licences", _held_licences, lambda A: A[""].id)),
        QueryJoin("held_apps", "Applications owned", "", "assets", counted_subquery("q_held_apps", _owned_apps, lambda A: A[""].id)),
    ),
    fields={
        f.key: f
        for f in (
            _qf("id", "Id", "integer", lambda A, c: A[""].id, groupable=False),
            _qf("display_name", "Name", "string", lambda A, c: A[""].display_name, groupable=False),
            _qf("email", "Email", "string", lambda A, c: A[""].email, groupable=False),
            _qf("department", "Department", "string", lambda A, c: A[""].department),
            _qf("is_active", "Active", "boolean", lambda A, c: A[""].is_active),
            _qf(
                "entra_account_state",
                "Microsoft account",
                "enum",
                lambda A, c: A[""].entra_account_state,
                choices=("enabled", "disabled", "not_found"),
            ),
            _qf("held.active_devices", "Active assets held", "integer", lambda A, c: func.coalesce(A["held_devices"].c.n, 0), ("held_devices",)),
            _qf("held.licences", "Microsoft 365 licences held", "integer", lambda A, c: func.coalesce(A["held_licences"].c.n, 0), ("held_licences",)),
            _qf("held.owned_apps", "Business applications owned", "integer", lambda A, c: func.coalesce(A["held_apps"].c.n, 0), ("held_apps",)),
        )
    },
    default_columns=("display_name", "email", "department", "is_active", "entra_account_state"),
    seed=lambda A: ("person", A[""].id),
    criteria=lambda ctx, A: entity_registry.get("person").criteria(ctx.company_id),
)

_LOCATION = QueryEntity(
    "location",
    Location,
    "assets",
    "location",
    joins=_joins(
        QueryJoin("assets", "Assets", "", "assets", counted_subquery("q_location_assets", _location_assets, lambda A: A[""].id)),
    ),
    fields={
        f.key: f
        for f in (
            _qf("id", "Id", "integer", lambda A, c: A[""].id, groupable=False),
            _qf("name", "Name", "string", lambda A, c: A[""].name, groupable=False),
            _qf("kind", "Kind", "string", lambda A, c: A[""].kind),
            _qf("address", "Address", "string", lambda A, c: A[""].address, groupable=False),
            _qf("assets.count", "Number of assets", "integer", lambda A, c: func.coalesce(A["assets"].c.n, 0), ("assets",)),
        )
    },
    default_columns=("name", "kind", "address", "assets.count"),
    seed=lambda A: ("location", A[""].id),
    criteria=lambda ctx, A: entity_registry.get("location").criteria(ctx.company_id),
)

_TEAM = QueryEntity(
    "team",
    Team,
    "people",
    "team",
    joins=_joins(
        QueryJoin("members", "Members", "", "people", counted_subquery("q_team_members", _team_members_count, lambda A: A[""].id)),
        QueryJoin("assets", "Assets", "", "assets", counted_subquery("q_team_assets", _team_assets_count, lambda A: A[""].name_key)),
    ),
    fields={
        f.key: f
        for f in (
            _qf("id", "Id", "integer", lambda A, c: A[""].id, groupable=False),
            _qf("name", "Name", "string", lambda A, c: A[""].name, groupable=False),
            _qf("source", "Source", "string", lambda A, c: A[""].source),
            _qf(
                "description",
                "Description",
                "string",
                lambda A, c: case(
                    (A[""].notes_company_id == c.company_id, A[""].description),
                    else_="",
                )
                if c.company_id is not None
                else A[""].description,
                groupable=False,
            ),
            _qf("members.count", "Number of members", "integer", lambda A, c: func.coalesce(A["members"].c.n, 0), ("members",)),
            _qf("assets.count", "Number of assets", "integer", lambda A, c: func.coalesce(A["assets"].c.n, 0), ("assets",)),
        )
    },
    default_columns=("name", "source", "members.count", "assets.count"),
    seed=lambda A: ("team", A[""].id),
    criteria=lambda ctx, A: entity_registry.get("team").criteria(ctx.company_id),
)


_LICENCE = QueryEntity(
    "licence",
    LicenceProduct,
    "licences",
    "licence",
    joins={},
    fields={
        f.key: f
        for f in (
            _qf("id", "Id", "integer", lambda A, c: A[""].id, groupable=False),
            _qf("name", "Product", "string", lambda A, c: func.coalesce(func.nullif(A[""].product_name, ""), A[""].sku_part_number), groupable=False),
            _qf("sku_part_number", "SKU", "string", lambda A, c: A[""].sku_part_number, groupable=False),
            _qf("applies_to", "Applies to", "string", lambda A, c: A[""].applies_to),
            _qf("capability_status", "Status", "string", lambda A, c: A[""].capability_status),
            _qf("gone", "No longer in tenant", "boolean", lambda A, c: A[""].gone_at.isnot(None)),
        )
    },
    default_columns=("name", "sku_part_number", "capability_status", "gone"),
    seed=lambda A: ("licence", A[""].id),
    criteria=lambda ctx, A: entity_registry.get("licence").criteria(ctx.company_id),
)

CORE_ENTITIES: tuple[QueryEntity, ...] = (
    _ASSET,
    _BUSINESS_APP,
    _SUPPLIER,
    _CONTRACT,
    _PERSON,
    _LOCATION,
    _TEAM,
    _LICENCE,
)


def _with_signals(entity: QueryEntity) -> QueryEntity:
    if entity.registry_key is None:
        return entity
    extra = {
        f"signals.{d.key}": QueryField(
            f"signals.{d.key}",
            d.label,
            "boolean",
            None,
            operators=("eq",),
            groupable=False,
            aggregatable=(),
            signal=d.key,
            restricted=d.key in SUPPLIER_DUE_DILIGENCE_SIGNALS,
            restricted_area="suppliers" if d.key in SUPPLIER_DUE_DILIGENCE_SIGNALS else None,
        )
        for d in governance_signals.REGISTRY.values()
        if entity.registry_key in d.entity_types
    }
    return replace(entity, fields={**entity.fields, **extra})


_MERGED_ENTITIES: dict[str, QueryEntity] | None = None
_DYNAMIC_RESOLVERS: dict[str, list[tuple[str, Callable[[QueryEntity, str], QueryField | None]]]] = {}


def _validate_entity(entity: QueryEntity) -> None:
    from app.platform.services import permissions

    valid_areas = set(permissions.AREAS)
    if entity.area not in valid_areas:
        raise ValueError(f"QueryEntity {entity.key!r} declares unknown area {entity.area!r}")
    if entity.registry_key is not None and not entity_registry.is_entity_type(entity.registry_key):
        raise ValueError(f"QueryEntity {entity.key!r} declares unknown registry_key {entity.registry_key!r}")
    for join in entity.joins.values():
        if join.area is not None and join.area not in valid_areas:
            raise ValueError(f"QueryJoin {entity.key}.{join.key} declares unknown area {join.area!r}")
    for qk, qfield in entity.fields.items():
        if qfield.key != qk or qfield.value_type not in VALUE_TYPES:
            raise ValueError(f"Invalid QueryField {entity.key}.{qk}")
        if not set(qfield.allowed_operators) <= set(OPERATORS):
            raise ValueError(f"Invalid operators on {entity.key}.{qk}")
        if not set(qfield.allowed_aggregations) <= set(AGGREGATIONS):
            raise ValueError(f"Invalid aggregations on {entity.key}.{qk}")
        if qfield.column is None and qfield.signal is None and qfield.predicate is None:
            raise ValueError(f"QueryField {entity.key}.{qk} has no column, signal, or predicate")
        if not all(j in entity.joins for j in qfield.join_path):
            raise ValueError(f"QueryField {entity.key}.{qk} references unknown join")
        if qfield.join_path and [j.key for j in entity.join_chain(qfield.join_path[-1])] != list(qfield.join_path):
            raise ValueError(f"QueryField {entity.key}.{qk} has invalid join_path")
        if qfield.required_area is not None and qfield.required_area not in valid_areas:
            raise ValueError(f"QueryField {entity.key}.{qk} declares unknown required_area {qfield.required_area!r}")
        if qfield.restricted_area is not None and qfield.restricted_area not in valid_areas:
            raise ValueError(f"QueryField {entity.key}.{qk} declares unknown restricted_area {qfield.restricted_area!r}")
    for qd in entity.default_columns:
        if qd not in entity.fields:
            raise ValueError(f"QueryEntity {entity.key!r} default column {qd!r} missing from fields")


def sync_extension_query_registry() -> dict[str, QueryEntity]:
    """Rebuild the merged Core + Extension query entity registry."""
    global _MERGED_ENTITIES, _DYNAMIC_RESOLVERS
    governance_signals.sync_extension_signals()
    merged: dict[str, QueryEntity] = {e.key: e for e in CORE_ENTITIES}
    resolvers: dict[str, list[tuple[str, Callable[[QueryEntity, str], QueryField | None]]]] = {}

    reg = extensions.load()
    for spec in reg.query_entities():
        provided = spec.provider()
        items = provided.values() if isinstance(provided, dict) else provided
        for ent in items:
            if spec.entitlement and not ent.entitlement:
                ent = replace(ent, entitlement=spec.entitlement)
            merged[ent.key] = ent

    for spec in reg.query_fields():
        provided = spec.provider()
        contribs = provided if isinstance(provided, (list, tuple)) else (provided,)
        for contrib in contribs:
            if not isinstance(contrib, QueryFieldContribution):
                continue
            target = merged.get(contrib.entity)
            if target is None:
                continue
            tagged_fields = {
                k: (replace(f, entitlement=spec.entitlement) if spec.entitlement and not f.entitlement else f)
                for k, f in contrib.fields.items()
            }
            merged[contrib.entity] = replace(
                target,
                joins={**target.joins, **contrib.joins},
                fields={**target.fields, **tagged_fields},
            )
            if contrib.dynamic_resolver is not None:
                resolvers.setdefault(contrib.entity, []).append((spec.entitlement, contrib.dynamic_resolver))

    finalized = {key: _with_signals(ent) for key, ent in merged.items()}
    for ent in finalized.values():
        _validate_entity(ent)

    _MERGED_ENTITIES = finalized
    _DYNAMIC_RESOLVERS = resolvers
    return finalized


def get_entities() -> dict[str, QueryEntity]:
    """Return the active merged Core + Extension ``QueryEntity`` registry."""
    if _MERGED_ENTITIES is None:
        return sync_extension_query_registry()
    return _MERGED_ENTITIES


def resolve_dynamic_field(entity: QueryEntity, key: str, db=None) -> QueryField | None:
    """Resolve dynamic custom fields (``custom.<key>``) and extension dynamic fields (e.g. ``source.*``)."""
    custom = resolve_custom_field(entity, key, db=db)
    if custom is not None:
        return custom
    if _MERGED_ENTITIES is None:
        sync_extension_query_registry()
    from app.platform.services import entitlements

    for ent_key, resolver in _DYNAMIC_RESOLVERS.get(entity.key, ()):
        if ent_key and not entitlements.active_can_read(ent_key):
            continue
        found = resolver(entity, key)
        if found is not None:
            return replace(found, entitlement=ent_key) if ent_key and not found.entitlement else found
    return None
