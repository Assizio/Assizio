"""Gaps the invitation mutation script found in tests/test_invitations_foundation.py (which is FINAL)."""
from __future__ import annotations

from app.models import EmailLog, User, UserInvitation
from app.platform.services import site
from tests.test_invitations_foundation import fake_smtp  # noqa: F401


def test_new_user_invitation_without_email_set_up_is_refused_and_sends_nothing(admin_client, db, fake_smtp):
    # The register address is valid, so the only thing wrong is that email sending is not set up.
    assert site.save_register_address(db, "https://assets.example.org", False, "test") == []
    db.commit()
    page = admin_client.post("/admin/users/new", data={
        "csrf_token": admin_client.csrf_token, "email": "fresh@example.test", "display_name": "Fresh",
        "role": "viewer", "invite": "yes"})
    assert page.status_code == 200
    assert "Email sending is not set up, so an invitation cannot be sent." in page.text
    assert db.query(User).filter_by(email="fresh@example.test").count() == 0
    assert db.query(UserInvitation).count() == 0 and db.query(EmailLog).count() == 0
    assert not [c for c in fake_smtp["smtp"].calls if c[0] == "send"]
