"""Person erasure and subject access: the Microsoft 365 kinds of record (issue #498;
app/platform/services/pseudonymise.py).

Assizio Identity writes most of these rows, but the tables are Core's (app/m365/models.py) and the rows stay when a
register goes back to Core. Core therefore covers every kind itself, with or without the commercial package (#1005).
"""
from __future__ import annotations

from sqlalchemy import and_, case, func, inspect, null, or_, update

from app.models import (
    Asset, DirectoryAccount, DirectoryApp, DirectoryAppAssignment, DirectoryRoleAssignment, ExchangeWorkerJob, LicenceHolder,
    Mailbox, PersonDirectoryLink, SharePointSite, SharePointSiteMember,
)
from app.platform.services.pseudonymise import Ident, Kind, delete_rows, own_mailbox, replace


def _oid(column):
    return lambda i: func.lower(column).in_(i.object_ids or ("",))


def _theirs(model, i: Ident):
    """An account or licence row of theirs: linked to them, theirs by object id, or at their address and linked to nobody.
    An address can be given to someone else later, so a row linked to another person is never found by address."""
    return or_(model.user_id == i.person_id, _oid(model.entra_object_id)(i),
               and_(model.user_id.is_(None), i.email_match(model.email)))


def _holder_where(i: Ident):
    return _theirs(LicenceHolder, i)


def _account_where(i: Ident):
    return _theirs(DirectoryAccount, i)


DELEGATE_LISTS = {"full_access": "Full Access", "send_as": "Send As", "send_on_behalf": "Send on Behalf"}
MAILBOX_ADDRESSES = ("user_principal_name", "primary_smtp")


def _own_mailbox(i: Ident):
    return own_mailbox(i.person_id, i.emails, i.names, i.object_ids)


def _at_their_address(i: Ident, column: str):
    """Their address on a mailbox that is not linked to somebody else."""
    return and_(or_(Mailbox.person_id.is_(None), Mailbox.person_id == i.person_id), i.email_match(getattr(Mailbox, column)))


def _delegate(i: Ident):
    """In a mailbox's delegate lists, which hold names as Exchange gives them: an address, or a display name on its own
    (matched only when no other person, account or mailbox has that name)."""
    return or_(*(i.listed(getattr(Mailbox, column)) for column in DELEGATE_LISTS))


def _mailbox_where(i: Ident):
    return or_(_own_mailbox(i), *(_at_their_address(i, column) for column in MAILBOX_ADDRESSES), _delegate(i))


def _mailbox_export(i: Ident) -> dict:
    """Their own mailbox in full. Of anyone else's, only which lists they are in: its name, address and other delegates
    belong to other people."""
    own = _own_mailbox(i)
    columns = {c: case((own, getattr(Mailbox, c)), else_=null()) for c in inspect(Mailbox).columns.keys() if c != "id"}
    return {**columns, **{f"their_access_{c}": case((i.listed(getattr(Mailbox, c)), label), else_="")
                          for c, label in DELEGATE_LISTS.items()}}


def _mailbox_scrub(db, i: Ident) -> int:
    def run(statement) -> int:
        return db.execute(statement.execution_options(synchronize_session=False)).rowcount or 0

    n = 0
    own = db.query(Mailbox.asset_id, Mailbox.display_name).filter(_own_mailbox(i), Mailbox.asset_id.isnot(None)).all()
    for asset_id, called in own:  # the mailbox's own asset is named after the mailbox
        asset = db.get(Asset, asset_id)
        if asset is not None:
            name = i.token_name if called and asset.name == called else i.swap_text(asset.name, True)
            if name != asset.name:
                n += run(update(Asset).where(Asset.id == asset_id).values(name=name, updated_at=Asset.updated_at))
    lists = [getattr(Mailbox, column) for column in DELEGATE_LISTS]
    for box_id, *held in db.query(Mailbox.id, *lists).filter(_delegate(i)).all():
        n += run(update(Mailbox).where(Mailbox.id == box_id).values(
            {column: [i.swap_entry(v) for v in entries] if isinstance(entries, list) else entries
             for column, entries in zip(DELEGATE_LISTS, held)}))
    # The object id is their account's: a token that is still unique per mailbox replaces it. In one statement with the
    # name, because an unlinked mailbox is found by its object id and name, and before the addresses, for the same reason.
    n += run(update(Mailbox).where(_own_mailbox(i)).values(
        display_name=i.token_name, object_id=func.concat("erased-", i.ref, "-", Mailbox.id)))
    for column in MAILBOX_ADDRESSES:
        n += run(update(Mailbox).where(_at_their_address(i, column)).values({column: i.token_email}))
    return n


def _site_where(i: Ident):
    return i.json_contains_email(SharePointSite.owner_object_ids)


KINDS: tuple[Kind, ...] = (
    Kind("directory_accounts", "Microsoft 365 accounts", DirectoryAccount, _account_where,
         delete_rows(DirectoryAccount, _account_where),
         "Their directory account(s): name, address, object id, state and sign-in times",
         "Deleted (a snapshot; the next import lists the account again until it is removed in Microsoft 365)"),
    Kind("directory_links", "Hand-linked Microsoft 365 accounts", PersonDirectoryLink,
         lambda i: PersonDirectoryLink.person_id == i.person_id,
         delete_rows(PersonDirectoryLink, lambda i: PersonDirectoryLink.person_id == i.person_id),
         "Directory accounts an admin linked to them, with who linked them", "Deleted"),
    Kind("directory_roles", "Microsoft 365 admin roles", DirectoryRoleAssignment,
         _oid(DirectoryRoleAssignment.principal_object_id),
         delete_rows(DirectoryRoleAssignment, _oid(DirectoryRoleAssignment.principal_object_id)),
         "Directory roles held by their accounts (by object id)", "Deleted"),
    Kind("directory_app_assignments", "Apps assigned to their accounts", DirectoryAppAssignment,
         _oid(DirectoryAppAssignment.principal_object_id),
         delete_rows(DirectoryAppAssignment, _oid(DirectoryAppAssignment.principal_object_id)),
         "Which enterprise apps their accounts are assigned to (by object id)", "Deleted"),
    Kind("licence_holders", "Microsoft 365 licences held", LicenceHolder, _holder_where,
         delete_rows(LicenceHolder, _holder_where),
         "Which licences their accounts hold, with the name and address Microsoft gave",
         "Deleted (a snapshot rebuilt by each import)"),
    Kind("mailboxes", "Mailboxes", Mailbox, _mailbox_where, _mailbox_scrub,
         "Their mailbox (name, sign-in name, address), and their address or name in other mailboxes' delegate lists",
         "Name and addresses replaced by their token; the mailbox asset's name too; their own entries in delegate lists "
         "swapped", ("id",), _mailbox_export),
    Kind("directory_app_owners", "Enterprise app owners", DirectoryApp,
         lambda i: i.json_contains_email(DirectoryApp.owner_object_ids),
         replace(DirectoryApp, json_cols=["owner_object_ids"]),
         "Their account's object id in an app's owner list", "Replaced by their token reference",
         ("id", "display_name", "owner_object_ids")),
    Kind("sharepoint_site_members", "SharePoint group membership", SharePointSiteMember,
         _oid(SharePointSiteMember.entra_object_id),
         delete_rows(SharePointSiteMember, _oid(SharePointSiteMember.entra_object_id)),
         "Which site groups their accounts belong to (by object id)", "Deleted"),
    Kind("sharepoint_site_owners", "SharePoint site owners", SharePointSite, _site_where,
         replace(SharePointSite, json_cols=["owner_object_ids"]),
         "Their account's object id in a site's owner list", "Replaced by their token reference",
         ("id", "display_name", "web_url", "owner_object_ids")),
    # #856: the job's tenant, counts and message are about the mailboxes read, not the person, so they are not exported.
    Kind("exchange_worker_jobs", "Exchange imports they asked for", ExchangeWorkerJob,
         lambda i: i.email_match(ExchangeWorkerJob.requested_by),
         replace(ExchangeWorkerJob, emails=["requested_by"]),
         "Their address as the person who asked for an Exchange import, with the job's state and times",
         "Address replaced by the token; the job's state, times and counts stay",
         ("id", "status", "requested_by", "created_at", "claimed_at", "finished_at")),
)
