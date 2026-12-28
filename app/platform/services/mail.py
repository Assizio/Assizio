"""Email sending (2.3.0): settings, built-in emails, sending over SMTP or Microsoft Graph, send log.

Rules (FINAL; the admin pages call this module and never reimplement any of it):

- Settings are entered on Admin, Email and stored in app_settings under SETTINGS_KEY. The SMTP
  password and the Graph client secret are encrypted with ENCRYPTION_KEY (Fernet, like connector
  secrets) under their own keys, are write-only, and never appear in a page, a log row, an audit
  entry or an error message.
- A hosted register defaults to managed email. Its sender, relay and credential come from operator
  configuration. An explicit organisation preference takes precedence, including Off.
- "smtp": any mail server. Implicit TLS or STARTTLS, with the server's
  certificate verified against the system trust store; a plain connection is allowed only without
  a user name, so a password never crosses the network unencrypted. "graph": Microsoft 365 through
  Microsoft Graph ``POST /users/{mailbox}/sendMail`` with an app registration (client credentials,
  ``https://graph.microsoft.com/.default``). Graph answers 202 Accepted, which means accepted for
  delivery, not delivered. The organisation limits the app to the one sending mailbox in Exchange
  Online (docs/DEPLOY.md).
- Every email is one of the built-in emails in TEMPLATES. Admins may change each one's subject and
  text and reset it to the built-in wording. Wording uses ``{{ name }}`` placeholders from a fixed
  list per email; it is never run through Jinja, so an edited email cannot run code. Values put
  into a subject lose any line breaks. Each email goes out as plain text plus an HTML copy built
  from the escaped text, with the organisation's name and primary colour.
- Every attempt that reaches a mail server is logged in email_log (recipient, which email, subject,
  how, result, a short error). Nothing else of the email is kept. Rows older than
  LOG_RETENTION_DAYS are deleted whenever an email is logged, the log is read or the app starts.
- Functions flush and never commit; the caller commits (also after a failed send, so the log row
  is kept).
"""
from __future__ import annotations

import base64
import html
import ipaddress
import os
import re
import smtplib
import socket
import ssl
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from email.utils import format_datetime, make_msgid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from cryptography.fernet import InvalidToken
from sqlalchemy.orm import Session

from app.connectors import entra
from app.connectors.base import ConnectorError, HttpClient
from app.models import AppSetting, EmailLog, utcnow
from app.platform.services import app_settings, audit
from app.platform.services.sso import normalise_guid
from app.platform.services import keyring
from app import hosting
from app.product import DEFAULT_PRODUCT_NAME

SETTINGS_KEY = "mail"
TEMPLATES_KEY = "mail.templates"  # {template key: {"subject": str, "body": str}}: admin changes only
SMTP_PASSWORD_KEY = "mail.smtp_password"  # value: Fernet token
GRAPH_SECRET_KEY = "mail.graph_client_secret"  # value: Fernet token

TRANSPORT_MANAGED = "managed"
TRANSPORT_OFF = "off"
TRANSPORT_SMTP = "smtp"
TRANSPORT_GRAPH = "graph"
TRANSPORTS = (TRANSPORT_OFF, TRANSPORT_SMTP, TRANSPORT_GRAPH)
TRANSPORT_LABELS = {TRANSPORT_MANAGED: "Managed email", TRANSPORT_OFF: "Off", TRANSPORT_SMTP: "Mail server (SMTP)", TRANSPORT_GRAPH: "Microsoft 365 (Microsoft Graph)"}

SECURITY_STARTTLS = "starttls"
SECURITY_TLS = "tls"
SECURITY_NONE = "none"
SMTP_SECURITY = (SECURITY_STARTTLS, SECURITY_TLS, SECURITY_NONE)
SMTP_SECURITY_LABELS = {
    SECURITY_STARTTLS: "STARTTLS (usually port 587)",
    SECURITY_TLS: "TLS from the start (usually port 465)",
    SECURITY_NONE: "None (internal relay without a user name only)",
}
DEFAULT_PORTS = {SECURITY_STARTTLS: 587, SECURITY_TLS: 465, SECURITY_NONE: 25}

GRAPH_HOST = "graph.microsoft.com"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
SMTP_TIMEOUT_SECONDS = 20
GRAPH_TIMEOUT_SECONDS = 20
LOG_RETENTION_DAYS = 365
MAX_SECRET_LENGTH = 512
MAX_SUBJECT_LENGTH = 200
MAX_BODY_LENGTH = 10_000
MAX_NAME_LENGTH = 100
STATUS_SENT = "sent"
STATUS_FAILED = "failed"

# ASCII addresses only: no display names, no comments, no lists, nothing a header could split on.
_ADDRESS_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
_ANY_BRACES_RE = re.compile(r"\{\{(.*?)\}\}", re.S)
_COLOUR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_GRAPH_CODE_RE = re.compile(r"^[A-Za-z0-9_.]{1,80}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Anything that may not appear in a one-line header value: C0 controls, DEL, and the characters
# str.splitlines() treats as line ends (NEL, U+2028, U+2029). 2.12.0.
_ONE_LINE_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]+")


class MailError(Exception):
    """A send that could not happen. ``str(exc)`` is safe to show an admin: never a secret."""


# --------------------------------------------------------------------------- built-in emails
@dataclass(frozen=True)
class EmailTemplate:
    key: str
    name: str
    description: str
    subject: str
    body: str
    placeholders: tuple[str, ...]  # besides COMMON_PLACEHOLDERS
    # Example values for the wording page's preview (2.8.0); never sent.
    samples: tuple[tuple[str, str], ...] = ()


COMMON_PLACEHOLDERS = ("organisation", "product_name")
PLACEHOLDER_HELP = {
    "organisation": "The organisation's name from Admin, Branding.",
    "product_name": "The product name (always Assizio).",
    "sender_name": "The name of the admin who sent the test.",
    "sent_at": "The date and time it was sent (UTC).",
    "count": "How many assets the alert lists.",
    "gaps": "One line per asset: its tag and name, the tool that sees it, the tool it is missing from, and since when.",
    "grace_days": "The alert's grace period in days, from Admin, Coverage gap alerts.",
    "alert_name": "The coverage gap alert's name, from Admin, Coverage gap alerts.",
    "links": "A link to the asset list for each tool pair, when the register's address is set; otherwise empty.",
    "name": "The name of the person the email is for.",
    "link": "The single-use link to set a password. Keep it in the email: without it the invitation is useless.",
    "expires": "When the link stops working (UTC).",
    "inviter": "The name of the admin who sent the invitation.",
    "list_name": "The alert list's name, from Admin, Email alerts.",
    "sections": "One section per kind of item (warranty ending, renewals and so on), with one line per item: what it is, "
                "what is due and when, and the owner. Links are added when the register's address is set.",
    "links_note": "A sentence saying how to get links, when the register's address is not set; otherwise empty.",
    "event": "What happened to the account's authenticator app or recovery codes, in one sentence.",
    "reset_link": "The single-use link to choose a new password. Keep it in the email: without it the email is useless.",
    "when": "When it happened (UTC).",
}

TEMPLATES: dict[str, EmailTemplate] = {
    "test": EmailTemplate(
        key="test",
        name="Test email",
        description="Sent from Admin, Email to check that the settings work.",
        subject="Test email from {{ product_name }}",
        body=(
            "This is a test email from {{ product_name }} for {{ organisation }}.\n\n"
            "{{ sender_name }} sent it from Admin, Email on {{ sent_at }}. "
            "If you can read this, email sending works.\n"
        ),
        placeholders=("sender_name", "sent_at"),
    ),
    # 2.8.0: sent by services/coverage_alerts.run (app.cli coverage-alerts) to the addresses an
    # admin enters. gaps holds one line per asset; links one address per tool pair, or nothing.
    "coverage_gaps": EmailTemplate(
        key="coverage_gaps",
        name="Coverage gap alert",
        description="Sent when assets one tool sees are missing from another for longer than the grace period.",
        subject="Coverage gaps for {{ alert_name }}: {{ count }}",
        body=(
            "{{ product_name }} found assets that one tool sees and another does not, for longer than the "
            "grace period of {{ grace_days }} days. Alert: {{ alert_name }}. New gaps: {{ count }}.\n\n"
            "{{ gaps }}\n\n"
            "{{ links }}\n"
            "Each gap is listed once while it stays open. Exclude an asset from a tool on its page, or "
            "change the alert's tool pairs, assets and recipients under Admin, Coverage gap alerts.\n"
        ),
        placeholders=("count", "gaps", "grace_days", "links", "alert_name"),
        samples=(
            ("alert_name", "Infrastructure"),
            ("count", "2"),
            ("gaps", "VM-000102 build-agent-07: in vCenter, not in Tenable (in vCenter since 20 Nov 2026)\n"
                     "HW-000231 file02: in Configuration Manager, not in Defender (in Configuration Manager since 18 Nov 2026)"),
            ("grace_days", "7"),
            ("links", "In vCenter, not in Tenable: https://assets.example.org/assets?seen_by=vcenter&not_seen_by=tenable\n"),
        ),
    ),
    # 2.16.0: sent by services/invitations.send when an admin invites a person to set their own password.
    # The link is a secret: the send log keeps the subject only, never the body.
    "invitation": EmailTemplate(
        key="invitation",
        name="Invitation",
        description="Sent when an admin invites someone to set their own password.",
        subject="Your {{ product_name }} account",
        body=(
            "Hello {{ name }},\n\n"
            "{{ inviter }} has set up an account for you in {{ product_name }} for {{ organisation }}. "
            "Choose your password here:\n\n"
            "{{ link }}\n\n"
            "The link works once and stops working on {{ expires }}. If you did not expect this email, "
            "you can ignore it.\n"
        ),
        placeholders=("name", "link", "expires", "inviter"),
        samples=(("name", "Ann Example"), ("link", "https://assets.example.org/invite/example-link"),
                 ("expires", "02 Dec 2026 09:00 UTC"), ("inviter", "Sam Admin")),
    ),
    # 2.17.0: sent by services/email_alerts.run (app.cli email-alerts or Run now) to the addresses and people an
    # alert list names. sections holds the whole list; links_note is empty when the register address is set.
    "alert_digest": EmailTemplate(
        key="alert_digest",
        name="Email alert",
        description="Sent for an alert list under Admin, Email alerts to the addresses and people it names.",
        subject="{{ list_name }}: {{ count }}",
        body=(
            "{{ product_name }} alert list \"{{ list_name }}\" for {{ organisation }}. Items: {{ count }}.\n\n"
            "{{ sections }}\n\n"
            "{{ links_note }}\n"
            "Everything still due is listed each time this alert goes. Admins change what it covers, who gets it "
            "and when under Admin, Email alerts.\n"
        ),
        placeholders=("list_name", "count", "sections", "links_note"),
        samples=(
            ("list_name", "Warranties and renewals"),
            ("count", "2"),
            ("sections", "Warranty ending (1)\n- HW-000102 build-agent-07: warranty ends 12 Jan 2027 (owner: Ann Example)\n\n"
                         "Contract renewals (1)\n- Antivirus licences: notice due by 1 Dec 2026 (ends 1 Mar 2027) "
                         "(owner: Sam Admin)"),
            ("links_note", ""),
        ),
    ),
    # 2.19.0: sent by services/password_reset.send_later to an account that asked for a reset. The link is a
    # secret: the send log keeps the subject only, never the body.
    "password_reset": EmailTemplate(
        key="password_reset",
        name="Password reset",
        description="Sent when someone asks for a password reset link on the sign-in page.",
        subject="Reset your {{ product_name }} password",
        body=(
            "Hello {{ name }},\n\n"
            "Someone asked to reset the password of your {{ product_name }} account for {{ organisation }}. "
            "To choose a new password, open this link:\n\n"
            "{{ reset_link }}\n\n"
            "The link works once and stops working at {{ expires }}. If you did not ask for this, you can ignore "
            "this email: your password stays as it is.\n"
        ),
        placeholders=("name", "reset_link", "expires"),
        samples=(("name", "Ann Example"), ("reset_link", "https://assets.example.org/password/reset/example-link"),
                 ("expires", "29 Nov 2026 09:30 UTC")),
    ),
    # 2.19.0: sent by services/password_reset.notify_changed after a password was reset from a link.
    "password_changed": EmailTemplate(
        key="password_changed",
        name="Password changed",
        description="Sent after a password was reset from an emailed link.",
        subject="Your {{ product_name }} password was changed",
        body=(
            "Hello {{ name }},\n\n"
            "The password of your {{ product_name }} account for {{ organisation }} was changed at {{ when }} from a "
            "reset link. Other sessions were signed out.\n\n"
            "If this was not you, tell an administrator straight away.\n"
        ),
        placeholders=("name", "when"),
        samples=(("name", "Ann Example"), ("when", "29 Nov 2026 09:05 UTC")),
    ),
    # 2.18.0: sent by services/local_mfa.notify when an authenticator app is set up or removed, new recovery codes
    # are made, or a recovery code is used. It never holds a code or a secret.
    "mfa_notice": EmailTemplate(
        key="mfa_notice",
        name="Authenticator app notice",
        description="Sent to a person when their authenticator app or recovery codes change, or a recovery code is used.",
        subject="Your {{ product_name }} sign-in has changed",
        body=(
            "Hello {{ name }},\n\n"
            "{{ event }}\n"
            "When: {{ when }}.\n\n"
            "If this was you, there is nothing to do. If it was not, tell an administrator of {{ product_name }} "
            "for {{ organisation }} straight away.\n"
        ),
        placeholders=("name", "event", "when"),
        samples=(("name", "Ann Example"), ("event", "An authenticator app was set up for your account."),
                 ("when", "29 Nov 2026 09:00 UTC")),
    ),
    # 2.17.0: the same alert for an owner, holding only the items they own personally or through a team.
    "owner_digest": EmailTemplate(
        key="owner_digest",
        name="Email alert for an owner",
        description="Sent for an alert list to each owner, listing only the items they own.",
        subject="Your items due: {{ count }}",
        body=(
            "Hello {{ name }},\n\n"
            "These items you own in {{ product_name }} for {{ organisation }} are due or overdue. Items: {{ count }}.\n\n"
            "{{ sections }}\n\n"
            "You get this because an admin chose to send this alert to owners. Ask an admin if an item is not yours.\n"
        ),
        placeholders=("name", "count", "sections"),
        samples=(
            ("name", "Ann Example"),
            ("count", "1"),
            ("sections", "Owner confirmations missed (1)\n- HW-000231 file02: owner confirmation overdue since "
                         "3 Nov 2026 (owner: Ann Example)"),
        ),
    ),
}


# 2.50.0 (#110): emails only our support accounts receive. They are not built-in emails an organisation's admin can
# reword (they never appear on Admin, Email, Wording), and stored wording never applies to them.
INTERNAL_TEMPLATES: dict[str, EmailTemplate] = {
    "job_failed": EmailTemplate(
        key="job_failed",
        name="Scheduled job failed",
        description="Sent to support accounts when a scheduled job fails.",
        subject="{{ organisation }}: scheduled job {{ job }} failed",
        body=(
            "The scheduled job {{ job }} on {{ organisation }}'s register failed at {{ when }} "
            "with exit code {{ exit_code }}.\n\n"
            "Summary: {{ summary }}\n\n"
            "The server's journal has the details.\n"
        ),
        placeholders=("job", "when", "exit_code", "summary"),
    ),
}


def allowed_placeholders(template: EmailTemplate) -> tuple[str, ...]:
    return COMMON_PLACEHOLDERS + template.placeholders


@dataclass(frozen=True)
class TemplateText:
    subject: str
    body: str
    customised: bool


def template_text(db: Session, key: str) -> TemplateText:
    """The wording in use for a built-in email: the admin's version, or the built-in one."""
    if key in INTERNAL_TEMPLATES:
        internal = INTERNAL_TEMPLATES[key]
        return TemplateText(internal.subject, internal.body, False)
    template = TEMPLATES[key]
    stored = app_settings.get(db, TEMPLATES_KEY, {}) or {}
    entry = stored.get(key) if isinstance(stored, dict) else None
    if isinstance(entry, dict) and isinstance(entry.get("subject"), str) and isinstance(entry.get("body"), str):
        if not template_problems(template, entry["subject"], entry["body"]):
            return TemplateText(entry["subject"], entry["body"], True)
    return TemplateText(template.subject, template.body, False)


def template_problems(template: EmailTemplate, subject: str, body: str) -> list[str]:
    """What is wrong with an edited subject and text (empty when it can be saved)."""
    problems: list[str] = []
    if not subject.strip():
        problems.append("The subject cannot be empty.")
    if len(subject) > MAX_SUBJECT_LENGTH:
        problems.append(f"The subject is longer than {MAX_SUBJECT_LENGTH} characters.")
    if "\r" in subject or "\n" in subject:
        problems.append("The subject must be on one line.")
    if not body.strip():
        problems.append("The text cannot be empty.")
    if len(body) > MAX_BODY_LENGTH:
        problems.append(f"The text is longer than {MAX_BODY_LENGTH} characters.")
    if _CONTROL_RE.search(subject) or _CONTROL_RE.search(body):
        problems.append("The subject or text contains control characters.")
    allowed = set(allowed_placeholders(template))
    unknown: list[str] = []
    for text in (subject, body):
        for inner in _ANY_BRACES_RE.findall(text):
            name = inner.strip()
            if name not in allowed and name not in unknown:
                unknown.append(name)
    if unknown:
        shown = ", ".join("{{ %s }}" % name[:40] for name in unknown)
        problems.append(f"Unknown placeholders: {shown}. This email can use: "
                        + ", ".join("{{ %s }}" % name for name in allowed_placeholders(template)) + ".")
    return problems


def save_template(db: Session, key: str, subject: str, body: str, actor: str) -> list[str]:
    """Store an admin's wording for one email. Returns problems; on none it has audited and flushed."""
    template = TEMPLATES[key]
    body = body.replace("\r\n", "\n")
    problems = template_problems(template, subject, body)
    if problems:
        return problems
    stored = app_settings.get(db, TEMPLATES_KEY, {}) or {}
    stored = stored if isinstance(stored, dict) else {}
    if subject == template.subject and body == template.body:
        stored.pop(key, None)
    else:
        stored[key] = {"subject": subject, "body": body}
    app_settings.set(db, TEMPLATES_KEY, stored, actor, f"Changed the wording of the email \"{template.name}\"")
    return []


def reset_template(db: Session, key: str, actor: str) -> bool:
    """Go back to the built-in wording. Returns False when it was not customised."""
    template = TEMPLATES[key]
    stored = app_settings.get(db, TEMPLATES_KEY, {}) or {}
    if not isinstance(stored, dict) or key not in stored:
        return False
    stored.pop(key)
    app_settings.set(db, TEMPLATES_KEY, stored, actor, f"Reset the email \"{template.name}\" to the built-in wording")
    return True


def fill(text: str, values: dict[str, str], one_line: bool = False) -> str:
    """Replace ``{{ name }}`` with values[name]; anything unknown becomes empty.

    With ``one_line`` every control character and every character Python treats as a line break
    (vertical tab, form feed, U+2028 and others) becomes a space, not only CR and LF (2.12.0
    review fix): the email library refuses a header holding any of them, so an asset name with a
    vertical tab made a coverage gap alert fail to build.
    """
    def value(match: re.Match) -> str:
        result = str(values.get(match.group(1), ""))
        return _ONE_LINE_RE.sub(" ", result) if one_line else result
    return _PLACEHOLDER_RE.sub(value, text)


# The product logo in an email footer (2.49.0, docs/ROADMAP-LOGO-SPEC.md design call 10): the 2x PNG lockup sent
# inside the message as a related part, so no client fetches anything and nothing depends on the register's address.
PRODUCT_LOGO_PNG = Path(__file__).resolve().parents[2] / "static" / "brand" / "assizio-lockup-light@2x.png"
PRODUCT_LOGO_CID = "assizio-logo"


def html_body(text: str, organisation: str, colour: str, table: list[list[str]] | None = None) -> str:
    """The HTML copy: the escaped text in paragraphs, under a bar in the organisation's colour (its name, else
    Assizio). The footer is always the Assizio lockup (the inline part ``PRODUCT_LOGO_CID``), with the product name
    as its alt text (3.5.0: the product name and footer text are no longer settings)."""
    colour = colour if _COLOUR_RE.match(colour or "") else "#1e3a8a"
    paragraphs = [p for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    body = "".join(
        '<p style="margin:0 0 16px 0">' + html.escape(p).replace("\n", "<br>") + "</p>" for p in paragraphs
    )
    if table:  # #266: the selected records; the first row is the header; every cell escaped
        cell = 'style="border:1px solid #e4e4e7;padding:6px 8px;text-align:left;vertical-align:top"'
        head = "".join(f"<th {cell}>{html.escape(str(c))}</th>" for c in table[0])
        rows = "".join("<tr>" + "".join(f"<td {cell}>{html.escape(str(c))}</td>" for c in row) + "</tr>"
                       for row in table[1:])
        body += ('<table style="border-collapse:collapse;font-size:13px;margin:0 0 16px 0">'
                 f"<thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>")
    foot = (f'<img src="cid:{PRODUCT_LOGO_CID}" alt="{html.escape(DEFAULT_PRODUCT_NAME)}" width="69" height="20" '
            'style="display:inline-block;vertical-align:middle;border:0">')
    return (
        "<!DOCTYPE html><html><body style=\"margin:0;padding:24px;background:#f4f4f5;"
        "font-family:Segoe UI,Arial,sans-serif;font-size:15px;line-height:1.5;color:#18181b\">"
        "<div style=\"max-width:600px;margin:0 auto;background:#ffffff;border-radius:6px;overflow:hidden\">"
        f"<div style=\"background:{colour};color:#ffffff;padding:16px 24px;font-weight:600\">"
        f"{html.escape(organisation)}</div>"
        f"<div style=\"padding:24px\">{body}</div>"
        f"<div style=\"padding:12px 24px;border-top:1px solid #e4e4e7;font-size:12px;color:#52525b\">{foot}</div>"
        "</div></body></html>"
    )


# --------------------------------------------------------------------------- settings
DEFAULTS: dict[str, Any] = {
    "transport": TRANSPORT_OFF,
    "from_address": "",
    "from_name": "",
    "smtp_host": "",
    "smtp_port": 587,
    "smtp_security": SECURITY_STARTTLS,
    "smtp_username": "",
    "graph_tenant_id": "",
    "graph_client_id": "",
}


@dataclass(frozen=True)
class MailConfig:
    """The stored settings with defaults filled in; ``has_*`` say whether a secret is stored."""

    transport: str = TRANSPORT_OFF
    from_address: str = ""
    from_name: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_security: str = SECURITY_STARTTLS
    smtp_username: str = ""
    graph_tenant_id: str = ""
    graph_client_id: str = ""
    has_smtp_password: bool = False
    has_graph_secret: bool = False
    managed_ready: bool = False

    @property
    def enabled(self) -> bool:
        return self.transport != TRANSPORT_OFF

    @property
    def ready(self) -> bool:
        """Switched on and complete: a send will be attempted."""
        return self.enabled and not missing(self)


def missing(config: MailConfig) -> list[str]:
    """What the chosen way of sending still needs (empty when complete or off)."""
    needs: list[str] = []
    if config.transport == TRANSPORT_OFF:
        return needs
    if config.transport == TRANSPORT_MANAGED:
        return [] if config.managed_ready else ["the managed email service"]
    if not config.from_address:
        needs.append("the address to send from")
    if config.transport == TRANSPORT_SMTP:
        if not config.smtp_host:
            needs.append("the mail server")
        if config.smtp_username and not config.has_smtp_password:
            needs.append("the password for the mail server user")
    elif config.transport == TRANSPORT_GRAPH:
        if not config.graph_tenant_id:
            needs.append("the directory (tenant) ID")
        if not config.graph_client_id:
            needs.append("the application (client) ID")
        if not config.has_graph_secret:
            needs.append("the client secret")
    return needs


def transports() -> tuple[str, ...]:
    return (TRANSPORT_MANAGED, *TRANSPORTS) if hosting.hosted() else TRANSPORTS


def _managed_relay() -> tuple[MailConfig, str] | None:
    """Resolve both the endpoint and its credential from operator configuration only."""
    if not hosting.hosted():
        return None
    host = os.environ.get("ASSIZIO_MAIL_HOST", "").strip().lower()
    sender = valid_address(os.environ.get("ASSIZIO_MAIL_FROM", ""))
    name = os.environ.get("ASSIZIO_MAIL_NAME", DEFAULT_PRODUCT_NAME).strip()
    user = os.environ.get("ASSIZIO_MAIL_USER", "").strip()
    path = os.environ.get("ASSIZIO_MAIL_PASSWORD_FILE", "")
    if (not host or host_problem(host) or not sender or not user or len(user) > 254
            or len(name) > MAX_NAME_LENGTH or _ONE_LINE_RE.search(name + user) or not path):
        return None
    try:
        with Path(path).open(encoding="utf-8") as stream:
            password = stream.read(MAX_SECRET_LENGTH + 2).removesuffix("\n")
    except (OSError, ValueError):
        return None
    if not password or len(password) > MAX_SECRET_LENGTH or _ONE_LINE_RE.search(password):
        return None
    return MailConfig(transport=TRANSPORT_SMTP, from_address=sender, from_name=name, smtp_host=host,
                      smtp_username=user, has_smtp_password=True), password


def load(db: Session) -> MailConfig:
    """Use managed delivery from first start unless the organisation made a choice."""
    config = preferences(db)
    if config.transport != TRANSPORT_MANAGED:
        return config
    relay = _managed_relay()
    return replace(config, managed_ready=relay is not None,
                   from_address=relay[0].from_address if relay else "", from_name=relay[0].from_name if relay else "")


def preferences(db: Session) -> MailConfig:
    """Only organisation settings are editable. Missing provisioning never changes a saved choice."""
    raw = app_settings.get(db, SETTINGS_KEY)
    if raw is None and hosting.hosted():
        raw = {"transport": TRANSPORT_MANAGED}
    values = dict(DEFAULTS)
    if isinstance(raw, dict):
        for key, default in DEFAULTS.items():
            value = raw.get(key, default)
            if isinstance(value, type(default)) and not isinstance(value, bool):
                values[key] = value
    if values["transport"] not in transports():
        values["transport"] = TRANSPORT_OFF
    if values["smtp_security"] not in SMTP_SECURITY:
        values["smtp_security"] = SECURITY_STARTTLS
    return MailConfig(**values, has_smtp_password=_has(db, SMTP_PASSWORD_KEY), has_graph_secret=_has(db, GRAPH_SECRET_KEY))


def _has(db: Session, key: str) -> bool:
    row = db.get(AppSetting, key)
    return bool(row is not None and row.value)


def valid_address(value: str) -> str:
    """The address, stripped, when it is a plain ASCII email address; otherwise ""."""
    value = (value or "").strip()
    return value if len(value) <= 254 and _ADDRESS_RE.fullmatch(value) else ""


class DisallowedAddress(OSError):
    """The mail server's name resolved to an address the register will not connect to (2.50.0, #111)."""


def address_refused(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether email may not connect to ``ip``. Link-local (cloud metadata), multicast, unspecified and reserved
    always; in hosted mode every address that is not globally routable (loopback, private, shared and the rest)."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if hosting.hosted() and not ip.is_global:
        return True
    return ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved


def pinned_address(host: str, port: int) -> str:
    """Resolve ``host`` once, refuse it if any answer is refused, and return the address to connect to, so a changed
    DNS answer between the check and the connection cannot redirect it (2.50.0, #111; as connectors do from 2.14.0)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses:
        raise socket.gaierror("no address")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError:
            raise DisallowedAddress("unreadable answer") from None
        if address_refused(ip):
            raise DisallowedAddress(f"resolves to a disallowed address ({ip})")
    return addresses[0]


class GuardedSMTP(smtplib.SMTP):
    """smtplib.SMTP that connects to the checked address; STARTTLS still verifies the certificate against the name."""

    def _get_socket(self, host, port, timeout):
        return socket.create_connection((pinned_address(host, port), port), timeout, self.source_address)


class GuardedSMTPSSL(smtplib.SMTP_SSL):
    """smtplib.SMTP_SSL that connects to the checked address and verifies the certificate against the name."""

    def _get_socket(self, host, port, timeout):
        sock = socket.create_connection((pinned_address(host, port), port), timeout, self.source_address)
        return self.context.wrap_socket(sock, server_hostname=self._host)


def host_problem(host: str) -> str | None:
    """Why a mail server name cannot be used, or None. Internal servers are allowed (relays live there).

    Link-local (cloud metadata), multicast, unspecified and reserved addresses are refused, and from
    2.12.0 also when written in a numeric form the system resolver accepts without DNS (2852039166
    and 0xa9.0xfe.0xa9.0xfe are 169.254.169.254), as connector addresses are checked. Loopback stays
    allowed on purpose: an installation without Docker may relay through a mail server on the same
    host. Private RFC 1918 ranges stay allowed.
    """
    if not host:
        return None
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is None:
        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(host))  # numeric forms a resolver maps to IPv4
        except (OSError, ValueError):
            ip = None
    if ip is None:
        if not _HOST_RE.fullmatch(host):
            return "The mail server must be a host name or an IP address, without https:// or a port."
        return None
    if address_refused(ip):
        return "The mail server address is not one the register will connect to."
    return None


def save(db: Session, encryption_key: str, form: dict[str, str], actor: str) -> list[str]:
    """Validate and store the settings form. Returns error messages; on none it has audited and flushed.

    Form keys: ``transport``, ``from_address``, ``from_name``, ``smtp_host``, ``smtp_port``,
    ``smtp_security``, ``smtp_username``, ``smtp_password`` (blank keeps the stored one),
    ``clear_smtp_password`` (ticked removes it), ``graph_tenant_id``, ``graph_client_id``,
    ``graph_client_secret`` (blank keeps the stored one).
    """
    current = preferences(db)
    errors: list[str] = []
    transport = (form.get("transport") or TRANSPORT_OFF).strip()
    if transport == TRANSPORT_MANAGED and hosting.hosted():
        if not _managed_relay():
            return ["Managed email is unavailable. Contact Assizio support."]
        values = {key: getattr(current, key) for key in DEFAULTS}
        values["transport"] = transport
        app_settings.set(db, SETTINGS_KEY, values, actor, "Selected managed email")
        return []
    if transport not in TRANSPORTS:
        errors.append("Choose how to send email.")
        transport = current.transport

    raw_from = (form.get("from_address") or "").strip()
    from_address = valid_address(raw_from)
    if raw_from and not from_address:
        errors.append("The address to send from must be a plain email address, such as assets@example.org.")
    from_name = (form.get("from_name") or "").strip()
    # #405: NEL and the Unicode line and paragraph separators end a line too, and make the From header refuse to build.
    if (len(from_name) > MAX_NAME_LENGTH or _CONTROL_RE.search(from_name) or "\n" in from_name or "\r" in from_name
            or any(ch in from_name for ch in "\x85\u2028\u2029")):
        errors.append(f"The sender name must be one line of at most {MAX_NAME_LENGTH} characters.")

    smtp_host = (form.get("smtp_host") or "").strip().lower().rstrip(".")
    problem = host_problem(smtp_host)
    if problem:
        errors.append(problem)
    smtp_security = (form.get("smtp_security") or SECURITY_STARTTLS).strip()
    if smtp_security not in SMTP_SECURITY:
        errors.append("Choose how to secure the connection to the mail server.")
        smtp_security = current.smtp_security
    elif hosting.hosted() and transport == TRANSPORT_SMTP and smtp_security == SECURITY_NONE:
        errors.append("Choose STARTTLS or TLS: a hosted register sends email only over an encrypted connection.")
    port_text = (form.get("smtp_port") or "").strip()
    if not port_text:
        smtp_port = DEFAULT_PORTS.get(smtp_security, 587)
    elif port_text.isascii() and port_text.isdigit() and len(port_text) <= 6 and 1 <= int(port_text) <= 65535:
        smtp_port = int(port_text)
    else:
        errors.append("The port must be a number from 1 to 65535.")
        smtp_port = current.smtp_port
    smtp_username = (form.get("smtp_username") or "").strip()
    if len(smtp_username) > 254 or _CONTROL_RE.search(smtp_username) or "\n" in smtp_username or "\r" in smtp_username:
        errors.append("The mail server user name must be one line of at most 254 characters.")
    smtp_password = form.get("smtp_password") or ""
    clear_password = (form.get("clear_smtp_password") or "").strip().lower() in {"1", "on", "true", "yes"}
    if smtp_password and clear_password:
        errors.append("Either enter a new password or remove the stored one, not both.")
    if smtp_security == SECURITY_NONE and smtp_username:
        errors.append("A connection without encryption cannot use a user name and password. Choose STARTTLS or TLS.")

    raw_tenant = (form.get("graph_tenant_id") or "").strip()
    graph_tenant_id = normalise_guid(raw_tenant)
    if raw_tenant and not graph_tenant_id:
        errors.append("The directory (tenant) ID must be a GUID, such as 00000000-0000-0000-0000-000000000000.")
    raw_client = (form.get("graph_client_id") or "").strip()
    graph_client_id = normalise_guid(raw_client)
    if raw_client and not graph_client_id:
        errors.append("The application (client) ID must be a GUID.")
    graph_secret = (form.get("graph_client_secret") or "").strip()

    for label, secret in (("password", smtp_password), ("client secret", graph_secret)):
        if len(secret) > MAX_SECRET_LENGTH:
            errors.append(f"The {label} is longer than {MAX_SECRET_LENGTH} characters.")
        if secret and not encryption_key:
            errors.append(f"ENCRYPTION_KEY is not set, so the {label} cannot be stored.")
    if smtp_password and ("\n" in smtp_password or "\r" in smtp_password):
        errors.append("The password must be on one line.")

    # #484 (CONN-002): the stored password was given for one server, port and user. A save that changes any of them
    # must carry the password again (or remove it), or it is refused and nothing changes, so the stored password is
    # never sent to another server. Checked whatever the way of sending, so it cannot be changed while email is off.
    moved = [label for label, old, new in (("mail server", current.smtp_host, smtp_host),
                                           ("port", current.smtp_port, smtp_port),
                                           ("user name", current.smtp_username, smtp_username)) if old != new]
    if moved and current.has_smtp_password and not smtp_password and not clear_password:
        what = moved[0] if len(moved) == 1 else ", ".join(moved[:-1]) + " and " + moved[-1]
        errors.append(f"The {what} changed, so enter the mail server password again, "
                      "or remove the stored password.")
    has_password = (bool(smtp_password) or current.has_smtp_password) and not clear_password
    candidate = MailConfig(
        transport=transport, from_address=from_address, from_name=from_name, smtp_host=smtp_host,
        smtp_port=smtp_port, smtp_security=smtp_security, smtp_username=smtp_username,
        graph_tenant_id=graph_tenant_id, graph_client_id=graph_client_id,
        has_smtp_password=has_password, has_graph_secret=bool(graph_secret) or current.has_graph_secret,
    )
    if candidate.enabled:
        needs = missing(candidate)
        if needs:
            errors.append("To switch email on, fill in " + ", ".join(needs) + ".")
        if not encryption_key and (transport == TRANSPORT_GRAPH or smtp_username):
            errors.append("ENCRYPTION_KEY is not set, so the stored secret cannot be used.")
    if errors:
        return errors

    values = {
        "transport": transport, "from_address": from_address, "from_name": from_name,
        "smtp_host": smtp_host, "smtp_port": smtp_port, "smtp_security": smtp_security,
        "smtp_username": smtp_username, "graph_tenant_id": graph_tenant_id, "graph_client_id": graph_client_id,
    }
    app_settings.set(db, SETTINGS_KEY, values, actor, "Changed the email settings")
    if smtp_password:
        _store_secret(db, encryption_key, SMTP_PASSWORD_KEY, smtp_password, actor, "Changed the mail server password")
    elif clear_password and current.has_smtp_password:
        _store_secret(db, encryption_key, SMTP_PASSWORD_KEY, None, actor, "Removed the mail server password")
    if graph_secret:
        _store_secret(db, encryption_key, GRAPH_SECRET_KEY, graph_secret, actor, "Changed the email client secret")
    return []


def _store_secret(db: Session, encryption_key: str, key: str, secret: str | None, actor: str, summary: str) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key)
        db.add(row)
    row.value = keyring.fernet(encryption_key).encrypt(secret.encode()).decode() if secret else None
    row.updated_at = utcnow()
    row.updated_by = actor[:254]
    audit.record(db, actor, "update", "settings", None, summary)  # never the value
    db.flush()


def _secret(db: Session, encryption_key: str, key: str, label: str) -> str:
    row = db.get(AppSetting, key)
    if row is None or not row.value:
        raise MailError(f"No {label} is stored.")
    if not encryption_key:
        raise MailError(f"ENCRYPTION_KEY is not set, so the {label} cannot be read.")
    try:
        return keyring.fernet(encryption_key).decrypt(str(row.value).encode()).decode()
    except (InvalidToken, ValueError):
        raise MailError(f"The stored {label} cannot be read with the current ENCRYPTION_KEY. Enter it again.") from None


# --------------------------------------------------------------------------- sending
@dataclass(frozen=True)
class Message:
    to: str
    subject: str
    text: str
    html: str
    product_logo: bool = True  # the HTML refers to the inline Assizio lockup (PRODUCT_LOGO_CID)


@dataclass(frozen=True)
class SendResult:
    ok: bool
    error: str | None
    log_id: int | None


def build_message(db: Session, key: str, to: str, values: dict[str, str], branding: Any) -> Message:
    """Fill a built-in email for one recipient. ``branding`` is a services.branding.Branding."""
    template = TEMPLATES.get(key) or INTERNAL_TEMPLATES[key]
    organisation = branding.organisation_or_default
    allowed = set(template.placeholders)
    filled = {name: str(v) for name, v in values.items() if name in allowed}
    filled.update({"organisation": organisation, "product_name": branding.product_name})
    words = template_text(db, key)
    subject = _ONE_LINE_RE.sub(" ", fill(words.subject, filled, one_line=True)).strip()[:MAX_SUBJECT_LENGTH] or template.name
    text = fill(words.body, filled)
    heading = branding.organisation_name or branding.product_name
    return Message(to=to, subject=subject, text=text, html=html_body(text, heading, branding.primary))


def mime_message(config: MailConfig, message: Message) -> EmailMessage:
    """The message both transports send: plain text with an HTML alternative, marked as automatically sent."""
    mail = EmailMessage(policy=SMTP_POLICY)
    local, _, domain = config.from_address.partition("@")
    mail["From"] = Address(display_name=config.from_name, username=local, domain=domain)
    mail["To"] = Address(addr_spec=message.to)
    mail["Subject"] = message.subject
    mail["Date"] = format_datetime(datetime.now(timezone.utc))
    mail["Message-ID"] = make_msgid(domain=domain)
    mail["Auto-Submitted"] = "auto-generated"  # RFC 3834: no out-of-office replies to the register
    mail.set_content(message.text)
    mail.add_alternative(message.html, subtype="html")
    if message.product_logo:
        payload = mail.get_payload()
        assert isinstance(payload, list)
        html_part = payload[1]
        assert isinstance(html_part, EmailMessage)
        html_part.add_related(PRODUCT_LOGO_PNG.read_bytes(), maintype="image", subtype="png",
                              cid=f"<{PRODUCT_LOGO_CID}>", filename="assizio.png")
    return mail


def _smtp_error(exc: BaseException, config: MailConfig) -> str:
    where = f"{config.smtp_host}:{config.smtp_port}"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "The mail server refused the user name or password."
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return "The mail server does not offer STARTTLS or does not accept sign-in on this connection."
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "The mail server refused the recipient."
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return "The mail server refused the address to send from."
    if isinstance(exc, smtplib.SMTPResponseException):
        reply = exc.smtp_error.decode("utf-8", "replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        return f"The mail server replied {exc.smtp_code}: {reply[:200]}"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"The mail server's certificate could not be checked ({getattr(exc, 'verify_message', None) or 'verification failed'})."
    if isinstance(exc, ssl.SSLError):
        return f"Could not set up an encrypted connection to {where}. Check the port and the security setting."
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return f"Timed out talking to {where}."
    if isinstance(exc, DisallowedAddress):
        return f"The mail server name {config.smtp_host} resolves to an address the register will not connect to."
    if isinstance(exc, socket.gaierror):
        return f"The mail server name {config.smtp_host} could not be found."
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return f"{where} closed the connection. Check the port and the security setting."
    if isinstance(exc, OSError):
        return f"Could not connect to {where} ({exc.strerror or type(exc).__name__})."
    return f"Sending failed ({type(exc).__name__})."


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text[:500]


SmtpFactory = Callable[[MailConfig, ssl.SSLContext], smtplib.SMTP]


def _default_smtp(config: MailConfig, context: ssl.SSLContext) -> smtplib.SMTP:
    if config.smtp_security == SECURITY_TLS:
        return GuardedSMTPSSL(config.smtp_host, config.smtp_port, timeout=SMTP_TIMEOUT_SECONDS, context=context)
    return GuardedSMTP(config.smtp_host, config.smtp_port, timeout=SMTP_TIMEOUT_SECONDS)


smtp_factory: SmtpFactory = _default_smtp  # tests replace this; production never does
http_factory: Callable[[], HttpClient] = lambda: HttpClient(timeout=GRAPH_TIMEOUT_SECONDS, max_retries=2, max_sleep=10)  # noqa: E731


def _send_smtp(config: MailConfig, message: Message, password: str) -> None:
    if hosting.hosted() and config.smtp_security == SECURITY_NONE:
        raise MailError("A hosted register sends email only over an encrypted connection (STARTTLS or TLS).")
    context = ssl.create_default_context()  # verifies the certificate and the host name
    mail = mime_message(config, message)
    with smtp_factory(config, context) as conn:
        if config.smtp_security == SECURITY_STARTTLS:
            conn.ehlo()
            conn.starttls(context=context)  # raises SMTPNotSupportedError when not offered: never falls back
            conn.ehlo()
        if config.smtp_username:
            conn.login(config.smtp_username, password)
        conn.send_message(mail, from_addr=config.from_address, to_addrs=[message.to])


def _send_graph(config: MailConfig, message: Message, secret: str) -> None:
    """Send through Graph sendMail in MIME format (2.12.0 review fix).

    The JSON form carries one body only and accepts only custom ``x-`` headers, so emails sent
    through Microsoft 365 went out as HTML alone and without Auto-Submitted, unlike the SMTP ones.
    Graph also takes the whole message as base64-encoded MIME with ``Content-Type: text/plain``
    (Microsoft Learn, user: sendMail and "Send messages with MIME content"), so both transports now
    send the same message: plain text with an HTML alternative, marked as automatically sent.
    """
    mail = mime_message(config, message)
    payload = base64.b64encode(mail.as_bytes(policy=SMTP_POLICY))
    with http_factory() as http:
        token = entra.get_token(http, config.graph_tenant_id, config.graph_client_id, secret, GRAPH_SCOPE)
        url = f"https://{GRAPH_HOST}/v1.0/users/{quote(config.from_address, safe='@')}/sendMail"
        resp = http.post(url, content=payload,
                         headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
                         secrets_to_scrub=(secret, token))
        if resp.status_code == 202:
            return
        code = ""
        try:
            body = resp.json()
            candidate = body.get("error", {}).get("code", "") if isinstance(body, dict) else ""
            code = candidate if isinstance(candidate, str) and _GRAPH_CODE_RE.fullmatch(candidate) else ""
        except ValueError:
            pass
        hint = {
            401: "the app registration's sign-in was refused",
            403: "the app may not send as this mailbox (check the Exchange Online role assignment)",
            404: "the mailbox was not found",
            429: "Microsoft is limiting requests; try again later",
        }.get(resp.status_code, "Microsoft Graph refused the email")
        raise MailError(f"Microsoft Graph answered HTTP {resp.status_code}{' ' + code if code else ''}: {hint}.")


def send(db: Session, encryption_key: str, key: str, to: str, values: dict[str, str], branding: Any,
         actor: str) -> SendResult:
    """Send one built-in email to one address and log the attempt. Flushes; the caller commits.

    Returns ok=False with a safe message, and no log row, when sending is off or incomplete or the
    address is not valid; a send that reaches a mail server or Microsoft is always logged.
    """
    if key not in TEMPLATES and key not in INTERNAL_TEMPLATES:
        raise KeyError(key)
    config = load(db)
    if not config.enabled:
        return SendResult(False, "Email sending is switched off.", None)
    needs = missing(config)
    if needs:
        return SendResult(False, "Email settings are incomplete: " + ", ".join(needs) + ".", None)
    address = valid_address(to)
    if not address:
        return SendResult(False, "That is not a plain email address.", None)
    return send_message(db, encryption_key, key, build_message(db, key, address, values, branding), actor, config)


def send_message(db: Session, encryption_key: str, key: str, message: Message, actor: str,
                 config: MailConfig | None = None) -> SendResult:
    """Send a message built by the caller (#266 service desk sends, #268 notification emails) and log it under
    ``key``. The caller has checked the address and made the subject one line. Flushes; the caller commits."""
    config = config or load(db)
    if not config.enabled:
        return SendResult(False, "Email sending is switched off.", None)
    needs = missing(config)
    if needs:
        return SendResult(False, "Email settings are incomplete: " + ", ".join(needs) + ".", None)
    address = valid_address(message.to)
    if not address or _ONE_LINE_RE.search(message.subject):
        return SendResult(False, "The address or the subject is not acceptable.", None)
    secrets: tuple[str, ...] = ()
    error: str | None = None
    try:
        if config.transport == TRANSPORT_MANAGED:
            relay = _managed_relay()
            if relay is None:
                raise MailError("Managed email is unavailable. Contact Assizio support.")
            target, password = relay
            try:
                _send_smtp(target, message, password)
            except Exception:  # the managed relay's reply and connection details stay private
                error = "Managed email could not send this message. Contact Assizio support."
        elif config.transport == TRANSPORT_SMTP:
            password = _secret(db, encryption_key, SMTP_PASSWORD_KEY, "mail server password") if config.smtp_username else ""
            secrets = (password,)
            try:
                _send_smtp(config, message, password)
            except Exception as exc:  # noqa: BLE001 - every failure becomes a logged, safe message
                error = _smtp_error(exc, config)
        else:
            secret = _secret(db, encryption_key, GRAPH_SECRET_KEY, "client secret")
            secrets = (secret,)
            try:
                _send_graph(config, message, secret)
            except (ConnectorError, MailError) as exc:
                error = str(exc)
            except Exception as exc:  # noqa: BLE001 - every failure becomes a logged, safe message
                error = f"Sending through Microsoft Graph failed ({type(exc).__name__})."
    except MailError as exc:
        error = str(exc)
    error = _scrub(error, secrets) if error else None
    row = EmailLog(template_key=key, recipient=address, subject=message.subject[:300], transport=config.transport,
                   status=STATUS_FAILED if error else STATUS_SENT, error=error, actor=actor[:254])
    db.add(row)
    db.flush()  # the log is trimmed at start-up and when the log page opens, not on every send
    return SendResult(error is None, error, row.id)


def send_test(db: Session, encryption_key: str, to: str, user: Any, branding: Any) -> SendResult:
    """Send the "test" email from Admin, Email on behalf of ``user`` (a models.User). Flushes."""
    values = {"sender_name": user.display_name or user.email, "sent_at": utcnow().strftime("%d %b %Y %H:%M UTC")}
    return send(db, encryption_key, "test", to, values, branding, user.email)


# --------------------------------------------------------------------------- log
def purge_log(db: Session, now: datetime | None = None) -> int:
    """Delete log rows older than LOG_RETENTION_DAYS. Returns how many went. Flushes."""
    cutoff = (now or utcnow()) - timedelta(days=LOG_RETENTION_DAYS)
    count = db.query(EmailLog).filter(EmailLog.created_at < cutoff).delete(synchronize_session=False)
    db.flush()
    return count


def recent_log(db: Session, limit: int = 200, offset: int = 0) -> list[EmailLog]:
    """The newest log rows first (after deleting anything past the retention period)."""
    purge_log(db)
    limit = max(1, min(int(limit), 500))
    return db.query(EmailLog).order_by(EmailLog.created_at.desc(), EmailLog.id.desc()).offset(max(0, int(offset))).limit(limit).all()


def log_count(db: Session) -> int:
    return db.query(EmailLog).count()
