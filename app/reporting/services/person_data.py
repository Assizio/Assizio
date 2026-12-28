"""Person erasure and subject access: the reporting domain's kinds of record (issue #498;
app/platform/services/pseudonymise.py)."""
from __future__ import annotations

from sqlalchemy import or_

from app.models import (
    AlertList, AlertListPerson, AlertSend, CoverageAlert, CoverageAlertExclusion, CoverageAlertPerson, Dashboard, Report,
)
from app.platform.services.pseudonymise import Kind, delete_rows, replace


def _alert_where(model):
    return lambda i: or_(i.email_match(model.created_by), i.email_match(model.updated_by),
                         i.json_contains_email(model.recipients))


KINDS: tuple[Kind, ...] = (
    Kind("alert_sends", "Alert emails already sent", AlertSend, lambda i: i.email_match(AlertSend.address),
         delete_rows(AlertSend, lambda i: i.email_match(AlertSend.address)),
         "That an alert email reached their address in a run", "Deleted (a resume marker kept 60 days anyway)"),
    Kind("coverage_alerts", "Coverage gap alerts", CoverageAlert, _alert_where(CoverageAlert),
         replace(CoverageAlert, emails=["created_by", "updated_by"], json_cols=["recipients"]),
         "Typed recipient addresses, and their address as who made or changed an alert", "Replaced by their token address"),
    Kind("alert_lists", "Email alert lists", AlertList, _alert_where(AlertList),
         replace(AlertList, emails=["created_by", "updated_by"], json_cols=["recipients"]),
         "Typed recipient addresses, and their address as who made or changed a list", "Replaced by their token address"),
    Kind("coverage_alert_people", "Coverage alert recipients", CoverageAlertPerson,
         lambda i: CoverageAlertPerson.user_id == i.person_id,
         delete_rows(CoverageAlertPerson, lambda i: CoverageAlertPerson.user_id == i.person_id),
         "That they receive a coverage alert", "Deleted: an erased person receives nothing"),
    Kind("alert_list_people", "Email alert recipients", AlertListPerson,
         lambda i: AlertListPerson.user_id == i.person_id,
         delete_rows(AlertListPerson, lambda i: AlertListPerson.user_id == i.person_id),
         "That they receive an email alert list", "Deleted: an erased person receives nothing"),
    Kind("coverage_exclusions", "Coverage exclusions", CoverageAlertExclusion,
         lambda i: i.email_match(CoverageAlertExclusion.created_by),
         replace(CoverageAlertExclusion, emails=["created_by"]), "Their address as who excluded an asset",
         "Replaced by their token address"),
    Kind("reports", "Saved reports they own", Report, lambda i: Report.owner_id == i.person_id, lambda db, i: 0,
         "Reports they made", "Handed to the administrator who erases them before this step (as a delete does); none are left in their name",
         ("id", "name", "record_type", "shared", "created_at")),
    Kind("dashboards", "Dashboards", Dashboard,
         lambda i: or_(Dashboard.owner_id == i.person_id, i.email_match(Dashboard.updated_by)),
         lambda db, i: replace(Dashboard, emails=["updated_by"])(db, i),
         "Their own dashboard, and their address as who last changed one",
         "Their dashboard is handed over (or removed if the administrator has one) before this step; the address replaced",
         ("id", "owner_id", "updated_at", "updated_by")),
)
