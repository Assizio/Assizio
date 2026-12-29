"""Regression tests for the Wave 2 Core bug-burn batch (#118, #120, #121, #127, #128, #153, #155)."""
from __future__ import annotations

from datetime import date, timedelta

from app.collaboration.services import confirmations as cf
from app.collaboration.services import notifications
from app.connectors.base import FieldSpec
from app.models import Asset, AssetConfirmation, AuditEvent, Category, Company, Integration, SoftwareRequest, SourceRecord, Team, User
from app.platform.services import mail, sso
from app.register.services import assets as asset_service
from app.register.services import entra_states, search_scope, teams, warranty
from tests.test_confirmation_foundation import ACTOR, CLIENT, NOW, OID, SECRET, TENANT, TODAY, Graph, _configure, _person, _team, _user


# ------------------------------------------------------------------ #118: preserve manual next_review + single SQL + audit
def test_118_settings_toggle_and_manual_override_preserved(db, make_asset):
    # Hardware uses default (12m); software has its own category override (6m).
    sw_cat = db.get(Category, "software")
    sw_cat.confirm_every_months = 6
    db.commit()

    auto_hw = make_asset(name="Auto HW", category="hardware")
    auto_hw.last_reviewed, auto_hw.next_review = date(2026, 1, 31), date(2027, 1, 31)
    manual_hw = make_asset(name="Manual HW", category="hardware")
    manual_hw.last_reviewed, manual_hw.next_review = date(2026, 1, 31), date(2027, 3, 15)  # manual override
    own_freq_hw = make_asset(name="Own Freq HW", category="hardware", confirm_every_months=3)
    own_freq_hw.last_reviewed, own_freq_hw.next_review = date(2026, 1, 31), date(2026, 4, 30)
    auto_sw = make_asset(name="Auto SW", category="software")
    auto_sw.last_reviewed, auto_sw.next_review = date(2026, 1, 31), date(2026, 7, 31)
    db.commit()

    # Toggling sightings_count without changing default_months must not touch any next_review.
    assert cf.save(db, {"default_months": "12", "sightings_count": "on"}, ACTOR) == []
    db.commit()
    db.expire_all()
    assert db.get(Asset, manual_hw.id).next_review == date(2027, 3, 15)
    assert db.get(Asset, auto_hw.id).next_review == date(2027, 1, 31)

    # Changing default_months from 12 -> 1 moves only auto_hw (clamping Jan 31 -> Feb 28), preserving manual/own/software.
    assert cf.save(db, {"default_months": "1", "sightings_count": "on"}, ACTOR) == []
    db.commit()
    db.expire_all()
    assert db.get(Asset, auto_hw.id).next_review == date(2026, 2, 28)
    assert db.get(Asset, manual_hw.id).next_review == date(2027, 3, 15)
    assert db.get(Asset, own_freq_hw.id).next_review == date(2026, 4, 30)
    assert db.get(Asset, auto_sw.id).next_review == date(2026, 7, 31)
    assert db.query(AuditEvent).filter(AuditEvent.summary.contains("Recalculated next review date")).count() == 1

    # Changing software category from 6 -> 4 updates auto_sw, preserves a manual software override.
    manual_sw = make_asset(name="Manual SW", category="software")
    manual_sw.last_reviewed, manual_sw.next_review = date(2026, 1, 31), date(2026, 9, 1)
    db.commit()
    assert cf.set_category_months(db, sw_cat, "4", ACTOR) == []
    db.commit()
    db.expire_all()
    assert db.get(Asset, auto_sw.id).next_review == date(2026, 5, 31)
    assert db.get(Asset, manual_sw.id).next_review == date(2026, 9, 1)

    # Clearing software category frequency ("") moves auto_sw back to default (1m) with leap-year check, keeps manual_sw.
    leap = make_asset(name="Leap SW", category="software")
    leap.last_reviewed, leap.next_review = date(2024, 1, 31), date(2024, 5, 31)
    db.commit()
    assert cf.set_category_months(db, sw_cat, "", ACTOR) == []
    db.commit()
    db.expire_all()
    assert db.get(Asset, leap.id).next_review == date(2024, 2, 29)
    assert db.get(Asset, manual_sw.id).next_review == date(2026, 9, 1)
    assert cf.recalculate(db) >= 0


# ------------------------------------------------------------------ #120: new asset blank next_review computed from last_reviewed
def test_120_new_asset_with_last_reviewed_computes_blank_next_review(db, settings):
    asset = Asset(company_id=1)
    form = {
        "name": "Fresh Laptop",
        "category": "hardware",
        "lifecycle_stage": "in_use",
        "currency": "GBP",
        "last_reviewed": "2026-06-01",
        "next_review": "",
    }
    errors = asset_service.apply_asset_form(asset, form, db, settings)
    assert errors == []
    assert asset.last_reviewed == date(2026, 6, 1)
    assert asset.next_review == date(2027, 6, 1)  # default 12 months applied even when category == default

    # Explicit next_review on creation is preserved.
    explicit = Asset(company_id=1)
    errors = asset_service.apply_asset_form(explicit, {**form, "next_review": "2026-10-15"}, db, settings)
    assert errors == []
    assert explicit.next_review == date(2026, 10, 15)


# ------------------------------------------------------------------ #121: CSV savepoints, Entra per-person removal audit, linked-only leaver states
def test_121_csv_import_survives_concurrent_user_or_team_creation(db, monkeypatch):
    existing_user = _user(db, "race@example.test")
    existing_team = _team(db, "RaceOps")
    # Simulate a race where the initial pre-load missed records that already exist at flush time.
    real_query = db.query
    first_user_in = {"done": False}
    first_team_in = {"done": False}

    class _EmptyOnce:
        def __init__(self, real, flag):
            self._real, self._flag = real, flag

        def filter(self, *args, **kw):
            return _EmptyOnce(self._real.filter(*args, **kw), self._flag)

        def all(self):
            if not self._flag["done"]:
                self._flag["done"] = True
                return []
            return self._real.all()

        def __getattr__(self, name):
            return getattr(self._real, name)

    def _racy_query(*entities, **kw):
        q = real_query(*entities, **kw)
        if len(entities) == 1 and entities[0] is User and not first_user_in["done"]:
            return _EmptyOnce(q, first_user_in)
        if len(entities) == 1 and entities[0] is Team and not first_team_in["done"]:
            return _EmptyOnce(q, first_team_in)
        return q

    monkeypatch.setattr(db, "query", _racy_query)
    csv_bytes = b"email,display_name,department,team\nrace@example.test,Race Person,Ops,RaceOps\nfresh@example.test,Fresh,Ops,FreshTeam\n"
    result = teams.import_csv(db, csv_bytes, ACTOR, apply=True)
    db.commit()
    assert result.errors == []
    assert result.people_created == 1 and result.teams_created == 1
    assert db.query(User).filter_by(email="fresh@example.test").count() == 1
    assert db.query(Team).filter_by(name_key="freshteam").count() == 1
    # Existing user was added to existing team without crashing on IntegrityError.
    assert any(m.user_id == existing_user.id for m in teams.members_of(db, existing_team))

    # Cross-company email collision must be refused and never add a foreign user to this company's team.
    comp_b = Company(name="Company B", name_key="company b")
    db.add(comp_b)
    db.flush()
    foreign_user = _user(db, "foreign@companyb.test", company_id=comp_b.id)
    actor_a = _user(db, "admin_a@example.test", role="admin", company_id=1)
    cross = teams.import_csv(db, b"email,team\nforeign@companyb.test,LocalTeam\n", ACTOR, apply=True, actor_user=actor_a)
    assert any("another company" in e for e in cross.errors)
    assert db.query(Team).filter_by(name_key="localteam").count() == 0
    assert foreign_user.company_id == comp_b.id


def test_121_entra_removed_membership_audited_per_person_and_leavers_linked_only(db, settings):
    _configure(db, settings)
    linked = _user(db, "mover@example.test", entra_tenant_id=TENANT, entra_object_id=OID[0], department="Sales")
    unlinked = _user(db, "unlinked@example.test")
    sales = _team(db, "Sales")
    teams.add_member(db, sales, linked, ACTOR, source="entra")
    db.commit()

    graph = Graph([[
        _person(OID[0], "mover@example.test", name="Mover", dept="Finance"),
        _person(OID[1], "unlinked@example.test", name="Unlinked", dept="Finance", enabled=False),
    ]])
    result = teams.import_from_entra(db, settings.encryption_key, ACTOR, client_factory=graph.client)
    db.commit()
    assert result.ok and result.members_removed == 1

    # Per-person audit event recorded for removed Entra team membership.
    removal_audits = db.query(AuditEvent).filter(
        AuditEvent.entity_type == "user",
        AuditEvent.entity_id == linked.id,
        AuditEvent.summary.contains("Removed mover@example.test from team Sales"),
    ).all()
    assert len(removal_audits) == 1
    assert removal_audits[0].changes == {"team": ["Sales", None]}

    # Email-only unlinked user does NOT receive an Entra leaver state.
    db.refresh(unlinked)
    assert unlinked.entra_account_state is None
    changes = entra_states.record_states(db, TENANT, [(OID[1], unlinked.email, False)], {OID[0], OID[1]}, ACTOR)
    assert changes.disabled == 0
    db.refresh(unlinked)
    assert unlinked.entra_account_state is None

    # #117: short non-empty directory listing holds not_found transitions in Core entra_states too.
    extras = [
        _user(db, f"core117-{i}@example.test", entra_tenant_id=TENANT,
              entra_object_id=f"cccccccc-0000-0000-0000-{i:012d}", entra_account_state="enabled")
        for i in range(13)
    ]
    short = entra_states.record_states(
        db, TENANT, [(f"cccccccc-0000-0000-0000-{0:012d}", extras[0].email, True)],
        {f"cccccccc-0000-0000-0000-{0:012d}"}, ACTOR,
    )
    assert short.short_listing is True and short.not_found == 0
    for u in extras[1:]:
        db.refresh(u)
        assert u.entra_account_state == "enabled"


# ------------------------------------------------------------------ #127: auto-confirm requires recent last_seen AND active stage
def test_127_automatic_confirmation_requires_recent_last_seen_and_active_stage(db, make_asset):
    db.add(Integration(kind="intune", enabled=True, settings={"seen_within_days": "30"}))
    owner = _user(db, "owner127@example.test")

    active_recent = make_asset(name="Active recent", owner_id=owner.id, lifecycle_stage="in_use")
    stale_activity = make_asset(name="Stolen laptop", owner_id=owner.id, lifecycle_stage="in_use")
    no_activity = make_asset(name="Never checked in", owner_id=owner.id, lifecycle_stage="in_use")
    in_repair = make_asset(name="In repair", owner_id=owner.id, lifecycle_stage="in_repair")
    pending_disposal = make_asset(name="Pending disposal", owner_id=owner.id, lifecycle_stage="pending_disposal")
    lost = make_asset(name="Lost", owner_id=owner.id, lifecycle_stage="lost_stolen")
    retired_rec = make_asset(name="Retired record", owner_id=owner.id, lifecycle_stage="in_use")
    split_rows = make_asset(name="Split rows", owner_id=owner.id, lifecycle_stage="in_use")

    def _rec(asset, *, synced_days=1, seen_days=1, retired=False, ext_suffix=""):
        db.add(SourceRecord(
            source="intune",
            external_id=f"intune-{asset.id}{ext_suffix}",
            asset_id=asset.id,
            synced_at=NOW - timedelta(days=synced_days),
            last_seen=(NOW - timedelta(days=seen_days)) if seen_days is not None else None,
            retired_in_source=retired,
            first_listed_at=NOW - timedelta(days=90),
        ))

    _rec(active_recent, synced_days=1, seen_days=2)
    _rec(stale_activity, synced_days=1, seen_days=45)  # still listed by sync, but last_seen > 30d!
    _rec(no_activity, synced_days=1, seen_days=None)   # no activity date reported
    _rec(in_repair, synced_days=1, seen_days=1)
    _rec(pending_disposal, synced_days=1, seen_days=1)
    _rec(lost, synced_days=1, seen_days=1)
    # Retired record has fresh last_seen, live record has stale last_seen -> must NOT confirm.
    _rec(retired_rec, synced_days=1, seen_days=1, retired=True, ext_suffix="-old")
    _rec(retired_rec, synced_days=1, seen_days=60, retired=False, ext_suffix="-live")
    # Two live records with split timestamps: neither row satisfies both synced_at and last_seen -> must NOT confirm.
    _rec(split_rows, synced_days=1, seen_days=60, retired=False, ext_suffix="-a")
    _rec(split_rows, synced_days=60, seen_days=1, retired=False, ext_suffix="-b")
    db.commit()

    cf.save(db, {"default_months": "12", "sightings_count": "on"}, ACTOR)
    res = cf.run_automatic(db, today=TODAY, now=NOW)
    db.commit()
    assert res.confirmed == 1
    confirmed_ids = [r.asset_id for r in db.query(AssetConfirmation).all()]
    assert confirmed_ids == [active_recent.id]


# ------------------------------------------------------------------ #128: named Person takes precedence over Team everywhere
def test_128_person_owner_takes_precedence_over_team_everywhere(db, make_asset):
    alice = _user(db, "alice128@example.test", role="staff")
    bob = _user(db, "bob128@example.test", role="staff")
    team = _team(db, "Ops128", bob)

    both = make_asset(name="Both owners", owner_id=alice.id, owner_group="Ops128")
    team_only = make_asset(name="Team only", owner_group="Ops128")
    db.commit()

    # owner_role: Alice owns `both`; Bob (team member) does NOT own `both`, but DOES own `team_only`.
    assert cf.owner_role(db, both, alice) == (cf.KIND_OWNER, None)
    assert cf.owner_role(db, both, bob) is None
    assert cf.owner_role(db, team_only, bob) == (cf.KIND_OWNER, team)

    # my_assets: Alice sees `both`; Bob sees ONLY `team_only`.
    assert [r.asset.id for r in cf.my_assets(db, alice, TODAY)] == [both.id]
    assert [r.asset.id for r in cf.my_assets(db, bob, TODAY)] == [team_only.id]

    # search_scope.own_items_clause agrees with my_assets.
    bob_scope_ids = [a.id for a in db.query(Asset).filter(search_scope.own_items_clause(bob.id)).all()]
    assert both.id not in bob_scope_ids and team_only.id in bob_scope_ids

    # Report credits Alice for `both` and Ops128 for `team_only`.
    rows, owners = cf.report(db, TODAY)
    by_id = {r.asset.id: r for r in rows}
    assert by_id[both.id].owner_kind == "person" and by_id[team_only.id].owner_kind == "team"
    assert not notifications._staff_owns(db, bob, "asset", both.id)
    assert notifications._staff_owns(db, bob, "asset", team_only.id)


# ------------------------------------------------------------------ #153: strip pasted tokens/secrets, preserve passwords
def test_153_secrets_stripped_and_passwords_preserved(db, settings):
    key = settings.encryption_key
    # Mail: SMTP password preserves leading/trailing spaces; Graph client secret strips surrounding whitespace.
    assert mail.save(db, key, {
        "transport": "smtp",
        "from_address": "assets@example.org",
        "smtp_host": "smtp.example.org",
        "smtp_port": "587",
        "smtp_security": "starttls",
        "smtp_username": "mailer",
        "smtp_password": "  my pass with spaces  ",
        "graph_tenant_id": TENANT,
        "graph_client_id": CLIENT,
        "graph_client_secret": "  pasted-graph-secret \n ",
    }, ACTOR) == []
    db.commit()
    assert mail._secret(db, key, mail.SMTP_PASSWORD_KEY, "password") == "  my pass with spaces  "
    assert mail._secret(db, key, mail.GRAPH_SECRET_KEY, "client secret") == "pasted-graph-secret"

    # SSO & Entra people import strip pasted client secrets.
    assert sso.save(db, key, {
        "tenant_id": TENANT,
        "client_id": CLIENT,
        "redirect_base": "  https://assets.example.org/  ",
        "client_secret": "  sso-secret-123  ",
    }, ACTOR) == []
    assert teams.save_directory(db, key, {
        "tenant_id": TENANT,
        "client_id": CLIENT,
        "client_secret": "\tdir-secret-456\n",
    }, ACTOR) == []
    db.commit()
    assert sso.client_secret(db, key) == "sso-secret-123"
    assert teams._directory_secret(db, key) == "dir-secret-456"

    # Warranty key strips surrounding whitespace too.
    assert warranty.save_settings(db, key, {"lenovo_enabled": "1", "lenovo_key": "  lenovo-client-id  "}, ACTOR) == []
    db.commit()
    assert warranty._key(db, key, "lenovo") == "lenovo-client-id"

    # FieldSpec defaults preserve_whitespace=False (strips pasted API keys/secrets) and supports True for passwords.
    assert FieldSpec("client_secret", "Client secret", secret=True).preserve_whitespace is False
    assert FieldSpec("password", "Password", secret=True, preserve_whitespace=True).preserve_whitespace is True


def test_153_integration_save_strips_client_secret(admin_client, app, db):
    res = admin_client.post(
        "/integrations/intune",
        data={
            "csrf_token": admin_client.csrf_token,
            "tenant_id": f"  {TENANT}  ",
            "client_id": f"  {CLIENT}  ",
            "client_secret": "  pasted-intune-secret\n ",
        },
        follow_redirects=False,
    )
    assert res.status_code == 303
    row = db.query(Integration).filter_by(kind="intune").one()
    secrets = app.state.secret_box.decrypt(row.secrets_encrypted)
    assert secrets["client_secret"] == "pasted-intune-secret"


# ------------------------------------------------------------------ #155: NULLs always last on date/nullable sorts (asc & desc)
def test_155_asset_list_sorts_null_dates_last_in_both_directions(admin_client, db, make_asset):
    make_asset(name="No Review Date", next_review=None, warranty_end=None)
    make_asset(name="Early Review", next_review=date(2026, 3, 1), warranty_end=date(2026, 3, 1))
    make_asset(name="Late Review", next_review=date(2027, 9, 1), warranty_end=date(2027, 9, 1))
    db.add_all([
        SoftwareRequest(application_name="Undecided App", decision="approved", decision_date=None),
        SoftwareRequest(application_name="Old Decided App", decision="approved", decision_date=date(2025, 1, 1)),
        SoftwareRequest(application_name="New Decided App", decision="approved", decision_date=date(2026, 11, 1)),
    ])
    db.commit()

    for col in ("next_review", "warranty_end"):
        asc_html = admin_client.get(f"/assets?sort={col}&dir=asc").text
        assert asc_html.index("Early Review") < asc_html.index("Late Review") < asc_html.index("No Review Date")

        desc_html = admin_client.get(f"/assets?sort={col}&dir=desc").text
        assert desc_html.index("Late Review") < desc_html.index("Early Review") < desc_html.index("No Review Date")

    req_html = admin_client.get("/requests").text
    assert req_html.index("New Decided App") < req_html.index("Old Decided App") < req_html.index("Undecided App")
