"""Each private history keeps its permitted scope and limits before matching."""

import pytest

from app.models import Company, Integration, IntegrationRun
from tests.helpers_ai_access_pages import _signed_in, _user  # noqa: F401
from tests.test_admin_lists import column_headers, condition, group, match_total  # noqa: F401
from tests.test_mail_admin_pages import add_log  # noqa: F401


def test_email_log_scope_grouped_search_and_projection(admin_client, db):
    path = "/admin/email/log"
    add_log(db, count=55)
    add_log(db, recipient="delivery@example.test", status="failed", error="Unable to deliver")
    params = {"q": "delivery", "expr": group(condition("result", "is", "failed"),
                                            condition("when", "within", "2")),
              "columns": "result,when,recipient"}
    page = admin_client.get(path, params=params)
    assert "delivery@example.test" in page.text and "user0@example.test" not in page.text
    assert "Unable to deliver" not in page.text
    assert match_total(page.text) == "1 match"
    assert column_headers(page.text) == ["Result", "When (UTC)", "Recipient"]
    paused = admin_client.get(path, params={"expr": group(condition("actor", "empty"))})
    assert "View paused" in paused.text and "delivery@example.test" not in paused.text
    db.add(Company(name="Other company", name_key="other company"))
    db.commit()
    assert admin_client.get(path).status_code == 403


def test_runs_keep_the_connection_and_last_fifty_before_matching(db, admin_client):
    a = Integration(kind="intune", name="First", name_key="first")
    b = Integration(kind="intune", name="Second", name_key="second")
    db.add_all([a, b])
    db.flush()
    for n in range(51):
        db.add(IntegrationRun(integration_id=a.id, status="error", error=f"Check {n}", fetched=n))
    db.add(IntegrationRun(integration_id=b.id, status="error", error="Separate run", fetched=50))
    db.commit()
    for path in ("/integrations/intune/runs", f"/integrations/c/{a.id}/runs"):
        assert match_total(admin_client.get(path).text) == "50 matches"
        assert match_total(admin_client.get(path, params={"q": "Check 0"}).text) == "0 matches"
        expr = group(condition("fetched", "between", "49", "50"), condition("status", "is", "error"))
        page = admin_client.get(path, params={"expr": expr, "columns": "error,started"})
        assert "Check 50" in page.text and "Check 49" in page.text and "Separate run" not in page.text
        assert match_total(page.text) == "2 matches"
        assert column_headers(page.text) == ["Error or warnings", "Started"]
        paused = admin_client.get(path, params={"expr": group(condition("settings", "empty"))})
        assert "View paused" in paused.text and "Check 50" not in paused.text


@pytest.mark.parametrize(("key", "path", "column"), [
    ("admin_email_log", "/admin/email/log", "when"),
    ("admin_integration_runs", "/integrations/intune/runs", "started"),
])
def test_history_settings_are_private_and_admin_only(app, db, admin_client, key, path, column):
    db.add(Integration(kind="intune", name="Example", name_key="example"))
    db.commit()
    editor = _signed_in(app, _user(db, "editor", "editor@example.test"))
    other = _signed_in(app, _user(db, "admin", "other@example.test"))
    save = "/list-views?action=" + path
    values = dict(key=key, query="columns=" + column, preference="1")
    assert editor.get(path).status_code == 403
    assert editor.post(save, data=dict(values, csrf_token=editor.csrf_token)).status_code == 403
    assert admin_client.post(save, data=dict(values, csrf_token=admin_client.csrf_token)).status_code == 303
    saved, error = ("When (UTC)", "Error") if column == "when" else ("Started", "Error or warnings")
    assert column_headers(admin_client.get(path).text) == [saved]
    assert error in column_headers(other.get(path).text)
    assert error in column_headers(admin_client.get(path + "?all=1").text)
