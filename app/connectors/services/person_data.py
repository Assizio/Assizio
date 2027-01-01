"""Person erasure and subject access: the connectors' kinds of record (issue #498; app/platform/services/pseudonymise.py).

A source record is the latest raw record a tool reported for one thing. It names a person only inside the payload, mostly
as the primary user's address (``assigned_user_email``). Records are found by the person's addresses and Entra object
ids; a payload that holds only a display name is not found.
"""
from __future__ import annotations

from sqlalchemy import or_

from app.connectors.services import directory_privacy
from app.models import (
    CollectorUploadPage,
    IntegrationRun,
    SoftwareDecision,
    SoftwareDecisionHistory,
    SoftwareMapping,
    SourceRecord,
)
from app.platform.services.pseudonymise import Ident, Kind, replace


def _software_decision_where(i: Ident):
    return or_(
        SoftwareDecision.reviewer_id == i.person_id,
        i.email_match(SoftwareDecision.decided_by),
        i.contains_email(SoftwareDecision.decided_by),
        i.name_match(SoftwareDecision.decided_by),
        i.contains_email(SoftwareDecision.notes),
        i.contains_email(SoftwareDecision.conditions),
    )


def _software_decision_history_where(i: Ident):
    return or_(
        SoftwareDecisionHistory.reviewer_id == i.person_id,
        i.email_match(SoftwareDecisionHistory.reviewer_name),
        i.contains_email(SoftwareDecisionHistory.reviewer_name),
        i.name_match(SoftwareDecisionHistory.reviewer_name),
        i.contains_email(SoftwareDecisionHistory.notes),
        i.contains_email(SoftwareDecisionHistory.conditions),
    )


KINDS: tuple[Kind, ...] = (
    *directory_privacy.KINDS,
    Kind("software_mappings", "Software identity reviews", SoftwareMapping,
         lambda i: i.email_match(SoftwareMapping.actor),
         replace(SoftwareMapping, emails=["actor"]),
         "Their address as the reviewer of a software identity",
         "Replace the reviewer address with their token and keep the decision history",
         ("id", "company_id", "kind", "actor", "changed_at")),
    Kind("software_decisions", "Software catalogue decisions", SoftwareDecision,
         _software_decision_where,
         replace(
             SoftwareDecision,
             emails=["decided_by"],
             names=["decided_by"],
             text=["decided_by", "notes", "conditions"],
         ),
         "Reviewer link, decider address or name, and any address in decision notes or conditions",
         "Addresses and matching typed names replaced by their token; the decision and product stay as evidence",
         ("id", "company_id", "product", "title", "decision", "reviewer_id", "decided_by", "decided_at", "notes", "conditions")),
    Kind("software_decision_history", "Software decision history", SoftwareDecisionHistory,
         _software_decision_history_where,
         replace(
             SoftwareDecisionHistory,
             emails=["reviewer_name"],
             names=["reviewer_name"],
             text=["reviewer_name", "notes", "conditions"],
         ),
         "Reviewer link, reviewer address or name, and any address in review notes or conditions",
         "Addresses and matching typed names replaced by their token; the review history stays as evidence",
         ("id", "decision_id", "stage", "decision", "reviewer_id", "reviewer_name", "notes", "conditions", "recorded_at")),
    Kind("source_records", "Records reported by connected tools", SourceRecord,
         lambda i: i.json_contains_email(SourceRecord.payload),
         replace(SourceRecord, lambda i: i.json_contains_email(SourceRecord.payload), tied_json=["payload"]),
         "Their address (the primary user of a device) inside a tool's raw record",
         "Their address and name inside the payload replaced by their token",
         ("id", "source", "external_id", "asset_id", "payload", "synced_at")),
    Kind("collector_pages", "Pages uploaded by an on-site collector", CollectorUploadPage,
         lambda i: i.json_contains_email(CollectorUploadPage.items),
         replace(CollectorUploadPage, json_cols=["items"]),
         "Their address inside an upload that has not finished (deleted when the upload ends)",
         "Their address replaced by their token", ("id", "upload_id", "page_no", "items")),
    Kind("integration_runs", "Connector run errors", IntegrationRun, lambda i: i.contains_email(IntegrationRun.error),
         replace(IntegrationRun, text=["error"]), "Their address inside an error message", "Replaced by their token address",
         ("id", "integration_id", "started_at", "status", "error")),
)
