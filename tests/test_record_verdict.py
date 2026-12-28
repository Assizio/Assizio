"""The asset page's verdict line (2.26.0): one test per sentence, the order, and the quiet case."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

from app.connectors.services import sightings
from app.register.services.verdict import Sentence, asset_verdict, contract_verdict, request_verdict, team_verdict

TODAY = date(2026, 12, 3)


def _asset(**kw):
    base = {"lifecycle_stage": "in_use", "next_review": None, "owner_id": 1, "owner_group": None}
    base.update(kw)
    return SimpleNamespace(**base)


def _row(kind, state, days=None, enabled=True):
    listed = datetime(2026, 12, 3, 9, 0) - timedelta(days=days) if days is not None else None
    s = sightings.Sighting(kind=kind, label=sightings.TOOL_LABELS[kind], state=state, listed_at=listed,
                           activity_at=None, period_days=7, records=1)
    return SimpleNamespace(sighting=s, enabled=enabled, configured=True)


def _texts(sentences):
    return [(s.text, s.tone) for s in sentences]


def test_nothing_to_say_is_said_plainly():
    assert asset_verdict(_asset(), None, [], {}, TODAY) == [Sentence("Nothing needs attention.", "ok")]


def test_lost_or_stolen_is_red_and_first():
    out = asset_verdict(_asset(lifecycle_stage="lost_stolen", owner_id=None), None, [], {}, TODAY)
    assert _texts(out) == [("Reported lost or stolen.", "bad")]  # inactive: no owner or review sentences


def test_critical_vulnerabilities_are_counted_in_words():
    one = {"tenable": SimpleNamespace(counts={"critical": 1, "high": 3})}
    many = {"tenable": SimpleNamespace(counts={"critical": 4})}
    none = {"tenable": SimpleNamespace(counts={"critical": 0, "high": 9})}
    assert _texts(asset_verdict(_asset(), None, [], one, TODAY)) == [("Tenable counts 1 critical vulnerability.", "bad")]
    assert _texts(asset_verdict(_asset(), None, [], many, TODAY)) == [("Tenable counts 4 critical vulnerabilities.", "bad")]
    assert _texts(asset_verdict(_asset(), None, [], none, TODAY)) == [("Nothing needs attention.", "ok")]


def test_an_open_check_out_names_the_person():
    out = asset_verdict(_asset(), SimpleNamespace(recipient_name="Priya Shah"), [], {}, TODAY)
    assert _texts(out) == [("Checked out to Priya Shah.", "info")]


def test_a_switched_on_tool_past_its_period_says_how_long():
    rows = [_row("tenable", sightings.STATE_NOT_RECENT, 9), _row("intune", sightings.STATE_SEEN, 1),
            _row("vcenter", sightings.STATE_NOT_RECENT, 1), _row("defender", sightings.STATE_NOT_RECENT, 30, enabled=False),
            _row("azure", sightings.STATE_NEVER)]
    assert _texts(asset_verdict(_asset(), None, rows, {}, TODAY)) == [
        ("Tenable has not seen it for 9 days.", "warn"), ("vCenter has not seen it for 1 day.", "warn")]


def test_reviews_overdue_and_due_soon():
    fmt = lambda d: d.strftime("%d %b %Y")  # noqa: E731
    overdue = asset_verdict(_asset(next_review=TODAY - timedelta(days=1)), None, [], {}, TODAY, fmt)
    assert _texts(overdue) == [("Review overdue since 02 Dec 2026.", "warn")]
    soon = asset_verdict(_asset(next_review=TODAY + timedelta(days=10)), None, [], {}, TODAY, fmt)
    assert _texts(soon) == [("Review due on 13 Dec 2026.", "warn")]
    edge = asset_verdict(_asset(next_review=TODAY + timedelta(days=30)), None, [], {}, TODAY, fmt)
    assert _texts(edge) == [("Review due on 02 Jan 2027.", "warn")]
    # Due soon follows the owner confirmation's own window (30 days), not the 90-day expiry window.
    past_window = asset_verdict(_asset(next_review=TODAY + timedelta(days=31)), None, [], {}, TODAY, fmt)
    assert _texts(past_window) == [("Nothing needs attention.", "ok")]
    later = asset_verdict(_asset(next_review=TODAY + timedelta(days=200)), None, [], {}, TODAY, fmt)
    assert _texts(later) == [("Nothing needs attention.", "ok")]
    retired = asset_verdict(_asset(lifecycle_stage="retired", next_review=TODAY - timedelta(days=5)), None, [], {}, TODAY)
    assert _texts(retired) == [("Nothing needs attention.", "ok")]


def test_no_owner_only_without_a_person_or_a_team():
    assert _texts(asset_verdict(_asset(owner_id=None), None, [], {}, TODAY)) == [("No owner.", "warn")]
    assert _texts(asset_verdict(_asset(owner_id=None, owner_group="Finance"), None, [], {}, TODAY)) == [
        ("Nothing needs attention.", "ok")]


def test_sentences_come_most_important_first():
    rows = [_row("tenable", sightings.STATE_NOT_RECENT, 9)]
    out = asset_verdict(_asset(lifecycle_stage="lost_stolen"), SimpleNamespace(recipient_name="Tom"), rows,
                        {"tenable": SimpleNamespace(counts={"critical": 2})}, TODAY)
    assert [s.tone for s in out] == ["bad", "bad", "info", "warn"]


# ------------------------------------------------------------------ contracts, requests, teams
FMT = lambda d: d.strftime("%d %b %Y")  # noqa: E731


def _contract(**kw):
    base = {"status": "upcoming", "end_date": None, "owner_id": 1}
    base.update(kw)
    return SimpleNamespace(**base)


def test_contract_ended_without_a_decision():
    c = _contract(end_date=TODAY - timedelta(days=6))
    assert _texts(contract_verdict(c, TODAY - timedelta(days=36), TODAY, FMT)) == [
        ("Ended on 27 Nov 2026 without a renewal decision.", "warn")]


def test_contract_notice_passed_due_and_end_soon():
    end = TODAY + timedelta(days=45)
    assert _texts(contract_verdict(_contract(end_date=end), TODAY - timedelta(days=15), TODAY, FMT)) == [
        ("The notice date passed on 18 Nov 2026.", "warn")]
    assert _texts(contract_verdict(_contract(end_date=end), TODAY + timedelta(days=15), TODAY, FMT)) == [
        ("Notice due by 18 Dec 2026.", "warn")]
    assert _texts(contract_verdict(_contract(end_date=end), None, TODAY, FMT)) == [("Ends on 17 Jan 2027.", "warn")]
    far = TODAY + timedelta(days=400)
    assert _texts(contract_verdict(_contract(end_date=far), far - timedelta(days=30), TODAY, FMT)) == [
        ("Nothing needs attention.", "ok")]


def test_contract_without_an_owner_and_closed_contracts():
    assert _texts(contract_verdict(_contract(owner_id=None), None, TODAY)) == [("No owner.", "warn")]
    for status in ("renewed", "cancelled", "lapsed"):
        c = _contract(status=status, end_date=TODAY - timedelta(days=60), owner_id=None)
        assert contract_verdict(c, None, TODAY) == [Sentence("Nothing needs attention.", "ok")], status


def _review(outcome):
    return SimpleNamespace(outcome=outcome)


def test_request_rejected_reviews_missing_reviews_and_no_asset():
    req = SimpleNamespace(decision="approved", asset_id=None)
    reviews = {"secops": _review("approved"), "infrastructure": _review("rejected"), "senior_it": _review("not_recorded")}
    assert _texts(request_verdict(req, reviews)) == [
        ("Rejected at Infrastructure architect review.", "warn"),
        ("3 of 5 reviews not recorded.", "info"),
        ("No asset is recorded for this approved request yet.", "info")]


def test_request_quiet_cases():
    every = {stage: _review("approved") for stage in ("compliance_dpia", "compliance_supplier", "infrastructure",
                                                      "secops", "senior_it")}
    done = SimpleNamespace(decision="approved_conditions", asset_id=7)
    assert request_verdict(done, every) == [Sentence("Nothing needs attention.", "ok")]
    denied = SimpleNamespace(decision="denied", asset_id=None)
    assert request_verdict(denied, {}) == [Sentence("Nothing needs attention.", "ok")]


def test_team_members_and_assets():
    assert _texts(team_verdict(0, 1)) == [("Owns 1 asset but has no members.", "warn")]
    assert _texts(team_verdict(0, 3)) == [("Owns 3 assets but has no members.", "warn")]
    assert _texts(team_verdict(0, 0)) == [("No members and no assets.", "info")]
    assert _texts(team_verdict(2, 0)) == [("Nothing needs attention.", "ok")]
