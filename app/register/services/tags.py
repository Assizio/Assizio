"""Tags, tag rules and limits (2.44.0, issue #82; docs/TAG-ACCESS-SPEC.md design calls 7 and 9 to 17). FINAL.

- The tag list: ``create_tag``, ``rename_tag``, ``delete_tag`` (Admins with no limit; the routes check).
- Hand tags: ``apply_form_tags`` reads the asset form's ``tags`` field (names, comma separated), refuses names not
  in the list and, for a limited person, changes outside their own limit tags or a result that keeps none of them.
  The rows are written when the asset is flushed.
- Rules that exist: ``evaluate_rule`` (the whole register), and the flush hook that rechecks every rule for every asset a
  flush inserted or changed (forms, the API, imports, syncs), in one query per rule.
- ``assets.tags`` stays a sorted copy of each asset's tag names (hand and rule), so search, CSV and the API read it.
- Limits that exist: ``limits_of`` and ``limited_by``. Owners: ``set_owner``.
- Saving and deleting rules, and limiting a person or team by tag, is paid: ee/intelligence/register/services/tag_admin.py
  (#1007). Core keeps enforcing the rules and limits already stored, so leaving the paid edition never opens the register.
Rule evaluation and every check that must see the whole register run inside ``access.unlimited``.

3.6.0 (issue #481, docs/TAG-ACCESS-SPEC.md "Broken rules"): a rule's stored filter is parsed strictly whenever it
runs. A rule whose filter no longer parses, or parses to nothing, is broken: it adds no tags, and the tags it had
added are removed (audited once, when they go) until the rule is saved again with a filter that works.
``rule_problem`` says why in plain words; ``check_rules_at_start`` withdraws broken rules when the app starts and
rechecks every rule once after each upgrade; ``rules_using`` lets categories and custom fields refuse a change that
would break a rule.
"""
from __future__ import annotations

from collections import defaultdict
from itertools import batched
from typing import Any, cast

from sqlalchemy import Table, bindparam, delete, event, insert, select, text, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from starlette.datastructures import QueryParams

from app import __version__
from app.models import AccessLimit, Asset, AssetTag, AuditEvent, SignInAccount, Tag, TagRule, Team, User, utcnow
from app.platform import extensions
from app.platform.services import access, app_settings, audit, companies, webhook_events
from app.platform.services.lock_ids import TAG_RULES_START_LOCK_ID
from app.register.services import asset_filters, categories, custom_fields, filter_ops

MAX_NAME = 100
MAX_PER_ASSET = 64
PENDING = "_hand_tag_ids"   # instance attribute: the hand tag ids a form asked for, written at flush
RULES_ACTOR = "tag rules"   # the audit actor when the register itself withdraws or rechecks rules (3.6.0)
RECHECKED_KEY = "tag_rules_rechecked_for"  # app setting: the version whose start-up rechecked every rule (3.6.0)
MAX_AUDIT_IDS = 200         # asset ids kept in one rule audit row (3.6.1); the counts are always whole
_TAGS: Table = cast(Table, AssetTag.__table__)


class TagError(ValueError):
    """A change was refused; the message is safe to show."""


class TagInUse(TagError):
    """A tag rule or an access limit still needs the tag."""


def clean(name: object) -> str:
    return " ".join(str(name or "").split())


def key_of(name: object) -> str:
    return clean(name).lower()


def all_tags(db: Session) -> list[Tag]:
    return db.query(Tag).order_by(Tag.name_key).all()


def by_keys(db: Session, keys: list[str]) -> dict[str, Tag]:
    if not keys:
        return {}
    return {tag.name_key: tag for tag in db.query(Tag).filter(Tag.name_key.in_(keys)).all()}


def _check_name(db: Session, name: str, ignore_id: int | None = None) -> str:
    name = clean(name)
    if not name:
        raise TagError("Enter a name for the tag.")
    if len(name) > MAX_NAME:
        raise TagError(f"A tag name can be at most {MAX_NAME} characters.")
    if "," in name:
        raise TagError("A tag name cannot contain a comma.")
    clash = db.query(Tag).filter(Tag.name_key == name.lower(), Tag.id != (ignore_id or 0)).first()
    if clash is not None:
        raise TagError(f"There is already a tag called {clash.name}.")
    return name


def create_tag(db: Session, name: str, actor: str) -> Tag:
    name = _check_name(db, name)
    tag = Tag(name=name, name_key=name.lower())
    db.add(tag)
    db.flush()
    audit.record(db, actor, "create", "tag", tag.id, f"Added the tag {name}")
    return tag


def rename_tag(db: Session, tag_id: object, name: str, actor: str) -> Tag:
    tag = _tag(db, tag_id)
    old = tag.name
    tag.name = _check_name(db, name, ignore_id=tag.id)
    tag.name_key = tag.name.lower()
    db.flush()
    with access.unlimited(db):
        refresh_copies(db, _assets_with(db, tag.id))
    audit.record(db, actor, "update", "tag", tag.id, f"Renamed the tag {old} to {tag.name}")
    return tag


def delete_tag(db: Session, tag_id: object, actor: str, viewer: User | None = None) -> None:
    """``viewer`` is who reads a refusal: it names nobody from a company they cannot open."""
    tag = _tag(db, tag_id)
    rule = db.query(TagRule).filter(TagRule.tag_id == tag.id).first()
    if rule is not None:
        raise TagInUse(f"The rule {rule.name} adds this tag. Delete the rule first.")
    with access.unlimited(db):
        # #327: a tag that limits people or teams cannot go; deleting it would hand them the whole register.
        limited = limited_by(db, tag.id, viewer)
        if limited:
            raise TagInUse(f"{tag.name} limits access for {', '.join(limited)}. Change their limits first.")
        touched = _assets_with(db, tag.id)
        db.execute(delete(_TAGS).where(_TAGS.c.tag_id == tag.id))
        tid = tag.id
        name = tag.name
        db.delete(tag)
        db.flush()
        refresh_copies(db, touched)
    # No count: the activity log shows this row to every company, and the tag may have been on another company's assets.
    audit.record(db, actor, "delete", "tag", tid, f"Deleted the tag {name}")


def limited_by(db: Session, tag_id: int, viewer: User | None = None) -> list[str]:
    """Who this tag limits (#327): people by email, teams as "team NAME", sorted. For a ``viewer``, people of a company
    they cannot open are counted, not named."""
    with access.unlimited(db):
        limited = db.execute(select(User.email, User.company_id).join(AccessLimit, AccessLimit.user_id == User.id)
                             .where(AccessLimit.tag_id == tag_id)).all()
        people = [email for email, company_id in limited
                  if viewer is None or companies.may_switch(viewer) or companies.in_reach(db, viewer, company_id)]
        hidden = len(limited) - len(people)
        teams = db.scalars(select(Team.name).join(AccessLimit, AccessLimit.team_id == Team.id)
                           .where(AccessLimit.tag_id == tag_id)).all()
    return (sorted(people) + sorted(f"team {name}" for name in teams)
            + ([f"{hidden} {'person' if hidden == 1 else 'people'} in another company"] if hidden else []))


def _tag(db: Session, tag_id: object) -> Tag:
    try:
        tag = db.get(Tag, int(cast(Any, tag_id)))
    except (TypeError, ValueError):
        tag = None
    if tag is None:
        raise TagError("That tag no longer exists.")
    return tag


def _assets_with(db: Session, tag_id: int) -> list[int]:
    return sorted(set(db.scalars(select(_TAGS.c.asset_id).where(_TAGS.c.tag_id == tag_id))))


# ------------------------------------------------------------------ hand tags (the asset form, the API, imports)

def tag_rows(db: Session, asset_id: int) -> list[tuple[int, int | None]]:
    """(tag id, rule id or None) for every tag row on the asset."""
    if asset_id is None:
        return []
    return [(row.tag_id, row.rule_id) for row in db.execute(
        select(_TAGS.c.tag_id, _TAGS.c.rule_id).where(_TAGS.c.asset_id == asset_id))]


def apply_form_tags(db: Session, asset: Asset, raw: object) -> list[str]:
    """Read the form's ``tags`` (names, comma separated) as the asset's hand tags; returns error messages.
    Names the asset already carries by a rule are left to the rule (design call 10). Called by
    services.assets.apply_asset_form, so the web form, the API and the CSV import share it."""
    names = [clean(part) for part in str(raw or "").split(",")]
    names = [name for name in names if name]
    keys: list[str] = []
    for name in names:
        if name.lower() not in keys:
            keys.append(name.lower())
    if len(keys) > MAX_PER_ASSET:
        return [f"Tags: at most {MAX_PER_ASSET} entries."]
    found = by_keys(db, keys)
    missing = [name for name in names if name.lower() not in found]
    if missing:
        return [f"Tags: \"{missing[0][:60]}\" is not in the tag list. An admin adds tags under Settings."]
    rows = tag_rows(db, asset.id)
    by_rule = {tag_id for tag_id, rule_id in rows if rule_id is not None}
    old_hand = {tag_id for tag_id, rule_id in rows if rule_id is None}
    new_hand = {found[key].id for key in keys if found[key].id not in by_rule or found[key].id in old_hand}
    limit = access.current(db)
    if limit is not None:
        changed = old_hand ^ new_hand
        if changed - limit:
            return ["Tags: you can add or remove only the tags your access is limited to."]
        if not (new_hand | by_rule) & limit:
            return ["Tags: keep at least one of the tags your access is limited to, or the asset would leave "
                    "your view."]
    setattr(asset, PENDING, sorted(new_hand))
    names_now = {tag.id: tag.name for tag in found.values()}
    if by_rule:
        names_now.update({tag.id: tag.name for tag in db.query(Tag).filter(Tag.id.in_(by_rule))})
    copy = sorted({names_now[i] for i in new_hand | by_rule}, key=str.lower)
    asset.tags = copy or None  # marks the asset changed, so the flush writes the rows
    return []


def _write_hand(db: Session, asset_id: int, wanted: list[int]) -> None:
    have = {tag_id for tag_id, rule_id in tag_rows(db, asset_id) if rule_id is None}
    gone = have - set(wanted)
    if gone:
        db.execute(delete(_TAGS).where(_TAGS.c.asset_id == asset_id, _TAGS.c.rule_id.is_(None),
                                       _TAGS.c.tag_id.in_(sorted(gone))))
    for tag_id in sorted(set(wanted) - have):
        db.execute(insert(_TAGS).values(asset_id=asset_id, tag_id=tag_id, rule_id=None, added_at=utcnow()))


# ------------------------------------------------------------------ the copy in assets.tags

def refresh_copies(db: Session, asset_ids) -> None:
    """Rewrite assets.tags for these assets from their tag rows (sorted names, None when there are none)."""
    ids = sorted(set(asset_ids))
    assets = cast(Table, Asset.__table__)
    for batch in batched(ids, 1000):
        rows = db.execute(select(assets.c.id, assets.c.company_id, assets.c.tags).where(
            assets.c.id.in_(batch)).order_by(assets.c.id).with_for_update())
        names: dict[int, set[str]] = defaultdict(set)
        for asset_id, name in db.execute(select(_TAGS.c.asset_id, Tag.name).join(Tag, Tag.id == _TAGS.c.tag_id)
                                         .where(_TAGS.c.asset_id.in_(batch))):
            names[asset_id].add(name)
        originals, edits = [], []
        for asset_id, company_id, previous in rows:
            copy = sorted(names.get(asset_id, ()), key=str.lower) or None
            if previous != copy:
                originals.append((company_id, asset_id, previous))
                edits.append({"asset_key": asset_id, "new_tags": copy})
            loaded = db.identity_map.get(db.identity_key(Asset, asset_id))
            if loaded is not None:
                set_committed_value(loaded, "tags", copy)
        if edits:
            db.execute(update(assets).where(assets.c.id == bindparam("asset_key"))
                       .values(tags=bindparam("new_tags")), edits)
            webhook_events.asset_edits(db, "tags", originals)


# ------------------------------------------------------------------ rules


def _plain_problem(db: Session, params: QueryParams) -> str | None:
    """Why a stored filter no longer works, in plain words, for what the register itself can make stale: a deleted
    category, a custom field deleted or deactivated, a choice no longer offered. None when none of those."""
    registry = categories.registry(db)
    for name in ("category", "not_category"):
        for value in filter_ops.values(params, name):
            if not registry.is_known(value):
                return f"the category {value[:60]} it filters on no longer exists"
    fields = {f.key: f for f in custom_fields.definitions(db)}
    for name in filter_ops.keys(params):
        if name.startswith(asset_filters.NOT_CUSTOM_PREFIX):
            key = name[len(asset_filters.NOT_CUSTOM_PREFIX):]
        elif name.startswith(asset_filters.CUSTOM_PREFIX):
            key = name[len(asset_filters.CUSTOM_PREFIX):]
        else:
            continue
        values = filter_ops.values(params, name)
        if not values:
            continue
        f = fields.get(key)
        if f is None:
            return f"the custom field {key[:60]} it filters on no longer exists"
        if not f.is_active:
            return f"the custom field {f.label} it filters on has been deactivated"
        options = {value for value, _label in asset_filters.custom_options(f)}
        if not options:
            return f"the custom field {f.label} it filters on can no longer be filtered on"
        for value in values:
            if value not in options:
                return f"the custom field {f.label} no longer offers the choice {value[:60]}"
    return None


def _rule_filter(db: Session, rule: TagRule) -> tuple[asset_filters.AssetFilter | None, str | None]:
    """(the rule's filter, None), or (None, why it is broken). Parsed strictly (3.6.0, #481): lenient parsing drops
    a stale part and the rule would match more assets than it was saved for, every asset when nothing is left."""
    params = QueryParams(rule.query or "")
    if "expr" in params:
        return None, "grouped filters cannot be used as tag rules"
    problem = _plain_problem(db, params)
    if problem is not None:
        return None, problem
    try:
        flt = asset_filters.parse(db, params, strict=True)
    except asset_filters.FilterError as exc:
        return None, f"part of its filter is no longer valid ({exc})"
    if not flt:
        return None, "its filter no longer chooses anything, so it would tag every asset"
    return flt, None


def rule_problem(db: Session, rule: TagRule) -> str | None:
    """Why the rule is broken, in plain words (shown on the rules page), or None when its filter works."""
    return _rule_filter(db, rule)[1]


def _matching(db: Session, flt: asset_filters.AssetFilter, among: list[int] | None = None) -> set[int]:
    query = asset_filters.apply(db.query(Asset.id), flt, db)
    if among is not None:
        query = query.filter(Asset.id.in_(among))
    return {row[0] for row in query.all()}


def _audit_ids(added: set[int], removed: set[int]) -> dict:
    """The ``changes`` of a rule's audit row (3.6.1, #487): whole counts, and the asset ids up to MAX_AUDIT_IDS each."""
    return {"added_count": len(added), "removed_count": len(removed),
            "added": sorted(added)[:MAX_AUDIT_IDS], "removed": sorted(removed)[:MAX_AUDIT_IDS]}


def _record_changes(db: Session, rule: TagRule, added: set[int], removed: set[int]) -> None:
    """One audit row for one rule's run, only when a tag row was added or removed. Core statements only (this runs
    inside the flush hook, where the ORM must not flush again)."""
    if not (added or removed):
        return
    tag_name = db.scalar(select(Tag.name).where(Tag.id == rule.tag_id)) or ""
    summary = (f"The rule {rule.name} tagged {len(added)} asset{'s' if len(added) != 1 else ''} {tag_name} and "
               f"untagged {len(removed)}")
    db.execute(insert(cast(Table, AuditEvent.__table__)).values(
        at=utcnow(), actor=RULES_ACTOR, action="update",
        entity_type="tag_rule", entity_id=rule.id,
        summary=summary[:500], changes=_audit_ids(added, removed)))


def _withdraw(db: Session, rule: TagRule, problem: str) -> set[int]:
    """A broken rule's tags come off every asset (not only ``among``): fail closed, because on a register that hit
    #481 the tag may be on every asset. Hand tags stay. Audited only when rows actually go, so a rule that stays
    broken is recorded once. Core statements only (this runs inside the flush hook); DELETE ... RETURNING counts
    only the rows this transaction removed, so two processes doing it at once record it once."""
    gone = set(db.scalars(delete(_TAGS).where(_TAGS.c.rule_id == rule.id).returning(_TAGS.c.asset_id)))
    if gone:
        tag_name = db.scalar(select(Tag.name).where(Tag.id == rule.tag_id)) or ""
        summary = (f"The rule {rule.name} stopped working: {problem}. Its tag {tag_name} was removed from "
                   f"{len(gone)} asset{'s' if len(gone) != 1 else ''} until the rule is fixed")
        db.execute(insert(cast(Table, AuditEvent.__table__)).values(
            at=utcnow(), actor=RULES_ACTOR, action="update",
            entity_type="tag_rule", entity_id=rule.id,
            summary=summary[:500], changes=_audit_ids(set(), gone)))
    return gone


def _sync_rule(db: Session, rule: TagRule, among: list[int] | None, *, record: bool = True) -> tuple[set[int], set[int]]:
    """Make the rule's rows match its filter, for ``among`` (or every asset). Returns (assets tagged, assets
    untagged). A broken rule (3.6.0) adds nothing and loses every row it had, wherever the asset is; it audits
    itself in ``_withdraw``. Otherwise one audit row per call, when something changed (3.6.1, #487), unless the
    caller writes its own (``record=False``, rule saves)."""
    flt, problem = _rule_filter(db, rule)
    if flt is None:
        return set(), _withdraw(db, rule, problem or "its filter cannot be used")
    match = _matching(db, flt, among)
    have_q = select(_TAGS.c.asset_id).where(_TAGS.c.rule_id == rule.id)
    if among is not None:
        have_q = have_q.where(_TAGS.c.asset_id.in_(among))
    have = set(db.scalars(have_q))
    gone, new = have - match, match - have
    if gone:
        db.execute(delete(_TAGS).where(_TAGS.c.rule_id == rule.id, _TAGS.c.asset_id.in_(sorted(gone))))
    now = utcnow()
    for asset_id in sorted(new):
        db.execute(insert(_TAGS).values(asset_id=asset_id, tag_id=rule.tag_id, rule_id=rule.id, added_at=now))
    if record:
        _record_changes(db, rule, new, gone)
    return new, gone


def _evaluate(db: Session, rule: TagRule, *, record: bool) -> tuple[set[int], set[int]]:
    with access.unlimited(db):
        added, removed = _sync_rule(db, rule, None, record=record)
        refresh_copies(db, added | removed)
    return added, removed


def evaluate_rule(db: Session, rule: TagRule) -> tuple[int, int]:
    """Apply one rule to the whole register with no person's limit. Returns (assets added, assets removed)."""
    added, removed = _evaluate(db, rule, record=True)
    return len(added), len(removed)


def recheck(db: Session, asset_ids) -> set[int]:
    """Recheck every rule for these assets (one query per rule); returns the assets whose rule tags changed."""
    ids = sorted({int(i) for i in asset_ids if i is not None})
    if not ids:
        return set()
    changed: set[int] = set()
    with access.unlimited(db):
        for rule in db.query(TagRule).order_by(TagRule.id).all():
            added, removed = _sync_rule(db, rule, ids)
            changed |= added | removed
    return changed


def check_rules_at_start(db: Session) -> set[int]:
    """At start-up (app/main.py create_app, after the migrations; 3.6.0, #481): withdraw the tags of every broken
    rule, and once per release recheck every rule in full, so tags a rule spread before the fix, while part of its
    filter was stale, come off at the upgrade and not only when each asset is next saved. Safe to run again and in
    several processes at once: a transaction lock makes them take turns, a rule already withdrawn has no rows left,
    and the recheck is marked done for this version. Returns the assets whose tags changed; the caller commits."""
    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": TAG_RULES_START_LOCK_ID})
    rules = db.query(TagRule).order_by(TagRule.id).all()
    if not rules:
        return set()
    changed: set[int] = set()
    full = app_settings.get(db, RECHECKED_KEY) != __version__
    added = removed = 0
    with access.unlimited(db):
        for rule in rules:
            if full or rule_problem(db, rule) is not None:
                new, gone = _sync_rule(db, rule, None)
                added += len(new)
                removed += len(gone)
                changed |= new | gone
        refresh_copies(db, changed)
    if full:
        app_settings.set(db, RECHECKED_KEY, __version__, RULES_ACTOR,
                         summary=f"Rechecked every tag rule after starting {__version__}: {added} asset tags "
                                 f"added, {removed} removed")
    return changed


def save_rule(db: Session, form: dict, actor: str, rule: TagRule | None = None) -> TagRule | None:
    """Saving a rule belongs to Assizio Intelligence. Without it nothing is stored and the answer is None: the demo data
    loader calls this in every edition."""
    save = extensions.load().capability("tags.save_rule")
    return save(db, form, actor, rule) if callable(save) else None


def rules_using(db: Session, *, category: str | None = None, field: str | None = None,
                choices: list[str] | None = None) -> list[str]:
    """Names of the rules whose filter names this category key ("is" or "is not"), or this custom field (any of its
    values, or with ``choices`` one of those), sorted. Categories and custom fields refuse a change that would break
    them (3.6.0, #481)."""
    names: list[str] = []
    for rule in db.query(TagRule).order_by(TagRule.name_key).all():
        params = QueryParams(rule.query or "")
        if category is not None and category in (filter_ops.values(params, "category")
                                                 + filter_ops.values(params, "not_category")):
            names.append(rule.name)
        elif field is not None:
            values = (filter_ops.values(params, asset_filters.CUSTOM_PREFIX + field)
                      + filter_ops.values(params, asset_filters.NOT_CUSTOM_PREFIX + field))
            if values and (choices is None or set(values) & set(choices)):
                names.append(rule.name)
    return names


def used_by_rules(what: str, names: list[str]) -> str:
    """The refusal when a change would break tag rules: "WHAT is used by the tag rule 'X'. Change the rule first." """
    if len(names) == 1:
        return f"{what} is used by the tag rule '{names[0]}'. Change the rule first."
    quoted = ", ".join(f"'{name}'" for name in names)
    return f"{what} is used by the tag rules {quoted}. Change the rules first."


@event.listens_for(Session, "after_flush")
def _after_flush(session: Session, _context) -> None:
    """Write hand tags a form asked for, then recheck every rule for the assets this flush inserted or changed
    (design call 12). Runs with no person's limit. Core statements only, so it never flushes again."""
    touched: list[int] = []
    for obj in list(session.new) + list(session.dirty):
        if isinstance(obj, Asset) and obj.id is not None:
            touched.append(obj.id)
            wanted = obj.__dict__.pop(PENDING, None)
            if wanted is not None:
                with access.unlimited(session):
                    _write_hand(session, obj.id, wanted)
    if not touched:
        return
    with access.unlimited(session):
        changed = recheck(session, touched)  # one query for the rule list, then one per rule
        if changed:
            refresh_copies(session, changed)


# ------------------------------------------------------------------ limits and owners

def limits_of(db: Session, *, user: User | None = None, team: Team | None = None) -> list[Tag]:
    if (user is None) == (team is None):
        raise ValueError("a person or a team")
    q = db.query(Tag).join(AccessLimit, AccessLimit.tag_id == Tag.id)
    if user is not None:
        q = q.filter(AccessLimit.user_id == user.id)
    else:
        assert team is not None
        q = q.filter(AccessLimit.team_id == team.id)
    return q.order_by(Tag.name_key).all()


def set_owner(db: Session, actor: User, target: User, value: bool) -> None:
    """Make an admin an Owner or not. Only an Owner may (design call 15); an Owner cannot be limited, so their
    own limit rows go."""
    from sqlalchemy import text

    from app.platform.services.lock_ids import ADMIN_CHANGE_LOCK_ID

    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": ADMIN_CHANGE_LOCK_ID})
    db.expire_all()
    if not (actor.role == "admin" and actor.is_owner and actor.is_active):
        raise TagError("Only an Owner can make or unmake an Owner.")
    if value and target.role != "admin":
        raise TagError("Only an Admin can be made an Owner.")
    if not value and target.is_owner and target.is_active and target.role == "admin":
        others = (db.query(User).join(SignInAccount, SignInAccount.person_id == User.id)
                  .filter(SignInAccount.is_owner.is_(True), SignInAccount.role == "admin",
                          User.is_active.is_(True), User.id != target.id).count())
        if not others:
            raise TagError("You are the only Owner. Make someone else an Owner first.")
    apply_owner(db, target, value, actor.email)


def apply_owner(db: Session, target: User, value: bool, actor: str) -> None:
    """The change itself, audited, with no check of who asked: set_owner and app/platform/services/ownership.py check that
    first. A new Owner's own limit rows go."""
    if bool(target.is_owner) == bool(value):
        return
    target.is_owner = bool(value)
    dropped: list[str] = []
    if value:
        dropped = [tag.name for tag in limits_of(db, user=target)]
        db.query(AccessLimit).filter(AccessLimit.user_id == target.id).delete(synchronize_session=False)
    db.flush()
    note = f"; their own access limits ({', '.join(sorted(dropped))}) were removed" if dropped else ""
    audit.record(db, actor, "update", "user", target.id,
                 f"{'Made' if value else 'Removed'} {target.email} {'an Owner' if value else 'as an Owner'}{note}")
