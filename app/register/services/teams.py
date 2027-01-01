"""Teams and people for owner confirmation (2.9.0, FINAL): by hand, from CSV and from Entra.

Rules (26 Nov 2026: people and teams come from Entra, by hand or from CSV; teams from Entra
departments; members of a team confirm its assets). The design calls are in docs/OWNER-CONFIRMATION-SPEC.md:
- A team is named once, ignoring case and surrounding spaces. An asset belongs to a team when its
  owner_group text matches the name; renaming a team renames owner_group on its assets. A team that
  still owns assets cannot be deleted.
- People are register users (models.User). The imports create new people at the staff level with no
  password (they sign in with Microsoft, or an admin sets a password); they never change a role,
  never deactivate anyone and never change an existing person's email.
- CSV import (columns email, display_name, department, team; email required): all or nothing. A
  row's team is created when missing and the person added to it. Existing people keep their details.
- Entra import: tenant ID (a directory GUID), application (client) ID and a client secret that is
  write-only and stored encrypted (Fernet with ENCRYPTION_KEY); the app registration needs the
  Microsoft Graph application permission User.Read.All with admin consent. Graph is read through
  connectors/entra.list_directory_users (TLS verified, next-page links only to /v1.0/users, a cap).
  Guests and rows without a valid id or address are skipped. A person matched by Entra identity
  (tenant and object id) gets Entra's name and department; one matched only by email gets the
  department when theirs is empty and is never linked to the Entra identity (sign-in's own rules
  decide linking). Disabled accounts are not created. Each department becomes a team; the import
  replaces only the memberships it added before (source "entra"), for the people it read.
Functions flush and never commit; the caller commits.
"""
from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import batched
from typing import Any

from cryptography.fernet import InvalidToken
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.connectors import entra
from app.connectors.base import ConnectorError, HttpClient, strip_nul
from app import constants
from app.models import (
    AccessLimit, AppSetting, Asset, Company, CompanyTenant, SignInAccount, Tag, Team, TeamMember, User, utcnow,
)
from app.platform.services import access, app_settings, audit, webhook_events
from app.register.services import entra_states as leavers
from app.collaboration.services import notify_sources  # #268
from app.register.services.assets import form_bool
from app.platform.services import keyring

MAX_NAME = 200
MAX_DEPARTMENT = 200
MAX_CSV_ROWS = 10_000
MAX_CSV_BYTES = 5 * 1024 * 1024
from app.platform.services.lock_ids import PEOPLE_IMPORT_LOCK_ID as IMPORT_LOCK_ID  # noqa: E402  (registry, #411)
DIRECTORY_KEY = "entra_directory"
DIRECTORY_SECRET_KEY = "entra_directory.client_secret"  # value: Fernet token
LAST_IMPORT_KEY = "entra_directory.last_import"
_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                       r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_CLIENT_ID_RE = _GUID_RE
CSV_COLUMNS = ("email", "display_name", "department", "team")


def clean(value: Any, limit: int) -> str:
    """One line of text: inner whitespace collapsed, control characters gone, cut to ``limit``."""
    return " ".join(strip_nul(str(value or "")).split())[:limit]


def email_of(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if len(text) <= 254 and _EMAIL_RE.fullmatch(text) else ""


def key_of(name: str) -> str:
    return clean(name, MAX_NAME).lower()


# ------------------------------------------------------------------ teams by hand
def find(db: Session, name: str) -> Team | None:
    key = key_of(name)
    return db.query(Team).filter(Team.name_key == key).one_or_none() if key else None


def _check_name(db: Session, name: str, team: Team | None = None) -> tuple[str, list[str]]:
    name = clean(name, MAX_NAME + 1)
    if not name:
        return name, ["Team name is required."]
    if len(name) > MAX_NAME:
        return name, [f"Team name must be at most {MAX_NAME} characters."]
    other = find(db, name)
    if other is not None and (team is None or other.id != team.id):
        return name, [f"There is already a team called {other.name}."]
    return name, []


def create(db: Session, name: str, actor: str, source: str = "manual",
           company_id: int | None = None) -> tuple[Team | None, list[str]]:
    name, errors = _check_name(db, name)
    if errors:
        return None, errors
    team = Team(name=name, name_key=name.lower(), source=source,
                notes_company_id=company_id if source == "manual" else None)
    try:
        with db.begin_nested():  # two creates of one name at once: the unique key decides (2.12.0)
            db.add(team)
            db.flush()
    except IntegrityError:
        return None, [f"There is already a team called {name}."]
    audit.record(db, actor, "create", "team", team.id, f"Created team {name}", {"name": [None, name]})
    db.flush()
    return team, []


def assets_of(db: Session, team: Team) -> int:
    """How many assets (any stage) name this team as owner."""
    return db.query(func.count(Asset.id)).filter(func.lower(func.btrim(Asset.owner_group)) == team.name_key).scalar()


def rename(db: Session, team: Team, name: str, actor: str, actor_user: User | None = None) -> list[str]:
    """Rename the team and owner_group on every asset it owns, audited."""
    tags = limit_tag_names(db, team.id)
    if tags and not _unlimited_admin(db, actor_user):
        raise LimitedTeamError(f"{team.name} limits its members to the tags {', '.join(tags)}. "
                               "Only an Admin with no limit can rename it.")
    name, errors = _check_name(db, name, team)
    if errors or name == team.name:
        return errors
    old_key, old_name = team.name_key, team.name
    try:
        with db.begin_nested():  # a team created with this name meanwhile: refused, nothing moved (2.12.0)
            # Preserve the actual old spelling, including spaces and case. UPDATE FROM
            # a locked CTE also works on PostgreSQL 17 without RETURNING OLD.
            owned = (select(Asset.id, Asset.owner_group).where(
                func.lower(func.btrim(Asset.owner_group)) == old_key, Asset.owner_group != name)
                .order_by(Asset.id).with_for_update().cte("owned"))
            rows = db.execute(update(Asset).where(Asset.id == owned.c.id).values(owner_group=name)
                              .returning(Asset.company_id, Asset.id, owned.c.owner_group)
                              .execution_options(synchronize_session="fetch"))
            moved = 0
            for batch in batched(rows, 1000):
                moved += len(batch)
                webhook_events.asset_edits(db, "owner_group", [(company, aid, old) for company, aid, old in batch])
            team.name, team.name_key = name, name.lower()
            db.flush()
    except IntegrityError:
        db.refresh(team)
        return [f"There is already a team called {name}."]
    audit.record(db, actor, "update", "team", team.id, f"Renamed team {old_name} to {name} ({moved} assets moved with it)",
                 {"name": [old_name, name]})
    db.flush()
    return []


class LimitedTeamError(ValueError):
    """A change to a team that carries an access limit was refused; the message is safe to show (#328)."""


def limit_tag_names(db: Session, team_id: int) -> list[str]:
    """The names of the tags the team limits its members to (empty when it carries no limit)."""
    with access.unlimited(db):
        return sorted(db.scalars(select(Tag.name).join(AccessLimit, AccessLimit.tag_id == Tag.id)
                                 .where(AccessLimit.team_id == team_id)).all())


def _unlimited_admin(db: Session, user: User | None) -> bool:
    return (user is not None and user.is_active and user.role == "admin"
            and access.limit_for(db, user) is None)


def delete(db: Session, team: Team, actor: str) -> list[str]:
    # #327/#328: a team that carries a limit cannot be deleted; its members would get the whole register.
    tags = limit_tag_names(db, team.id)
    if tags:
        return [f"{team.name} limits its members to the tags {', '.join(tags)}. "
                "An Admin with no limit must remove that limit first."]
    count = assets_of(db, team)
    if count:
        return [f"{team.name} still owns {count} assets. Give them another owner first."]
    audit.record(db, actor, "delete", "team", team.id, f"Deleted team {team.name}", {"name": [team.name, None]})
    db.delete(team)
    db.flush()
    return []


def add_member(db: Session, team: Team, user: User, actor: str, source: str = "manual",
               actor_user: User | None = None) -> bool:
    """Add ``user`` to ``team``. False when already a member. When the team carries an access limit this applies
    or widens that limit for the person, so only an Admin with no limit (``actor_user``) may (#449); anyone else
    gets a LimitedTeamError."""
    if db.query(TeamMember.id).filter(TeamMember.team_id == team.id, TeamMember.user_id == user.id).first():
        return False
    tags = limit_tag_names(db, team.id)
    if tags and not _unlimited_admin(db, actor_user):
        raise LimitedTeamError(f"{team.name} limits its members to the tags {', '.join(tags)}. "
                               "Only an Admin with no limit can add someone to it.")
    before = access.limit_for(db, user) if tags else None
    try:
        with db.begin_nested():  # added twice at once (a double click): the unique key decides (2.12.0)
            db.add(TeamMember(team_id=team.id, user_id=user.id, source=source))
            db.flush()
    except IntegrityError:
        return False
    audit.record(db, actor, "update", "team", team.id, f"Added {user.email} to team {team.name}")
    if tags:
        after = access.limit_for(db, user)
        audit.record(db, actor, "update", "user", user.id,
                     f"Access limit for {user.email} changed because they joined team {team.name}: "
                     f"{_limit_words(db, before)} to {_limit_words(db, after)}")
    db.flush()
    return True


def remove_member(db: Session, team: Team, user_id: int, actor: str, actor_user: User | None = None) -> bool:
    """Take ``user_id`` out of ``team``. When the team carries an access limit this lifts that limit for the person,
    so only an Admin with no limit (``actor_user``) may (#328); anyone else gets a LimitedTeamError."""
    row = db.query(TeamMember).filter(TeamMember.team_id == team.id, TeamMember.user_id == user_id).one_or_none()
    if row is None:
        return False
    tags = limit_tag_names(db, team.id)
    if tags and not _unlimited_admin(db, actor_user):
        raise LimitedTeamError(f"{team.name} limits its members to the tags {', '.join(tags)}. "
                               "Only an Admin with no limit can take someone out of it.")
    person = db.get(User, user_id)
    email = person.email if person else str(user_id)
    before = access.limit_for(db, person) if person and tags else None
    db.delete(row)
    db.flush()
    audit.record(db, actor, "update", "team", team.id, f"Removed {email} from team {team.name}")
    if tags and person:
        after = access.limit_for(db, person)
        audit.record(db, actor, "update", "user", user_id,
                     f"Access limit for {email} changed because they left team {team.name}: "
                     f"{_limit_words(db, before)} to {_limit_words(db, after)}")
    db.flush()
    return True


def _limit_words(db: Session, limit: frozenset[int] | None) -> str:
    if not limit:
        return "the whole register"
    with access.unlimited(db):
        return ", ".join(sorted(db.scalars(select(Tag.name).where(Tag.id.in_(sorted(limit)))).all()))


def all_teams(db: Session) -> list[tuple[Team, int, int]]:
    """(team, members, assets) for every team by name, in three statements."""
    teams = db.query(Team).order_by(Team.name_key).all()
    return team_counts(db, teams)


def team_counts(db, teams, scope=None):
    if not teams:
        return []
    team_ids = [t.id for t in teams]
    team_keys = [t.name_key for t in teams]
    if scope is not None and not scope.allows("person"):
        members = {}
    else:
        query = (db.query(TeamMember.team_id, func.count(func.distinct(TeamMember.user_id)))
                 .filter(TeamMember.team_id.in_(team_ids)))
        if scope is not None:
            query = query.join(User, User.id == TeamMember.user_id).filter(scope.company_clause(User.company_id))
        members = dict(query.group_by(TeamMember.team_id).all())
    if scope is not None and not scope.allows("asset"):
        owned = {}
    else:
        name = func.lower(func.btrim(Asset.owner_group))
        assets = db.query(name, func.count(func.distinct(Asset.id))).filter(name.in_(team_keys))
        if scope is not None:
            assets = scope.restrict("asset", assets)
        owned = dict(assets.group_by(name).all())
    return [(t, members.get(t.id, 0), owned.get(t.name_key, 0)) for t in teams]


def members_of(db: Session, team: Team) -> list[TeamMember]:
    return (db.query(TeamMember).options(selectinload(TeamMember.user)).join(User, User.id == TeamMember.user_id)
            .filter(TeamMember.team_id == team.id).order_by(User.display_name, User.email).all())


# ------------------------------------------------------------------ CSV
@dataclass
class ImportResult:
    errors: list[str] = field(default_factory=list)
    people_created: int = 0
    teams_created: int = 0
    members_added: int = 0
    rows: int = 0


def import_csv(db: Session, data: bytes, actor: str, apply: bool = True,
               actor_user: User | None = None) -> ImportResult:
    """People and team members from CSV. All or nothing: with any error nothing is written.

    With ``apply`` False it checks and counts only (the preview). Flushes when it writes.
    """
    result = ImportResult()
    if len(data) > MAX_CSV_BYTES:
        result.errors.append("The file is larger than 5 MB.")
        return result
    try:
        text_value = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        result.errors.append("The file is not UTF-8 text.")
        return result
    reader = csv.DictReader(io.StringIO(text_value))
    try:
        return _import_rows(db, reader, actor, apply, result, actor_user=actor_user)
    except csv.Error as exc:
        # A cell past the csv module's size limit, or bad quoting (2.12.0 review fix: was a 500).
        # Every row is read before anything is written, so nothing needs undoing.
        result.errors = [f"The file could not be read as CSV: {str(exc)[:200]}"]
        return result


def _import_rows(db: Session, reader: csv.DictReader, actor: str, apply: bool, result: ImportResult,
                 actor_user: User | None = None) -> ImportResult:
    """The body of import_csv once the text is decoded (csv.Error escapes to the caller)."""
    headers = [h.strip().lower() for h in (reader.fieldnames or [])]
    if "email" not in headers:
        result.errors.append("The first row must name the columns, including email.")
        return result
    unknown = [h for h in headers if h and h not in CSV_COLUMNS]
    if unknown:
        result.errors.append("Unknown columns: " + ", ".join(unknown[:5]) + ". Use " + ", ".join(CSV_COLUMNS) + ".")
        return result
    duplicated = sorted({h for h in headers if h and headers.count(h) > 1})
    if duplicated:
        result.errors.append("Each column may appear once: " + ", ".join(duplicated) + ".")
        return result
    plans: list[tuple[str, str, str, str]] = []
    for number, raw in enumerate(reader, start=2):
        row = {str(k or "").strip().lower(): v for k, v in raw.items()}
        if number - 1 > MAX_CSV_ROWS:
            result.errors.append(f"The file has more than {MAX_CSV_ROWS} rows.")
            return result
        email = email_of(row.get("email"))
        if not email:
            result.errors.append(f"Row {number}: \"{clean(row.get('email'), 60)}\" is not an email address.")
            continue
        name = clean(row.get("display_name"), MAX_NAME + 1)
        department = clean(row.get("department"), MAX_DEPARTMENT + 1)
        team = clean(row.get("team"), MAX_NAME + 1)
        for label, value, limit in (("display_name", name, MAX_NAME), ("department", department, MAX_DEPARTMENT),
                                    ("team", team, MAX_NAME)):
            if len(value) > limit:
                result.errors.append(f"Row {number}: {label} must be at most {limit} characters.")
        plans.append((email, name, department, team))
    result.rows = len(plans)
    if result.errors:
        return result
    users = {u.email.lower(): u for u in db.query(User).filter(func.lower(User.email).in_([p[0] for p in plans])).all()}
    if actor_user is not None:
        foreign = sorted({email for email, _n, _d, _t in plans
                          if email in users and users[email].company_id != actor_user.company_id})
        for email in foreign:
            result.errors.append(f'"{email}" belongs to another company and cannot be imported here.')
        if result.errors:
            return result
    teams = {t.name_key: t for t in db.query(Team).filter(Team.name_key.in_([p[3].lower() for p in plans if p[3]])).all()}
    new_people, new_teams = set(), set()
    for email, name, department, team in plans:
        if email not in users and email not in new_people:
            new_people.add(email)
        if team and team.lower() not in teams and team.lower() not in new_teams:
            new_teams.add(team.lower())
    result.people_created, result.teams_created = len(new_people), len(new_teams)
    # The preview counts the memberships the import would add too (2.12.0 review fix: it showed 0).
    existing_pairs = set()
    known_users = [u.id for u in users.values()]
    known_teams = [t.id for t in teams.values()]
    if known_users and known_teams:
        existing_pairs = set(db.query(TeamMember.team_id, TeamMember.user_id)
                             .filter(TeamMember.user_id.in_(known_users), TeamMember.team_id.in_(known_teams)).all())
    planned = set()
    for email, _name, _department, team in plans:
        if not team:
            continue
        user, existing_team = users.get(email), teams.get(team.lower())
        if user is not None and existing_team is not None and (existing_team.id, user.id) in existing_pairs:
            continue
        planned.add((email, team.lower()))
    if not apply:
        result.members_added = len(planned)
        return result
    for email, name, department, team_name in plans:
        user = users.get(email)
        if user is None:
            candidate = User(email=email, display_name=name or email.split("@")[0], role=constants.DEFAULT_NEW_ROLE,
                             password_hash=None, department=department or None, is_active=True)
            if actor_user is not None:  # #851: new people join the company of the person importing them
                candidate.company_id = actor_user.company_id
            try:
                with db.begin_nested():  # #121: concurrent creation of the same email never aborts the import
                    db.add(candidate)
                    db.flush()
                user = candidate
                users[email] = user
                audit.record(db, actor, "create", "user", user.id, f"Added {email} from a CSV import (staff)",
                             {"email": [None, email]})
            except IntegrityError:
                existing_user = (
                    db.query(User)
                    .filter(func.lower(User.email) == email)
                    .order_by(User.id)
                    .first()
                )
                if existing_user is None:
                    raise
                result.people_created = max(0, result.people_created - 1)
                if actor_user is not None and existing_user.company_id != actor_user.company_id:
                    result.errors.append(f'"{email}" belongs to another company and cannot be imported here.')
                    continue
                user = existing_user
                users[email] = user
        if team_name:
            team_key = team_name.lower()
            team_row = teams.get(team_key)
            if team_row is None:
                candidate_team = Team(name=team_name, name_key=team_key, source="csv")
                try:
                    with db.begin_nested():  # #121: concurrent creation of the same team never aborts the import
                        db.add(candidate_team)
                        db.flush()
                    team_row = candidate_team
                    teams[team_row.name_key] = team_row
                    audit.record(db, actor, "create", "team", team_row.id, f"Created team {team_name} from a CSV import")
                except IntegrityError:
                    existing_team = db.query(Team).filter(Team.name_key == team_key).one_or_none()
                    if existing_team is None:
                        raise
                    team_row = existing_team
                    teams[team_row.name_key] = team_row
                    result.teams_created = max(0, result.teams_created - 1)
            if add_member(db, team_row, user, actor, source="csv", actor_user=actor_user):
                result.members_added += 1
    db.flush()
    return result


# ------------------------------------------------------------------ Entra settings
@dataclass(frozen=True)
class DirectoryConfig:
    tenant_id: str = ""
    client_id: str = ""
    has_secret: bool = False


def directory_config(db: Session) -> DirectoryConfig:
    raw = app_settings.get(db, DIRECTORY_KEY, {}) or {}
    raw = raw if isinstance(raw, dict) else {}
    tenant, client = str(raw.get("tenant_id") or ""), str(raw.get("client_id") or "")
    row = db.get(AppSetting, DIRECTORY_SECRET_KEY)
    return DirectoryConfig(tenant if _GUID_RE.fullmatch(tenant) else "", client if _CLIENT_ID_RE.fullmatch(client) else "",
                           bool(row is not None and row.value))


def save_directory(db: Session, encryption_key: str, form: dict[str, Any], actor: str) -> list[str]:
    """Store the tenant and client IDs and, when given, the client secret (write-only, encrypted).

    Form keys: tenant_id, client_id, client_secret (blank keeps the stored one), clear_client_secret.
    """
    errors = []
    tenant = str(form.get("tenant_id") or "").strip().lower()
    client = str(form.get("client_id") or "").strip().lower()
    secret = str(form.get("client_secret") or "").strip()
    clear_secret = form_bool(form.get("clear_client_secret"))  # "false" or "0" is not a tick (2.12.0)
    if not _GUID_RE.fullmatch(tenant):
        errors.append("Directory (tenant) ID must be the tenant's GUID, such as 00000000-0000-0000-0000-000000000000.")
    if not _CLIENT_ID_RE.fullmatch(client):
        errors.append("Application (client) ID must be a GUID.")
    if secret and clear_secret:
        errors.append("Client secret: either tick Clear or enter a new value, not both.")
    if len(secret) > 500:
        errors.append("Client secret must be at most 500 characters.")
    if secret and not encryption_key:
        errors.append("ENCRYPTION_KEY is not set, so the client secret cannot be saved.")
    if errors:
        return errors
    app_settings.set(db, DIRECTORY_KEY, {"tenant_id": tenant, "client_id": client}, actor,
                     "Changed the Entra people and teams import settings")
    if secret or clear_secret:
        row = db.get(AppSetting, DIRECTORY_SECRET_KEY) or AppSetting(key=DIRECTORY_SECRET_KEY)
        row.value = keyring.fernet(encryption_key).encrypt(secret.encode()).decode() if secret else None
        row.updated_at, row.updated_by = utcnow(), actor[:254]
        db.add(row)
        audit.record(db, actor, "update", "settings", None,
                     "Set the Entra import client secret" if secret else "Cleared the Entra import client secret")
    db.flush()
    return []


def _directory_secret(db: Session, encryption_key: str) -> str:
    row = db.get(AppSetting, DIRECTORY_SECRET_KEY)
    if row is None or not row.value:
        raise ConnectorError("No client secret is stored.")
    if not encryption_key:
        raise ConnectorError("ENCRYPTION_KEY is not set, so the client secret cannot be read.")
    try:
        return keyring.fernet(encryption_key).decrypt(str(row.value).encode()).decode()
    except (InvalidToken, ValueError):
        raise ConnectorError("The stored client secret cannot be read with the current ENCRYPTION_KEY. Enter it again.") from None


def directory_secret(db: Session, encryption_key: str) -> str:
    """The People import's client secret, for the licence import (2.38.0) that shares its app registration."""
    return _directory_secret(db, encryption_key)


def import_tenants(db: Session) -> list[str]:
    """The tenants the Microsoft 365 imports read (2.47.0, docs/TENANTS-ROLES-SPEC.md design call 2): the People
    import's own tenant first, then every other tenant listed for a company, each read with the same app registration
    once its admin has consented (Microsoft Learn, client credentials flow: the token request's ``tenant`` is "The
    directory tenant the application plans to operate against"). Empty until the People import is set up."""
    config = directory_config(db)
    if not config.tenant_id:
        return []
    from app.platform.services.companies import listed_tenants

    return list(dict.fromkeys([config.tenant_id, *listed_tenants(db)]))


def directory_bindings():
    """Current Directory tenant/company pairs, with the same default as Microsoft 365 listings.

    Only the configured home tenant may use the first company without an explicit mapping.
    Read the setting and overrides in the same statement, including after a Graph request.
    """
    listed = select(CompanyTenant.tenant_id, CompanyTenant.company_id)
    home = func.lower(AppSetting.value["tenant_id"].as_string())
    first = select(func.min(Company.id)).scalar_subquery()
    primary = select(home, first).where(
        AppSetting.key == DIRECTORY_KEY, home.regexp_match(_GUID_RE.pattern),
        ~select(CompanyTenant.id).where(CompanyTenant.tenant_id == home).exists(),
    )
    return listed.union_all(primary).subquery()


def import_tenant_companies(db: Session, tenants: list[str]) -> dict[str, int]:
    """Capture the actual import scope before the read. An unlisted tenant has no default owner."""
    bindings = directory_bindings()
    return dict(db.execute(select(bindings).where(bindings.c.tenant_id.in_(tenants))).all())


def directory_tenants(company_id: int):
    bindings = directory_bindings()
    return select(bindings.c.tenant_id).where(bindings.c.company_id == company_id)


def review_directory_tenant(tenant_column, company_id: int):
    """A directory account has no company of its own. Never inherit another tenant's retained snapshot.

    Before directory settings existed a standalone register could have unlisted accounts.
    Retain those only while both the single company and absence of bindings still hold.
    """
    bindings = directory_bindings()
    listed = select(bindings.c.tenant_id).where(bindings.c.company_id == company_id)
    legacy = select(func.min(Company.id)).correlate(None).having(func.count(Company.id) == 1).scalar_subquery()
    return or_(
        func.lower(tenant_column).in_(listed),
        and_(~select(bindings.c.tenant_id).exists(), legacy == company_id),
    )


def directory_company(db: Session, tenant: str) -> int | None:
    bindings = directory_bindings()
    return db.scalar(select(bindings.c.company_id).where(bindings.c.tenant_id == tenant))


def tenant_message(tenant: str, home: str, message: str) -> str:
    """A per-tenant line for an import's summary; the People import's own tenant reads as before."""
    return message if tenant == home else f"Tenant {tenant}: {message}"


# ------------------------------------------------------------------ Entra import
@dataclass
class EntraResult:
    ok: bool
    message: str
    created: int = 0
    updated: int = 0
    skipped_guests: int = 0
    skipped_disabled: int = 0
    skipped_invalid: int = 0
    skipped_conflict: int = 0
    teams_created: int = 0
    members_added: int = 0
    members_removed: int = 0


def _scrub(message: str, secret: str) -> str:
    return message.replace(secret, "[secret]") if secret else message


def import_from_entra(db: Session, encryption_key: str, actor: str,
                      client_factory: Callable[[], HttpClient] = HttpClient) -> EntraResult:
    """Read every user from Entra and update people, teams, memberships and account states. Flushes.

    Returns ok=False with a safe message (the step and Graph's error code, never the secret) on failure,
    having written nothing. One import at a time (2.13.0): the button and ``app.cli people-import``
    share an advisory lock; a second run while one is going does nothing and says so.
    """
    if not db.execute(text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": IMPORT_LOCK_ID}).scalar():
        return EntraResult(True, "Another people import is running; nothing done.")
    config = directory_config(db)
    if not (config.tenant_id and config.client_id and config.has_secret):
        return _finish(db, EntraResult(False, "Enter the tenant ID, client ID and client secret first."), actor)
    # 2.47.0: each listed tenant in turn; a tenant read in full is applied, a tenant that failed is named and left as
    # it was, so one tenant whose admin has not consented yet never stops the others.
    total = EntraResult(True, "")
    messages: list[str] = []
    applied = 0
    for tenant in import_tenants(db):
        one = _import_tenant(db, encryption_key, actor, client_factory, config, tenant)
        messages.append(tenant_message(tenant, config.tenant_id, one.message))
        if not one.ok:
            continue
        applied += 1
        for name in ("created", "updated", "skipped_guests", "skipped_disabled", "skipped_invalid",
                     "skipped_conflict", "teams_created", "members_added", "members_removed"):
            setattr(total, name, getattr(total, name) + getattr(one, name))
    _auto_links(db)  # 3.11.0 (#521 Slice 2B): the graph rules this import feeds, never fatal
    total.ok = applied > 0
    total.message = " ".join(messages)[:2000]
    return _finish(db, total, actor)


def _import_tenant(db: Session, encryption_key: str, actor: str, client_factory: Callable[[], HttpClient],
                   config: DirectoryConfig, tenant: str) -> EntraResult:
    """One tenant's people: read in full, then applied (as import_from_entra did for the one tenant up to 2.46.0)."""
    secret = ""
    try:
        secret = _directory_secret(db, encryption_key)
        with client_factory() as http:
            listed = entra.list_directory_users(http, tenant, config.client_id, secret)
    except ConnectorError as exc:
        return EntraResult(False, _scrub(str(exc), secret)[:500])
    except Exception as exc:  # noqa: BLE001 - never let a vendor failure leak details
        return EntraResult(False, f"User list: the request failed ({type(exc).__name__}).")
    from app.platform.services.companies import tenant_company

    company_id = tenant_company(db, tenant)
    result = EntraResult(True, "")
    people: list[tuple[str, str, str, str, bool]] = []  # oid, email, name, department, enabled
    listed_oids: set[str] = set()  # every valid object id, guests included (leavers.record_states)
    for item in listed:
        oid = entra.object_id(item.get("id"))
        if oid:
            listed_oids.add(oid)
        if str(item.get("userType") or "") == "Guest":
            result.skipped_guests += 1
            continue
        email = email_of(item.get("mail")) or email_of(item.get("userPrincipalName"))
        if not oid or not email:
            result.skipped_invalid += 1
            continue
        name = clean(item.get("displayName"), MAX_NAME) or email.split("@")[0]
        department = clean(item.get("department"), MAX_DEPARTMENT)
        people.append((oid, email, name, department, item.get("accountEnabled") is not False))
    by_oid = {
        u.account.entra_object_id: u
        for u in db.query(User)
        .join(SignInAccount, SignInAccount.person_id == User.id)
        .filter(SignInAccount.entra_tenant_id == tenant,
                SignInAccount.entra_object_id.in_([p[0] for p in people])).all()
        if u.account is not None and u.account.entra_object_id is not None
    }
    by_email = {u.email.lower(): u for u in db.query(User).filter(func.lower(User.email).in_([p[1] for p in people])).all()}
    teams = {t.name_key: t for t in db.query(Team).all()}
    wanted: set[tuple[int, int]] = set()
    read_users: set[int] = set()
    for oid, email, name, department, enabled in people:
        # Keep foreign matches in the index: trying to create them again would
        # collide with a globally unique email or sign-in identity.
        user = by_oid.get(oid)
        existing_person = user or by_email.get(email)
        if existing_person is not None and existing_person.company_id != company_id:
            result.skipped_conflict += 1
            continue
        if user is not None:
            changes: dict[str, list[str | None]] = {}
            if user.display_name != name:
                changes["display_name"] = [user.display_name, name]
                user.display_name = name
            if (user.department or "") != department:
                changes["department"] = [user.department, department or None]
                user.department = department or None
            if changes:
                result.updated += 1
                audit.record(db, actor, "update", "user", user.id, f"Updated {user.email} from Entra", changes)
        else:
            user = by_email.get(email)
            if user is not None:
                if user.entra_object_id is not None:
                    result.skipped_conflict += 1  # linked to another Entra identity: leave it alone
                    continue
                if not user.department and department:
                    user.department = department
                    result.updated += 1
                    audit.record(db, actor, "update", "user", user.id, f"Set the department of {user.email} from Entra",
                                 {"department": [None, department]})
            elif not enabled:
                result.skipped_disabled += 1
                continue
            else:
                user = User(email=email, display_name=name, role=constants.DEFAULT_NEW_ROLE, password_hash=None, is_active=True,
                            department=department or None, entra_tenant_id=tenant, entra_object_id=oid,
                            company_id=company_id)
                db.add(user)
                db.flush()
                by_email[email] = user
                result.created += 1
                audit.record(db, actor, "create", "user", user.id, f"Added {email} from Entra (staff)",
                             {"email": [None, email], "role": [None, constants.DEFAULT_NEW_ROLE]})
        read_users.add(user.id)
        if not enabled or not department:
            continue
        team = teams.get(department.lower())
        if team is None:
            team = Team(name=department, name_key=department.lower(), source="entra")
            db.add(team)
            db.flush()
            teams[team.name_key] = team
            result.teams_created += 1
            audit.record(db, actor, "create", "team", team.id, f"Created team {department} from an Entra department")
        wanted.add((team.id, user.id))
    db.flush()
    existing = db.query(TeamMember).filter(TeamMember.user_id.in_(read_users)).all() if read_users else []
    have = {(m.team_id, m.user_id) for m in existing}
    team_by_id = {t.id: t for t in teams.values()}
    user_by_id = ({u.id: u for u in db.query(User).filter(User.id.in_(read_users)).all()}
                  if read_users else {})
    for member in existing:
        if member.source == "entra" and (member.team_id, member.user_id) not in wanted:
            carried = limit_tag_names(db, member.team_id)
            if carried:  # #328: leaving a limited team can lift a person's limit; leave a trace
                audit.record(db, actor, "update", "team", member.team_id,
                             f"Removed user {member.user_id} from a team that limits access to "
                             f"{', '.join(carried)} (Entra department change)")
            person = user_by_id.get(member.user_id)
            team_obj = team_by_id.get(member.team_id)
            email_label = person.email if person else str(member.user_id)
            team_label = team_obj.name if team_obj else str(member.team_id)
            # #121: audit every removed Entra team membership per person.
            audit.record(db, actor, "update", "user", member.user_id,
                         f"Removed {email_label} from team {team_label} (Entra department change)",
                         {"team": [team_label, None]})
            db.delete(member)
            result.members_removed += 1
    for team_id, user_id in wanted - have:
        db.add(TeamMember(team_id=team_id, user_id=user_id, source="entra"))
        result.members_added += 1
    db.flush()
    # Joiners and leavers (2.13.0): each matched person's account state. Never deactivates anyone.
    states = leavers.record_states(db, tenant, [(p[0], p[1], p[4]) for p in people], listed_oids, actor)
    result.message = (f"Read {len(listed)} accounts from Entra: {result.created} people added, {result.updated} updated, "
                      f"{result.teams_created} teams created, {result.members_added} memberships added and "
                      f"{result.members_removed} removed. Skipped: {result.skipped_guests} guests, "
                      f"{result.skipped_disabled} disabled accounts, {result.skipped_invalid} without a usable id or "
                      f"address, {result.skipped_conflict} linked to another Microsoft account. {states.describe()}")
    audit.record(db, actor, "import", "settings", None, tenant_message(tenant, config.tenant_id, result.message)[:500])
    return result


def _finish(db: Session, result: EntraResult, actor: str) -> EntraResult:
    row = db.get(AppSetting, LAST_IMPORT_KEY) or AppSetting(key=LAST_IMPORT_KEY)
    now = utcnow()
    row.value = {"at": now.isoformat(timespec="seconds"), "ok": result.ok, "message": result.message[:1000]}
    row.updated_at, row.updated_by = now, actor[:254]
    db.add(row)
    db.flush()
    # #268 (Task X4): a failure tells the Admins; an applied import checks the service desk sends
    notify_sources.import_finished(db, result.ok, actor)
    return result


def last_import(db: Session) -> dict | None:
    value = app_settings.get(db, LAST_IMPORT_KEY)
    return value if isinstance(value, dict) else None


def _auto_links(db: Session) -> None:
    """3.11.0 (#521 Slice 2B): re-run the auto-link rules this import feeds (app/connectors/services/link_rules.py).
    Each rule runs in a savepoint and a failure is logged, never raised, so the import's result stands."""
    from app.platform import extensions

    after = extensions.load().capability("links.after_event")
    if callable(after):
        after(db, "people")
