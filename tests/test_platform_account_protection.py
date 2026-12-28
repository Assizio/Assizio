"""Owner-only personal rotation and browser sessions across account disablement.

Core's tests. Those that need ee/ are in ee/tests/test_platform_account_protection.py.
"""

import pytest

from tests.test_password_reset_foundation import _user  # noqa: F401
from tests.test_sign_in_session import PW, _sign_in  # noqa: F401


@pytest.mark.parametrize("action", ["deactivate", "edit"])
def test_disable_and_reactivate_never_restores_a_browser_session(app, db, admin_client, action):
    person = _user(db, password=PW)
    old = _sign_in(app, person.email)
    second = _sign_in(app, person.email)
    control = _sign_in(app, _user(db, "other@example.test", password=PW).email)
    url = f"/admin/users/{person.id}"
    data = dict(csrf_token=admin_client.csrf_token, role=person.role, display_name=person.display_name)
    assert admin_client.post(f"{url}/{action}", data=data).status_code == 303
    db.refresh(person)
    assert not person.is_active and second.get("/account").status_code == 303
    assert admin_client.post(f"{url}/edit", data=dict(data, is_active="on")).status_code == 303
    db.refresh(person)
    assert person.is_active and not person.mfa_secret
    # This browser never contacted the server while the account was disabled.
    response = old.get("/account")
    assert response.status_code == 303 and "/login" in response.headers["location"]
    fresh = _sign_in(app, person.email)
    assert fresh.get("/account").status_code == control.get("/account").status_code == 200
    assert admin_client.post(f"{url}/edit", data=dict(data, is_active="on")).status_code == 303
    assert fresh.get("/account").status_code == 200
