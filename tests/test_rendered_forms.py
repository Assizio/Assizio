"""Representative forms as the browser gets them after a failed save (#752): the summary takes focus and is announced,
each of its links leads to the control the error is about, and every control and group has a name.

KNOWN_GAPS holds the faults that were there when this check was written, each with the issue that corrects it. A test
fails for any other fault, and also once a listed fault has gone, so whoever corrects a form takes its entry out in the
same change. Never add one.
"""
from __future__ import annotations

import pytest

from app.models import User
from tests.form_checks import form_problems

NO_SUMMARY = "0 error summaries with the id form-errors, so a failed save moves focus to none"
KNOWN_GAPS: dict[str, dict[str, int]] = {}  # every fault listed in 3.18.1 was corrected in 3.19.0
# The address a form is posted to, the page it is on when that differs, and a submission the route refuses.
FORMS = [
    ("/admin/branding", "/admin/branding/edit", {"primary": "not a colour"}),
    ("/admin/notifications", "/admin/notifications/edit", {}),
    ("/admin/coverage-alerts/new", None, {
        "name": "", "enabled": "on", "pairs": "unknown:pair", "people": "x", "teams": "x", "grace_days": "-1",
        "asset_filter": "", "recipients": "not an address"}),
    ("/admin/email-alerts/new", None, {
        "name": "", "enabled": "on", "kinds": "warranty", "days_warranty": "-4", "people": "999999",
        "recipients": "not an address", "frequency": "weekly", "weekday": "9"}),
    ("/suppliers/new", None, {"name": ""}),
    ("/locations/new", None, {"name": ""}),
    ("/people/new", None, {"email": "not an address"}),
    ("/contracts/new", None, {"name": ""}),
    ("/assets/new", None, {"name": "", "category": "hardware", "lifecycle_stage": "in_use", "purchase_cost": "-5"}),
]


def _compare(found: list[str], known: dict[str, int]) -> None:
    added = [problem for problem in dict.fromkeys(found) if problem not in known]
    assert not added, f"Faults in the rendered form: {added}"
    gone = {problem: f"#{issue}" for problem, issue in known.items() if problem not in found}
    assert not gone, f"Corrected, so take these out of KNOWN_GAPS: {gone}"


@pytest.mark.parametrize("address, page, form", FORMS, ids=[form[0] for form in FORMS])
def test_a_refused_form_leads_to_each_error_and_names_every_control(admin_client, db, address, page, form):
    from app.platform import extensions

    if address in ("/admin/coverage-alerts/new", "/admin/email-alerts/new") and not extensions.load().has("ee.intelligence"):
        pytest.skip("Alert rule forms require Assizio Intelligence")
    db.add(User(email="kim@example.test", display_name="Kim", role="viewer", is_active=True))  # fills the People group
    db.commit()
    opened = admin_client.get(page or address)
    assert opened.status_code == 200
    before = {problem: issue for problem, issue in KNOWN_GAPS.get(address, {}).items() if problem.endswith("no name")}
    _compare(form_problems(opened.text, failed=False), before)

    refused = admin_client.post(address, data={"csrf_token": admin_client.csrf_token, **form})
    assert refused.status_code in (200, 400), "The form was accepted, so nothing was checked"
    _compare(form_problems(refused.text), KNOWN_GAPS.get(address, {}))


# ---------------------------------------------------------------- the check itself
GOOD = """<html><body>
<div id="form-errors" role="alert" tabindex="-1"><p>Fix these:</p>
  <ul><li><a href="#days">Days must be a number.</a></li><li><a href="#people">Choose people from the list.</a></li>
  <li>The form has expired.</li></ul></div>
<form>
  <input type="hidden" name="csrf_token">
  <label for="days">Days ahead</label>
  <input id="days" name="days" aria-invalid="true" aria-describedby="err-days">
  <p id="err-days">Days must be a number.</p>
  <fieldset id="people" tabindex="-1" aria-invalid="true" aria-describedby="err-people"><legend>People</legend>
    <label><input type="checkbox" name="people" value="1"> Kim</label></fieldset>
  <p id="err-people">Choose people from the list.</p>
  <p id="teams-label">Teams</p>
  <div role="group" aria-labelledby="teams-label"><input type="checkbox" name="teams" aria-label="Infrastructure"></div>
  <button>Save</button>
</form></body></html>"""


def test_a_sound_form_has_no_problems():
    assert form_problems(GOOD) == []
    assert form_problems(GOOD, failed=False) == ["an error summary on a form nobody submitted"]


@pytest.mark.parametrize("before, after, problem", [
    ('id="form-errors"', "", "0 error summaries"),
    ("<form>", '<form><p id="form-errors">Again</p>', "2 error summaries"),
    ('role="alert"', "", "not announced"),
    ('tabindex="-1"><p>Fix', "><p>Fix", "summary cannot take focus"),
    ('<input id="days"', '<input id="day_count"', "the error link #days has 0 targets"),  # a deliberately missing target
    ('<p id="teams-label">', '<p id="teams-label"><b id="days"></b>', "the error link #days has 2 targets"),
    ('<fieldset id="people" tabindex="-1"', '<fieldset id="people"', "leads to something that cannot take focus"),
    ('name="days" aria-invalid="true"', 'name="days"', "the target of #days is not marked invalid"),
    ('aria-describedby="err-days"', "", "the target of #days is not described by its error"),
    # The wrong control.
    ('<a href="#days">', '<a href="#people">', "the target of #people is not described by its error"),
    ('<label for="days">Days ahead</label>', "Days ahead", "<input id='days'> has no name"),
    ('<label for="days">Days ahead</label>', '<label for="days"></label>', "<input id='days'> has no name"),
    (' aria-label="Infrastructure"', ' placeholder="Infrastructure"', "<input name='teams'> has no name"),
    ("<legend>People</legend>", "", "<fieldset id='people'> has no legend"),
    ("<legend>People</legend>", "<legend> </legend>", "<fieldset id='people'> has no legend"),
    (' aria-labelledby="teams-label"', "", "<div> is a group with no name"),
    ('id="teams-label"', "", "aria-labelledby='teams-label', which is not on the page"),
    ('<p id="err-people">', "<p>", "aria-describedby='err-people', which is not on the page"),
])
def test_each_fault_is_found(before, after, problem):
    assert GOOD.count(before) == 1, before
    found = form_problems(GOOD.replace(before, after))
    assert any(problem in sentence for sentence in found), found


def test_a_known_gap_hides_nothing_else_and_goes_when_it_is_corrected():
    known = {NO_SUMMARY: 841}
    _compare([NO_SUMMARY], known)
    with pytest.raises(AssertionError, match="Faults in the rendered form"):
        _compare([NO_SUMMARY, "<input id='days'> has no name"], known)
    with pytest.raises(AssertionError, match="take these out of KNOWN_GAPS.*#841"):
        _compare([], known)
