"""Person erasure and subject access: the register's kinds of record (issue #498; app/platform/services/pseudonymise.py).

Assets, contracts and requests keep pointing at the person (an owner is a link, not text), so the link stays and the
person's own record becomes the token: the history reads as one person's, with nothing that names them.
"""
from __future__ import annotations

from urllib.parse import parse_qsl, quote_plus, urlencode

from sqlalchemy import or_, update

from app.models import (
    AccessLimit, Asset, AssetDoNotMerge, AssetMove, AssetRepair, AssetStageChange, Contract, CsvImportJob,
    CsvImportMapping, DisposalBatch, DisposalEvidence, ListView, ReconciliationDecision, ReconciliationQueueItem,
    SavedFilter, StockTake, StockTakeItem, StockTakeResult, Supplier, Team, TeamMember, User,
)
from app.platform.services.pseudonymise import Ident, Kind, delete_rows, replace


def _asset_where(i: Ident):
    return or_(Asset.owner_id == i.person_id, Asset.custodian_id == i.person_id, Asset.assigned_user_id == i.person_id,
               i.contains_email(Asset.notes), i.contains_email(Asset.description), i.json_contains_email(Asset.attributes))


def _contract_where(i: Ident):
    return or_(Contract.owner_id == i.person_id, i.contains_email(Contract.notes))


def _supplier_where(i: Ident):
    return or_(i.email_match(Supplier.contact_email), i.contains_email(Supplier.notes))


def _others_where(i: Ident):
    return (User.id != i.person_id) & or_(i.contains_email(User.description), i.contains_email(User.notes))


def _team_where(i: Ident):
    return or_(i.contains_email(Team.notes), i.contains_email(Team.description))


def _own_filters(i: Ident):
    return SavedFilter.user_id == i.person_id


def _filters_scrub(db, i: Ident) -> int:
    return delete_rows(SavedFilter, _own_filters)(db, i) + replace(SavedFilter, text=["query"])(db, i)


def _own_views(i: Ident):
    return ListView.user_id == i.person_id


def _views_scrub(db, i: Ident) -> int:
    # The owner's private and shared views disappear together. Never drop a condition from someone else's view.
    count = delete_rows(ListView, _own_views)(db, i)
    encoded = [ListView.query.icontains(quote_plus(e), autoescape=True) for e in i.emails]
    others = db.query(ListView).filter(or_(i.contains_email(ListView.name), i.contains_email(ListView.query), *encoded))
    for row in others:
        pairs = parse_qsl(row.query, keep_blank_values=True)
        row.query = urlencode([(key, i.swap_text(value)) for key, value in pairs])
        if i.swap_text(row.name) != row.name:
            row.name = f"View {row.id} ({i.ref})"
            row.name_key = row.name.lower()
        count += 1
    db.flush()
    return count


def _stock_where(i: Ident):
    return or_(i.email_match(StockTake.started_by), i.email_match(StockTake.finished_by))


# 3.13.0 (#201): who changed a stage, ran a repair, moved an asset or handled a disposal.
def _repair_where(i: Ident):
    return or_(i.email_match(AssetRepair.opened_by), i.email_match(AssetRepair.closed_by),
               i.email_match(AssetRepair.data_checked_by), i.name_match(AssetRepair.repaired_by),
               i.contains_email(AssetRepair.notes), i.contains_email(AssetRepair.fault))


def _move_where(i: Ident):
    return or_(AssetMove.from_user_id == i.person_id, AssetMove.to_user_id == i.person_id,
               i.email_match(AssetMove.moved_by), i.email_match(AssetMove.received_by), i.contains_email(AssetMove.reason))


def _batch_where(i: Ident):
    return or_(i.email_match(DisposalBatch.created_by), i.email_match(DisposalBatch.closed_by),
               i.name_match(DisposalBatch.performed_by), i.contains_email(DisposalBatch.notes))


def _csv_import_jobs_where(i: Ident):
    return or_(
        CsvImportJob.user_id == i.person_id,
        i.email_match(CsvImportJob.actor_email),
        i.contains_email(CsvImportJob.error_message),
        i.json_contains_email(CsvImportJob.summary_json),
    )


def _reconciliation_queue_where(i: Ident):
    return or_(
        i.email_match(ReconciliationQueueItem.resolved_by),
        i.contains_email(ReconciliationQueueItem.incoming_label),
        i.json_contains_email(ReconciliationQueueItem.incoming_payload),
    )


def _scrub_dnm(db, ident: Ident) -> int:
    n = replace(AssetDoNotMerge, emails=["created_by_email"], text=["reason"])(db, ident)
    res = db.execute(
        update(AssetDoNotMerge)
        .where(
            AssetDoNotMerge.created_by_id == ident.person_id,
            AssetDoNotMerge.created_by_email != ident.token_email,
        )
        .values(created_by_email=ident.token_email)
        .execution_options(synchronize_session=False)
    )
    return n + int(getattr(res, "rowcount", 0) or 0)


def _scrub_decisions(db, ident: Ident) -> int:
    n = replace(ReconciliationDecision, emails=["reviewer_email"], text=["reason"])(db, ident)
    res = db.execute(
        update(ReconciliationDecision)
        .where(
            ReconciliationDecision.reviewer_id == ident.person_id,
            ReconciliationDecision.reviewer_email != ident.token_email,
        )
        .values(reviewer_email=ident.token_email)
        .execution_options(synchronize_session=False)
    )
    return n + int(getattr(res, "rowcount", 0) or 0)


def _person_where(i: Ident):
    return User.id == i.person_id


def _pseudonymise_person(db, i: Ident) -> int:
    """The person's own record keeps its id (assets, contracts and history point at it) and loses everything that
    identifies them. It is switched off, so it can never sign in or be chosen again."""
    return db.execute(update(User).where(User.id == i.person_id).values(
        email=i.token_email, display_name=i.token_name, department=None, description="", notes="", is_active=False,
        entra_account_state=None, entra_state_since=None, entra_checked_at=None
    ).execution_options(synchronize_session=False)).rowcount or 0


KINDS: tuple[Kind, ...] = (
    Kind("assets", "Assets they own or look after", Asset, _asset_where,
         replace(Asset, text=["notes", "description"], json_cols=["attributes"]),
         "Owner, custodian or assigned user (a link), and their address if written in notes, description or details",
         "The link stays and now points at the token person; their address in text replaced",
         ("id", "asset_tag", "name", "owner_id", "custodian_id", "assigned_user_id", "notes", "description", "attributes")),
    Kind("contracts", "Contracts they own", Contract, _contract_where, replace(Contract, text=["notes"]),
         "Owner (a link) and their address if written in notes", "The link stays; their address in notes replaced",
         ("id", "name", "owner_id", "notes")),
    Kind("suppliers", "Supplier contacts", Supplier, _supplier_where,
         replace(Supplier, emails=["contact_email"], text=["notes"],
                 name_when=[("contact_name", lambda i: i.email_match(Supplier.contact_email))]),
         "A supplier contact name and address, if the address is theirs", "Replaced by their token",
         ("id", "name", "contact_name", "contact_email", "notes")),
    Kind("people_notes", "Other people's notes that mention them", User, _others_where,
         replace(User, _others_where, text=["description", "notes"]),
         "Their address inside another person's description or notes", "Their address replaced by their token address",
         ("id", "description", "notes")),
    Kind("teams", "Team notes that mention them", Team, _team_where, replace(Team, text=["notes", "description"]),
         "Their address inside a team's description or notes", "Their address replaced", ("id", "name", "notes", "description")),
    Kind("team_members", "Team membership", TeamMember, lambda i: TeamMember.user_id == i.person_id,
         delete_rows(TeamMember, lambda i: TeamMember.user_id == i.person_id),
         "Which teams they belong to", "Deleted: an erased person is in no team"),
    Kind("list_views", "Saved list views", ListView, _own_views, _views_scrub,
         "Their views and column preferences, including shared views",
         "Their views deleted and their address removed from other saved views"),
    Kind("saved_filters", "Saved filters", SavedFilter, lambda i: or_(_own_filters(i), i.contains_email(SavedFilter.query)),
         _filters_scrub, "Filters they saved, and their address inside anyone's filter",
         "Their own filters deleted; their address inside others' replaced"),
    Kind("access_limits", "Tag access limits", AccessLimit, lambda i: AccessLimit.user_id == i.person_id,
         delete_rows(AccessLimit, lambda i: AccessLimit.user_id == i.person_id),
         "Tags their access was limited to", "Deleted"),
    Kind("stock_takes", "Stock-takes they ran", StockTake, _stock_where,
         replace(StockTake, emails=["started_by", "finished_by"]),
         "Their address as who started or finished a stock-take", "Replaced by their token address"),
    Kind("stock_take_items", "Assets they scanned in a stock-take", StockTakeItem,
         lambda i: i.email_match(StockTakeItem.seen_by), replace(StockTakeItem, emails=["seen_by"]),
         "Their address as who saw an asset", "Replaced by their token address"),
    # 3.7.0 (#495): a finished stock-take keeps its own copy of who saw each asset.
    Kind("stock_take_results", "Finished stock-take results", StockTakeResult,
         lambda i: i.email_match(StockTakeResult.seen_by), replace(StockTakeResult, emails=["seen_by"]),
         "Their address as who saw an asset, in a finished stock-take's record", "Replaced by their token address"),
    # 3.13.0 (#201 End-to-end lifecycle workflows).
    Kind("stage_changes", "Lifecycle stage changes they made", AssetStageChange,
         lambda i: or_(i.email_match(AssetStageChange.changed_by), i.contains_email(AssetStageChange.reason)),
         replace(AssetStageChange, emails=["changed_by"], text=["reason"]),
         "Their address as who changed an asset's stage, and inside a reason", "Replaced by their token address"),
    Kind("repairs", "Repairs they recorded", AssetRepair, _repair_where,
         replace(AssetRepair, emails=["opened_by", "closed_by", "data_checked_by"], names=["repaired_by"],
                 text=["notes", "fault"]),
         "Their address as who opened, closed or checked the data of a repair, their name as who repaired it, and any "
         "address in the notes", "Replaced by their token; the repair, dates and outcome kept as evidence"),
    Kind("moves", "Moves of assets to or from them, or that they made", AssetMove, _move_where,
         replace(AssetMove, emails=["moved_by", "received_by"], text=["reason"],
                 name_when=[("from_user_name", lambda i: AssetMove.from_user_id == i.person_id),
                            ("to_user_name", lambda i: AssetMove.to_user_id == i.person_id)]),
         "Who an asset moved from or to (link and copied name), who moved it or confirmed receipt",
         "Copied name and addresses replaced by their token; the move and its dates kept as evidence"),
    Kind("disposal_batches", "Disposal batches they handled", DisposalBatch, _batch_where,
         replace(DisposalBatch, emails=["created_by", "closed_by"], names=["performed_by"], text=["notes"]),
         "Their address as who opened or closed a batch, their name as who performed the disposal",
         "Replaced by their token; the batch and its evidence kept"),
    Kind("disposal_evidence", "Disposal evidence they added", DisposalEvidence,
         lambda i: i.email_match(DisposalEvidence.added_by), replace(DisposalEvidence, emails=["added_by"]),
         "Their address as who added an evidence item", "Replaced by their token address"),
    Kind("csv_import_mappings", "Saved CSV import column mappings they updated", CsvImportMapping,
         lambda i: i.email_match(CsvImportMapping.updated_by), replace(CsvImportMapping, emails=["updated_by"]),
         "Their address as who saved a column mapping", "Replaced by their token address"),
    Kind("csv_import_jobs", "CSV imports they ran", CsvImportJob,
         _csv_import_jobs_where,
         replace(CsvImportJob, _csv_import_jobs_where, emails=["actor_email"], text=["error_message"],
                 json_cols=["summary_json"], set_none=["payload_gzip"]),
         "Their link, address, and any address recorded in import summaries or errors",
         "Address replaced by their token and any stored upload payload cleared",
         ("id", "filename", "status", "total_rows", "created_count", "updated_count", "unchanged_count",
          "ambiguous_count", "error_count", "created_at", "completed_at")),
    Kind("reconciliation_queue", "Reconciliation queue items involving them", ReconciliationQueueItem,
         _reconciliation_queue_where,
         replace(ReconciliationQueueItem, emails=["resolved_by"], text=["incoming_label"],
                 json_cols=["incoming_payload"]),
         "Their address as who resolved a queue item, or in a queued incoming row",
         "Replaced by their token address",
         ("id", "source_kind", "status", "reason", "match_key", "created_at", "resolved_at", "resolved_by")),
    Kind("asset_do_not_merge", "Do-not-merge rules they created", AssetDoNotMerge,
         lambda i: or_(AssetDoNotMerge.created_by_id == i.person_id,
                       i.email_match(AssetDoNotMerge.created_by_email),
                       i.contains_email(AssetDoNotMerge.reason)),
         _scrub_dnm,
         "Their link, address, and any address in the reason on a do-not-merge rule",
         "Replaced by their token address",
         ("id", "asset_low_id", "asset_high_id", "created_at")),
    Kind("reconciliation_decisions", "Reconciliation decisions they recorded", ReconciliationDecision,
         lambda i: or_(ReconciliationDecision.reviewer_id == i.person_id,
                       i.email_match(ReconciliationDecision.reviewer_email),
                       i.contains_email(ReconciliationDecision.reason)),
         _scrub_decisions,
         "Their link, address, and any address in the reason on reconciliation decisions",
         "Replaced by their token address",
         ("id", "decision", "surviving_asset_id", "merged_asset_id", "rule_outcome", "created_at")),
    # Last: the person's own record, which every other kind's link points at.
    Kind("person", "The person", User, _person_where, _pseudonymise_person,
         "Name, email, department, description, notes, state in Microsoft 365",
         "Name and email replaced by their token, the rest emptied, switched off; the record stays so its links stay",
         ("id", "email", "display_name", "department", "description", "notes", "is_active", "created_at", "company_id",
          "entra_account_state", "entra_state_since", "entra_checked_at")),
)
