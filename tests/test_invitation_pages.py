"""Invitation emails (2.16.0), task I1: the pages an admin sees (docs/INVITATIONS-SPEC.md).

The invitation choice on New user, the Send invitation form on the user edit page, and the
Invitations help section. The service and route behaviour is tests/test_invitations_foundation.py.
"""
from __future__ import annotations

import re
from datetime import timedelta

from lxml.html import HtmlElement, document_fromstring

from app.models import AuditEvent, PasswordReset, User, UserInvitation, utcnow
from app.platform.services import invitations
from tests.test_invitations_foundation import mail_on, admin, _person, fake_smtp  # noqa: F401
from tests.html_query import legend_texts, legends, one, text


def _invite_radios(page: str) -> dict[str, HtmlElement]:
    group = one([label.getparent() for label in legends(page) if text(label) == "How they get a password"],
                "password choices")
    radios = group.xpath(".//label/input[@type='radio'][@name='invite']")
    assert len(radios) == 2
    choices = {radio.get("value"): radio for radio in radios}
    assert set(choices) == {"yes", ""}
    assert text(choices["yes"].getparent()) == "Send an invitation email (they choose their own password)"
    assert text(choices[""].getparent()) == "Set a password now"
    return choices


def _checked(page: str) -> list[str]:
    return [value for value, radio in _invite_radios(page).items() if "checked" in radio.attrib]


def _invite_button(page: str, user_id: int) -> str:
    group = one([label.getparent() for label in legends(page) if text(label) == "Invitation"], "Invitation")
    form = one(group.xpath(".//form[@method='post'][@action=$url]", url=f"/admin/users/{user_id}/invite"),
               "send invitation form")
    return text(one(form.xpath(".//button[@type='submit']"), "send invitation button"))


def _post_invite(admin_client, user):
    return admin_client.post(f"/admin/users/{user.id}/invite",
                             data={"csrf_token": admin_client.csrf_token})


def _post_forms(page: str) -> list[HtmlElement]:
    forms = document_fromstring(page).xpath("//form[@method='post']")
    assert forms, "no POST form found"
    return forms


# ---------------------------------------------------------------- New user: the choice
def test_new_user_offers_both_choices_when_mail_on(admin_client, mail_on):
    page = admin_client.get("/admin/users/new").text
    assert "disabled" not in _invite_radios(page)["yes"].attrib


def test_new_user_invitation_checked_by_default_when_mail_on(admin_client, mail_on):
    page = admin_client.get("/admin/users/new").text
    assert _checked(page) == ["yes"]


def test_new_user_mail_off_disables_the_invitation_radio(admin_client):
    page = admin_client.get("/admin/users/new").text
    assert "disabled" in _invite_radios(page)["yes"].attrib


def test_new_user_mail_off_explains_why(admin_client):
    page = admin_client.get("/admin/users/new").text
    assert "Email sending is not set up. Set it up under Settings, Email and notifications first." in page


def test_new_user_mail_off_checks_set_a_password(admin_client):
    page = admin_client.get("/admin/users/new").text
    assert _checked(page) == [""]


def test_new_user_mail_on_does_not_warn_about_email(admin_client, mail_on):
    page = admin_client.get("/admin/users/new").text
    assert "Email sending is not set up" not in page


def test_invitation_radios_are_inside_their_labels(admin_client, mail_on):
    page = admin_client.get("/admin/users/new").text
    assert set(_invite_radios(page)) == {"yes", ""}


def test_refused_post_keeps_the_invitation_choice(admin_client, mail_on):
    page = admin_client.post("/admin/users/new", data={
        "csrf_token": admin_client.csrf_token, "email": "kept@example.test",
        "display_name": "", "role": "viewer", "invite": "yes"}).text
    assert "Name is required." in page and _checked(page) == ["yes"]


def test_refused_post_keeps_the_password_choice(admin_client, mail_on):
    page = admin_client.post("/admin/users/new", data={
        "csrf_token": admin_client.csrf_token, "email": "kept@example.test",
        "display_name": "Kept", "role": "viewer", "invite": "",
        "password": "short", "confirm_password": "short"}).text
    assert _checked(page) == [""]


# ---------------------------------------------------------------- New user: the password fieldset
def test_initial_password_inputs_are_not_required(admin_client, mail_on):
    page = admin_client.get("/admin/users/new").text
    for field in ("password", "confirm_password"):
        password = one(document_fromstring(page).xpath("//input[@type='password'][@id=$key]", key=field), field)
        assert "required" not in password.attrib


def test_initial_password_help_mentions_invitation(admin_client, mail_on):
    page = admin_client.get("/admin/users/new").text
    assert "Leave blank when sending an invitation." in page


# ---------------------------------------------------------------- edit page: the invitation fieldset
def test_edit_page_offers_send_invitation(admin_client, db, mail_on):
    user = _person(db, email="plain@example.test")
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    assert "Invitation" in legend_texts(page)
    assert _invite_button(page, user.id) == "Send invitation"


def test_edit_page_states_the_link_rule_when_none_is_open(admin_client, db, mail_on):
    user = _person(db, email="plain@example.test")
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    assert "The link works once, for 72 hours." in page


def test_edit_page_hours_come_from_the_service(admin_client, db, mail_on, monkeypatch):
    monkeypatch.setattr(invitations, "VALID_HOURS", 12)
    user = _person(db, email="plain@example.test")
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    assert "The link works once, for 12 hours." in page


def test_edit_page_offers_a_new_invitation_with_the_open_dates(admin_client, db, mail_on):
    user = _person(db, email="plain@example.test")
    assert _post_invite(admin_client, user).status_code == 303
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    assert _invite_button(page, user.id) == "Send a new invitation"
    dates = re.search(r"An invitation sent on (.+?) can be used until (.+?)\. A new one cancels it\.",
                      page)
    assert dates and dates.group(1).strip() and dates.group(2).strip()
    assert dates.group(1) != dates.group(2)


def test_invitation_fieldset_follows_the_reset_password_form(admin_client, db, mail_on):
    user = _person(db, email="plain@example.test")
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    labels = legend_texts(page)
    assert labels.index("Reset password") < labels.index("Invitation")


def test_edit_page_problem_for_an_account_with_a_password(admin_client, db, mail_on):
    user = _person(db, email="pw@example.test", password_hash="already-hashed")
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    assert "This account already has a password." in page
    assert not document_fromstring(page).xpath("//*[@action=$url]", url=f"/admin/users/{user.id}/invite")


def test_edit_page_problem_for_an_inactive_account(admin_client, db, mail_on):
    user = _person(db, email="gone@example.test", is_active=False)
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    assert "Only an active account can be invited." in page
    assert not document_fromstring(page).xpath("//*[@action=$url]", url=f"/admin/users/{user.id}/invite")


def test_edit_page_problem_without_email_sending(admin_client, db):
    user = _person(db, email="nomail@example.test")
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    assert "Email sending is not set up" in page
    assert not document_fromstring(page).xpath("//*[@action=$url]", url=f"/admin/users/{user.id}/invite")


# ---------------------------------------------------------------- edit page: sending
def test_posting_the_edit_page_form_creates_an_invitation(admin_client, db, mail_on):
    user = _person(db, email="sent@example.test")
    response = _post_invite(admin_client, user)
    assert response.status_code == 303
    assert response.headers["location"] == f"/admin/users/{user.id}/edit"
    row = db.query(UserInvitation).filter_by(user_id=user.id).one()
    assert row.used_at is None and row.cancelled_at is None


def test_posting_the_edit_page_form_flashes_on_the_edit_page(admin_client, db, mail_on):
    user = _person(db, email="sent@example.test")
    assert _post_invite(admin_client, user).status_code == 303
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    assert "Invitation sent to sent@example.test" in page


def test_posting_the_invite_route_needs_the_csrf_token(admin_client, db, mail_on):
    user = _person(db, email="sent@example.test")
    assert admin_client.post(f"/admin/users/{user.id}/invite",
                             data={}).status_code == 403
    assert db.query(UserInvitation).count() == 0


# ---------------------------------------------------------------- csrf on every POST form
def test_new_user_post_form_carries_the_csrf_token_mail_on(admin_client, mail_on):
    for form in _post_forms(admin_client.get("/admin/users/new").text):
        assert form.xpath(".//input[@name='csrf_token']")


def test_new_user_post_form_carries_the_csrf_token_mail_off(admin_client):
    for form in _post_forms(admin_client.get("/admin/users/new").text):
        assert form.xpath(".//input[@name='csrf_token']")


def test_edit_page_post_forms_all_carry_the_csrf_token(admin_client, db, mail_on):
    user = _person(db, email="plain@example.test")
    for form in _post_forms(admin_client.get(f"/admin/users/{user.id}/edit").text):
        assert form.xpath(".//input[@name='csrf_token']")


def test_edit_page_without_email_post_forms_all_carry_the_csrf_token(admin_client, db):
    user = _person(db, email="nomail@example.test")
    for form in _post_forms(admin_client.get(f"/admin/users/{user.id}/edit").text):
        assert form.xpath(".//input[@name='csrf_token']")


# ---------------------------------------------------------------- help and escaping
def test_help_page_explains_invitations(admin_client):
    page = admin_client.get("/help/signing-in").text
    assert "Invitations" in [text(h) for h in document_fromstring(page).iter("h2")]
    assert "choose their own password" in page
    assert "works once, for 72 hours" in page
    assert "sending a new one cancels the old one" in page
    assert '<a href="/admin/email">Email</a>' in page
    assert "fingerprint" in page
    assert "email log" in page


def test_help_page_says_microsoft_accounts_and_sign_in(admin_client):
    page = admin_client.get("/help/signing-in").text
    assert "must sign in with Microsoft" in page
    assert "does not sign the person in" in page


def test_edit_page_escapes_a_script_in_the_display_name(admin_client, db, mail_on):
    user = _person(db, email="xss@example.test", display_name="<script>alert(1)</script>")
    page = admin_client.get(f"/admin/users/{user.id}/edit").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)</script>" not in page


def _unavailable(admin_client, person, message):
    page = admin_client.get("/admin/users/new").text
    assert message in page and "disabled" in _invite_radios(page)["yes"].attrib
    assert _checked(page) == [""]
    edit = admin_client.get(f"/admin/users/{person.id}/edit").text
    assert message in edit and f"/admin/users/{person.id}/invite" not in edit
    refused = admin_client.post("/admin/users/new", data={
        "csrf_token": admin_client.csrf_token, "email": "another@example.test",
        "display_name": "Another", "role": "viewer", "invite": "yes"})
    assert refused.status_code == 200 and message in refused.text and _checked(refused.text) == [""]


def test_missing_or_insecure_register_address_disables_invitations(app, admin_client, db, mail_on, monkeypatch):
    from dataclasses import replace

    from app.platform.services import app_settings, site

    person = _person(db)
    app_settings.set(db, site.REGISTER_ADDRESS_KEY, "", "test")
    db.commit()
    _unavailable(admin_client, person, "address is not set (Settings, Email and notifications)")
    assert site.save_register_address(db, "http://assets.example.org", False, "test") == []
    db.commit()
    monkeypatch.setattr(app.state, "settings", replace(app.state.settings, session_https_only=True))
    _unavailable(admin_client, person, "Invitation links must use https")
    assert not db.query(UserInvitation).count()


def test_password_policy_applies_before_offering_an_invitation(app, admin_client, db, admin, mail_on, monkeypatch):
    from app.platform.services import sso

    admin.is_break_glass = True
    db.commit()
    monkeypatch.setattr(app.state, "sign_in_policy", sso.SignInPolicy(sso_enabled=True, password_sign_in=False))
    _unavailable(admin_client, _person(db), "Settings, People and sign-in, Sign-in")
    assert not db.query(UserInvitation).count()


# ---------------------------------------------------------------- a corrected email address (after 3.19.1)
def _links(db, user_id):
    db.expire_all()
    return (db.query(UserInvitation).filter_by(user_id=user_id).all()
            + db.query(PasswordReset).filter_by(user_id=user_id).all())


def _with_links(db, **kw):
    person = User(email="wrong.person@example.org", display_name="New Starter", role="viewer", is_active=True, **kw)
    db.add(person)
    db.commit()
    later = utcnow() + timedelta(hours=1)
    db.add_all([UserInvitation(user_id=person.id, token_sha256="a" * 64, created_at=utcnow(), expires_at=later,
                               created_by="test"),
                PasswordReset(user_id=person.id, token_sha256="b" * 64, created_at=utcnow(), expires_at=later)])
    db.commit()
    return person


def _edit(admin_client, person_id, email):
    return admin_client.post(f"/people/{person_id}/edit", data={
        "csrf_token": admin_client.csrf_token, "display_name": "New Starter", "email": email},
        follow_redirects=True)


def test_changing_an_email_cancels_the_links_sent_to_the_old_one(db, admin_client):
    person = _with_links(db)
    page = _edit(admin_client, person.id, "right.person@example.org")
    assert page.status_code == 200
    assert "links sent to the old address no longer work" in page.text and "Send a new invitation." in page.text
    assert all(row.cancelled_at is not None for row in _links(db, person.id))
    line = db.query(AuditEvent).filter(AuditEvent.summary.like("Cancelled %")).one()
    assert (line.entity_type, line.entity_id, line.actor) == ("user", person.id, "admin@example.test")
    assert "wrong.person@example.org" in line.summary


def test_a_change_of_letter_case_keeps_the_links(db, admin_client):
    person = _with_links(db)
    person.email = "Wrong.Person@example.org"
    db.commit()
    page = _edit(admin_client, person.id, "wrong.person@example.org")
    assert "no longer work" not in page.text
    assert all(row.cancelled_at is None for row in _links(db, person.id))


def test_any_code_that_changes_an_email_cancels_the_links(db):
    person = _with_links(db)
    person.email = "elsewhere@example.org"
    db.commit()
    assert all(row.cancelled_at is not None for row in _links(db, person.id))
