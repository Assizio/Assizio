"""Which audit events a person may read, by company (#851; docs/TENANTS-ROLES-SPEC.md, "The activity log").

An event has no company of its own, so it takes the company of the record it is about. Events on shared records
(locations, suppliers, settings and so on) and events about no record stay visible to everyone who reads the log. A
team is shared too, but its events name the people in it (#1008): one shows when someone of the reader's company did it,
or when nobody's address is in it. An Owner reads all of it, and so does everyone while the register has one company.

The condition is SQL over the whole table: each company-held type is one uncorrelated ``IN`` of the company's ids,
which PostgreSQL works out once, so nothing is looked up row by row.
"""
from __future__ import annotations

from sqlalchemy import Integer, Select, and_, false, func, literal, or_, select, tuple_
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from app.models import (
    AccessReview,
    ApiToken,
    Asset,
    AuditEvent,
    BusinessApplication,
    BusinessService,
    Collector,
    CompanyTenant,
    Contract,
    DisposalBatch,
    EntityLink,
    FindingTriageDecision,
    FirstDiscoverySnapshot,
    Integration,
    LicenceProduct,
    RelationshipFeed,
    ServiceAccount,
    SetupStageState,
    SoftwareDecision,
    StockTake,
    Suggestion,
    User,
)
from app.platform.services import companies

# Events written about a shared or numberless record that name the company they are for, as changes["company_id"].
NAMED_IN_CHANGES = ("portfolio_decision", "publisher_link", "saas_service", "software_evidence")
# Events that name it only in their summary ("... for company 2 ...").
NAMED_IN_SUMMARY = ("software", "software_activity", "relationship_reset")


def _assistants(people: Select[int]) -> Select[int]:
    """The assistant connections those people made. Without Assizio Intelligence nothing says whose a connection is, so
    none is placed and events a paid edition left behind stay hidden from everyone but an Owner."""
    from app.platform import extensions

    fn = extensions.load().capability("ai.assistant_ids_for")
    return fn(people) if callable(fn) else select(literal(None, Integer)).where(false())


def _saved_queries(mine: int) -> Select[int]:
    """Intelligence saved queries held by company ``mine``; fail closed when Intelligence is absent."""
    from app.platform import extensions

    fn = extensions.load().capability("query.saved_query_ids_for")
    return fn(mine) if callable(fn) else select(literal(None, Integer)).where(false())


def _coverage_policies(mine: int) -> Select[int]:
    """Coverage policies held by company ``mine``; fail closed when Intelligence is absent."""
    from app.platform import extensions

    fn = extensions.load().capability("coverage.policy_ids_for")
    return fn(mine) if callable(fn) else select(literal(None, Integer)).where(false())


def _coverage_policy_exceptions(mine: int) -> Select[int]:
    """Coverage policy exceptions held by company ``mine``; fail closed when Intelligence is absent."""
    from app.platform import extensions

    fn = extensions.load().capability("coverage.exception_ids_for")
    return fn(mine) if callable(fn) else select(literal(None, Integer)).where(false())


def _exposure_ids(mine: int, kind: str):
    from app.platform import extensions

    provider = extensions.load().capability("exposures.audit_ids")
    return provider(mine, kind) if callable(provider) else select(literal(None, Integer)).where(false())


def _offboarding_cases(mine: int) -> Select[int]:
    """Tracked offboarding cases held by company ``mine``; fail closed when Identity is absent."""
    from app.platform import extensions

    fn = extensions.load().capability("identity.offboarding_case_ids_for")
    return fn(mine) if callable(fn) else select(literal(None, Integer)).where(false())


def _identities(mine: int) -> Select[int]:
    """Directory identities held by company ``mine``; fail closed when Identity is absent."""
    from app.platform import extensions

    fn = extensions.load().capability("identity.ids_for")
    return fn(mine) if callable(fn) else select(literal(None, Integer)).where(false())


def _certifications(mine: int) -> Select[int]:
    """Certification campaigns held by company ``mine``; fail closed when Identity is absent."""
    from app.platform import extensions

    fn = extensions.load().capability("identity.certification_ids_for")
    return fn(mine) if callable(fn) else select(literal(None, Integer)).where(false())


def _webhook_subscriptions(mine: int) -> Select[int]:
    """Outbound webhook subscriptions held by company ``mine``; fail closed when Intelligence is absent."""
    from app.platform import extensions

    fn = extensions.load().capability("webhooks.subscription_ids_for")
    return fn(mine) if callable(fn) else select(literal(None, Integer)).where(false())


def _webhook_deliveries(mine: int) -> Select[int]:
    """Outbound webhook deliveries held by company ``mine``; fail closed when Intelligence is absent."""
    from app.platform import extensions

    fn = extensions.load().capability("webhooks.delivery_ids_for")
    return fn(mine) if callable(fn) else select(literal(None, Integer)).where(false())


def _records(mine: int, first: bool) -> dict[str, Select[int]]:
    """entity_type -> the ids of that type's records belonging to company ``mine``; ``first`` when it is the register's
    first company, which holds the licences of a tenant nobody lists (listing_guard.tenant)."""
    tenants = select(CompanyTenant.tenant_id)
    people = select(User.id).where(User.company_id == mine)
    own_assets = select(Asset.id).where(Asset.company_id == mine)
    held = {
        "asset": own_assets,
        "user": people,
        "person": people,
        "access_review": select(AccessReview.id).where(AccessReview.company_id == mine),
        "api_token": select(ApiToken.id).where(or_(
            ApiToken.service_account_id.in_(select(ServiceAccount.id).where(ServiceAccount.company_id == mine)),
            and_(ApiToken.service_account_id.is_(None), ApiToken.created_by.in_(people)))),
        "assistant": _assistants(people),
        "saved_query": _saved_queries(mine),
        "coverage_policy": _coverage_policies(mine),
        "exposure_definition": _exposure_ids(mine, "definition"),
        "exposure_exception": _exposure_ids(mine, "exception"),
        "coverage_policy_exception": _coverage_policy_exceptions(mine),
        "offboarding_case": _offboarding_cases(mine),
        "identity": _identities(mine),
        "certification_campaign": _certifications(mine),
        "webhook_subscription": _webhook_subscriptions(mine),
        "webhook_delivery": _webhook_deliveries(mine),
        "entity_link": select(EntityLink.id).where(EntityLink.company_id == mine),
        "licence": select(LicenceProduct.id).where(
            LicenceProduct.tenant_id.not_in(tenants.where(CompanyTenant.company_id != mine)) if first
            else LicenceProduct.tenant_id.in_(tenants.where(CompanyTenant.company_id == mine))),
        "software_decision": select(SoftwareDecision.id).where(SoftwareDecision.company_id == mine),
        "suggestion": select(Suggestion.id).where(or_(Suggestion.company_id.is_(None), Suggestion.company_id == mine)),
    }
    for name, model in (("business_application", BusinessApplication), ("business_service", BusinessService),
                        ("collector", Collector), ("contract", Contract), ("disposal_batch", DisposalBatch),
                        ("finding_triage_decision", FindingTriageDecision),
                        ("first_discovery_snapshot", FirstDiscoverySnapshot),
                        ("integration", Integration), ("service_account", ServiceAccount),
                        ("setup_stage", SetupStageState),
                        ("stock_take", StockTake)):
        held[name] = select(model.id).where(model.company_id == mine)
    return held


def _visible(mine: int, first: bool) -> ColumnElement[bool]:
    kind, ident = AuditEvent.entity_type, AuditEvent.entity_id
    held = _records(mine, first)
    ours = select(func.lower(User.email)).where(User.company_id == mine)
    own = str(mine)
    named = AuditEvent.changes["company_id"]
    company_word = AuditEvent.summary.regexp_match(rf"[Cc]ompany {mine}(?!\d)")
    # A record since deleted is nobody's, unless the event that deleted it says it was this company's.
    gone = select(AuditEvent.entity_type, AuditEvent.entity_id).where(
        AuditEvent.action == "delete", AuditEvent.entity_id.is_not(None),
        AuditEvent.changes["company_id"][0].as_string() == own)
    cases = [and_(kind == name, or_(ident.is_(None), ident.in_(ids))) for name, ids in held.items()]
    cases.append(and_(kind.in_(list(held)), tuple_(kind, ident).in_(gone)))
    # One account under two type names: its deletion is recorded as "person".
    cases.append(and_(kind == "user", tuple_(literal("person"), ident).in_(gone)))
    feeds = select(RelationshipFeed.id).where(RelationshipFeed.company_id == mine)
    company_events = ("entra_saas_policy", "entra_saas_approval")
    special = (*company_events, "company", "team", "relationship_feed", *NAMED_IN_CHANGES, *NAMED_IN_SUMMARY)
    cases += [
        kind.not_in([*held, *special]),
        and_(kind.in_(company_events), ident == mine),
        and_(kind == "company", or_(ident.is_(None), ident == mine)),
        and_(kind == "team", or_(func.lower(AuditEvent.actor).in_(ours),
                                 and_(AuditEvent.actor.not_like("%@%"), AuditEvent.summary.not_like("%@%")))),
        # Written both with the feed's own id and with its source's number, which only the summary places.
        and_(kind == "relationship_feed", or_(company_word, and_(ident.in_(feeds),
                                                                 ~AuditEvent.summary.startswith("Company ")))),
        and_(kind.in_(NAMED_IN_CHANGES), or_(named.as_string().is_(None), named[0].as_string() == own,
                                             named[1].as_string() == own)),
        and_(kind.in_(NAMED_IN_SUMMARY), company_word),
    ]
    return or_(*cases)


def clause(db: Session, user: User) -> ColumnElement[bool] | None:
    """The condition on AuditEvent for ``user``, or None when they read every event."""
    if companies.may_switch(user) or not companies.several(db):
        return None
    mine = companies.own_company(db, user) or 0
    return _visible(mine, companies.first_company(db).id == mine)
