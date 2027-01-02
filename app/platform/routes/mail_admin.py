"""Admin page for email settings (/admin/email): how to send, sender, SMTP, Microsoft 365.

The page is a form over app/platform/services/mail.py and nothing else: the service owns validation,
encryption, storage, audit and sending. This module reads the form, calls the service,
commits or rolls back, and renders. The SMTP password and the Graph client secret are
write-only: they are never re-filled and never shown, in a page or in an error re-render.
Task E2 (docs/EMAIL-SPEC.md) adds the wording and send-log routes to this same router.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import Date, case, cast
from sqlalchemy.orm import Session

from app import security
from app.models import Company, EmailLog, User
from app.platform.services import admin_lists, branding, entitlements, mail, site
from app.register.services.list_filters import Column, Field
from app.platform.services.form_errors import FieldError, fields, keyed
from app.templating import render
from app.deps import form_fields, get_db, user_dep

# Every state-changing route in this module needs the session CSRF token.
router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/email"

# Keep the native select readable on narrow screens. The summary has room for the full labels.
EDIT_SECURITY_LABELS = {
    **mail.SMTP_SECURITY_LABELS,
    mail.SECURITY_TLS: f"Implicit TLS (usually {mail.DEFAULT_PORTS[mail.SECURITY_TLS]})",
    mail.SECURITY_NONE: "None (internal relay, no login)",
}

# The text fields the form edits; the SMTP password and the Graph client secret are
# deliberately absent (write-only).
TEXT_FIELDS = ("from_address", "from_name", "smtp_host", "smtp_port", "smtp_username",
               "graph_tenant_id", "graph_client_id")


def _ticked(form: dict[str, str], name: str) -> bool:
    """A checkbox exactly as mail.save reads it: a missing box is off."""
    return (form.get(name) or "").strip().lower() in {"1", "on", "true", "yes"}


def _values(config: mail.MailConfig, submitted: dict[str, str] | None = None) -> dict[str, object]:
    """The values the form shows: the stored settings, or a rejected submission's text and boxes."""
    values: dict[str, object] = {
        "transport": config.transport,
        "from_address": config.from_address,
        "from_name": config.from_name,
        "smtp_host": config.smtp_host,
        "smtp_port": config.smtp_port,
        "smtp_security": config.smtp_security,
        "smtp_username": config.smtp_username,
        "clear_smtp_password": False,
        "graph_tenant_id": config.graph_tenant_id,
        "graph_client_id": config.graph_client_id,
    }
    if submitted is None:
        return values
    for key in TEXT_FIELDS:
        if key in submitted:
            values[key] = submitted[key]
    transport = (submitted.get("transport") or "").strip()
    if transport in mail.transports():
        values["transport"] = transport
    security_choice = (submitted.get("smtp_security") or "").strip()
    if security_choice in mail.SMTP_SECURITY:
        values["smtp_security"] = security_choice
    values["clear_smtp_password"] = _ticked(submitted, "clear_smtp_password")
    return values


EMAIL_ERROR_FIELDS = (
    ("Choose how to send", "transport"), ("The address to send from", "from_address"),
    ("The sender name", "from_name"), ("The mail server must", "smtp_host"),
    ("The mail server address", "smtp_host"), ("The port must", "smtp_port"),
    ("Choose how to secure", "smtp_security"), ("Choose STARTTLS", "smtp_security"),
    ("A connection without encryption", "smtp_security"), ("The mail server user name", "smtp_username"),
    ("Either enter a new password", "smtp_password"), ("The password", "smtp_password"),
    ("The directory (tenant)", "graph_tenant_id"), ("The application (client)", "graph_client_id"),
    ("The client secret", "graph_client_secret"),
)


def _page(request: Request, db: Session, *, submitted: dict[str, str] | None = None,
          errors: list[str] | None = None, address_value: str | None = None,
          address_errors: list[str] | None = None, template: str | None = None):
    """Render the settings page from the stored settings, or from a submission that was refused.

    ``register_address`` (2.17.0) is the stored register address; ``register_address_value`` what the
    field shows (a refused submission's text); ``register_address_errors`` that form's own messages.
    """
    config = mail.load(db)
    stored = site.register_address(db)
    # DDR-017: the summary reads the saved settings; a refused change re-renders its own edit page.
    template = template or ("admin_email_address.html" if address_errors else
                            "admin_email_edit.html" if errors else "admin_email.html")
    return render(
        request, template, nav="email",
        config=config, values=_values(mail.preferences(db), submitted), errors=errors or [],
        # A refused field must remain reachable even when a different method is selected.
        invalid_methods={name.split("_")[0] for name in fields(errors or [])},
        missing=mail.missing(config),
        transports=mail.transports(), transport_labels=mail.TRANSPORT_LABELS,
        securities=mail.SMTP_SECURITY,
        security_labels=EDIT_SECURITY_LABELS if template == "admin_email_edit.html" else mail.SMTP_SECURITY_LABELS,
        register_address=stored,
        register_address_value=stored if address_value is None else address_value,
        register_address_errors=address_errors or [],
        https_only=request.app.state.settings.session_https_only,
    )


@router.get("/admin/email")
def email_page(request: Request, db: Session = Depends(get_db),
               user: User = Depends(user_dep("admin"))):
    """The email settings, filled from what is stored."""
    return _page(request, db)


@router.get("/admin/email/edit")
def email_edit_page(request: Request, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin"))):
    """DDR-017: the one form that changes the email settings."""
    return _page(request, db, template="admin_email_edit.html")


@router.get("/admin/email/register-address")
def register_address_page(request: Request, db: Session = Depends(get_db),
                          user: User = Depends(user_dep("admin"))):
    """DDR-017: the one form that changes the register address."""
    return _page(request, db, template="admin_email_address.html")


@router.post("/admin/email")
def save_email(request: Request, db: Session = Depends(get_db),
               user: User = Depends(user_dep("admin")),
               form: dict[str, str] = Depends(form_fields)):
    """Apply the form through the mail service: commit and redirect, or roll back and
    re-render with the service's messages and the submitted values (never a secret)."""
    errors = mail.save(db, request.app.state.settings.encryption_key, form, user.email)
    if errors:
        db.rollback()
        return _page(request, db, submitted=form, errors=[keyed(e, EMAIL_ERROR_FIELDS) for e in errors])
    db.commit()
    request.session["flash"] = "Email settings saved."
    return RedirectResponse(PAGE, status_code=303)


@router.post("/admin/email/register-address")
def save_register_address(request: Request, db: Session = Depends(get_db),
                          user: User = Depends(user_dep("admin")),
                          form: dict[str, str] = Depends(form_fields)):
    """Store the register's address (2.17.0) used for links in emails: commit and redirect, or re-render."""
    value = (form.get("register_address") or "").strip()
    errors = site.save_register_address(db, value, request.app.state.settings.session_https_only, user.email)
    if errors:
        db.rollback()
        return _page(request, db, address_value=value[:300], address_errors=[FieldError(e, "register_address") for e in errors])
    db.commit()
    request.session["flash"] = "Register address saved." if value else "Register address cleared."
    return RedirectResponse(PAGE, status_code=303)


@router.post("/admin/email/test")
def send_test_email(request: Request, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin")),
                    form: dict[str, str] = Depends(form_fields)):
    """Send the test email (to the signed-in admin when ``to`` is blank) and commit whatever
    happened: a send that reached a mail server left a log row, and failures are kept too."""
    to = (form.get("to") or "").strip() or user.email
    transport = mail.load(db).transport
    result = mail.send_test(db, request.app.state.settings.encryption_key, to, user,
                            branding.for_request(request))
    db.commit()
    if result.ok:
        flash = f"Test email sent to {to}. Check that it arrived."
        if transport == mail.TRANSPORT_GRAPH:
            flash += " Microsoft accepted it for delivery."
    else:
        flash = f"The test email was not sent: {result.error}"
    request.session["flash"] = flash
    return RedirectResponse(PAGE, status_code=303)


# --------------------------------------------------------------- task E2: email wording, send log

TEMPLATES_PAGE = PAGE + "/templates"
LOG_PAGE = PAGE + "/log"
PER_PAGE = 50  # rows per page of the send log
RESET_CONFIRM = "Go back to the built-in wording for this email?"
SAMPLE_SENT_AT = "27 Nov 2026 10:00 UTC"  # a fixed sample time, so the preview does not move


def _edit_url(key: str) -> str:
    """The edit page of one built-in email."""
    return f"{TEMPLATES_PAGE}/{key}"


# The emails of the email and coverage gap alerts, which come with Assizio Intelligence (#1006).
ALERT_EMAILS = frozenset({"coverage_gaps", "alert_digest", "owner_digest"})


def _offered(key: str) -> bool:
    return key not in ALERT_EMAILS or entitlements.active_can_read(entitlements.INTELLIGENCE)


def _built_in_email(key: str) -> mail.EmailTemplate:
    """The built-in email with this key; the keys come from the service and are never created here."""
    template = mail.TEMPLATES.get(key)
    if template is None or not _offered(key):
        raise HTTPException(404, "No such email")
    return template


def _preview(request: Request, db: Session, user: User, key: str) -> mail.Message:
    """What this email would say now: the email's own example lines (samples, never sent),
    plus the signed-in admin's name and a fixed time."""
    template = _built_in_email(key)
    values = dict(template.samples)
    values["sender_name"] = user.display_name or user.email
    values["sent_at"] = SAMPLE_SENT_AT
    return mail.build_message(db, key, user.email, values, branding.for_request(request))


@router.get("/admin/email/templates")
def email_templates_page(request: Request, db: Session = Depends(get_db),
                         user: User = Depends(user_dep("admin"))):
    """Every built-in email, said plainly, with whether an admin has changed its wording."""
    emails = [{"key": entry.key, "name": entry.name, "description": entry.description,
               "customised": mail.template_text(db, entry.key).customised}
              for entry in mail.TEMPLATES.values() if _offered(entry.key)]
    return render(request, "admin_email_templates.html", nav="email", emails=emails)


def _template_page(request: Request, db: Session, user: User, template: mail.EmailTemplate, *,
                   submitted: tuple[str, str] | None = None, errors: list[str] | None = None):
    """One email's wording form: the wording in use, or the text of a submission that was refused."""
    words = mail.template_text(db, template.key)
    subject, body = submitted if submitted is not None else (words.subject, words.body)
    preview = _preview(request, db, user, template.key)
    return render(
        request, "admin_email_template_form.html", nav="email",
        template=template, subject=subject, body=body, customised=words.customised,
        placeholders=mail.allowed_placeholders(template), placeholder_help=mail.PLACEHOLDER_HELP,
        max_subject=mail.MAX_SUBJECT_LENGTH, max_body=mail.MAX_BODY_LENGTH,
        preview_subject=preview.subject, preview_text=preview.text,
        errors=errors or [], reset_confirm=RESET_CONFIRM,
    )


@router.get("/admin/email/templates/{key}")
def email_template_page(key: str, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin"))):
    """The wording of one built-in email: its placeholders, the built-in text, and a filled preview."""
    return _template_page(request, db, user, _built_in_email(key))


# Opening words of the wording errors about one field; the placeholder and control character errors are about
# both fields and stay in the summary only.
TEMPLATE_ERROR_FIELDS = (("The subject cannot", "subject"), ("The subject is longer", "subject"),
                         ("The subject must", "subject"), ("The text cannot", "body"), ("The text is longer", "body"))


@router.post("/admin/email/templates/{key}")
def save_email_template(key: str, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin")),
                        form: dict[str, str] = Depends(form_fields)):
    """Save the wording through the service: commit and redirect, or re-render the submission."""
    template = _built_in_email(key)
    subject, body = form.get("subject", ""), form.get("body", "")
    errors = [keyed(e, TEMPLATE_ERROR_FIELDS) for e in mail.save_template(db, key, subject, body, user.email)]
    if errors:
        db.rollback()
        return _template_page(request, db, user, template, submitted=(subject, body), errors=errors)
    db.commit()
    request.session["flash"] = "Wording saved."
    return RedirectResponse(_edit_url(key), status_code=303)


@router.post("/admin/email/templates/{key}/reset")
def reset_email_template(key: str, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(user_dep("admin"))):
    """Back to the built-in wording for one email; the audit entry is written by the service."""
    _built_in_email(key)
    was_customised = mail.reset_template(db, key, user.email)
    db.commit()  # also when nothing changed: an empty commit is harmless and keeps the session clean
    request.session["flash"] = ("Back to the built-in wording." if was_customised
                                else "Already the built-in wording.")
    return RedirectResponse(_edit_url(key), status_code=303)


def _log_entry(row: EmailLog) -> dict:
    """One log row as the page shows it (the email's name while its key is still a built-in one)."""
    template = mail.TEMPLATES.get(row.template_key)
    return {"when": row.created_at.strftime("%d %b %Y %H:%M"), "recipient": row.recipient,
            "email": template.name if template else row.template_key, "subject": row.subject,
            "how": mail.TRANSPORT_LABELS.get(row.transport, row.transport),
            "result": "Sent" if row.status == mail.STATUS_SENT else "Failed",
            "error": row.error or ""}


@router.get("/admin/email/log")
def email_log_page(request: Request, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("admin"))):
    """The legacy register log has no company binding. Never infer it from the recipient."""
    if db.query(Company.id).limit(2).all() != [(user.company_id,)]:
        raise HTTPException(403, "This email log cannot separate companies.")
    key = "admin_email_log"
    params, options = admin_lists.settings(db, user, key, LOG_PAGE, request.query_params)
    mail.purge_log(db)  # the service keeps one year; do it once, so the total shown is the real one
    db.commit()  # a GET that deleted rows must keep the deletion (#405)
    names = {k: template.name for k, template in mail.TEMPLATES.items()}
    fields = [
        Field("when", "When (UTC)", "date", cast(EmailLog.created_at, Date)),
        Field("recipient", "Recipient", "text", EmailLog.recipient),
        Field("email", "Email", "text", case(names, value=EmailLog.template_key, else_=EmailLog.template_key)),
        Field("subject", "Subject", "text", EmailLog.subject),
        Field("how", "How", "choice", EmailLog.transport, tuple(mail.TRANSPORT_LABELS.items())),
        Field("result", "Result", "choice", EmailLog.status, ((mail.STATUS_SENT, "Sent"), (mail.STATUS_FAILED, "Failed"))),
        Field("error", "Error", "text", EmailLog.error),
    ]
    columns = [Column(f.key, f.label, f.key == "when") for f in fields]
    query = db.query(EmailLog).order_by(EmailLog.created_at.desc(), EmailLog.id.desc())
    rows, listing = admin_lists.page(query, key, LOG_PAGE, params, fields, columns, EmailLog.id,
                                     size=PER_PAGE, options=options)
    return render(request, "admin_email_log.html", nav="email", entries=[_log_entry(row) for row in rows], **listing)
