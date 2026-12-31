"""Rendered-page checks for the shared corrections of 3.19.1: contract urgency on linked records (#861), accessible
import errors (#865) and the record's name on repeated row actions (#888)."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from lxml.html import document_fromstring

from app.models import (
    AssetLink, BusinessApplication, BusinessApplicationAsset, BusinessApplicationContract, ContractAsset, Tag,
    User, today_utc,
)
from tests.html_query import one, text  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]


APP = ROOT / "app"


# ------------------------------------------------------------------ #861 contract urgency
@pytest.mark.parametrize("days,tone,words", [
    (-1, "bad", "Expired 1 day ago"), (0, "warn", "Expires today"), (30, "warn", "30 days left"),
    (31, "info", "31 days left"), (60, "info", "60 days left"), (90, "info", "90 days left"),
    (91, "quiet", "91 days left"), (120, "quiet", "120 days left"), (None, None, "Not set"),
])
def test_one_contract_has_one_urgency_everywhere(admin_client, db, make_asset, make_contract, modules_on, days, tone, words):
    end = today_utc() + timedelta(days=days) if days is not None else None
    contract = make_contract(name="Support agreement", end_date=end, status="lapsed" if days == -1 else "upcoming")
    asset = make_asset(name="Print server")
    business_app = BusinessApplication(name="Payroll")
    db.add_all([ContractAsset(contract_id=contract.id, asset_id=asset.id), business_app])
    db.flush()
    db.add(BusinessApplicationContract(application_id=business_app.id, contract_id=contract.id))
    db.commit()

    def badge(path, row):
        doc = document_fromstring(admin_client.get(path).text)
        cell = one(doc.xpath(row), f"{path} contract row")
        found = [b for b in cell.xpath(".//*[contains(concat(' ', @class, ' '), ' badge ')]") if text(b) == words]
        assert words in text(cell), (path, text(cell))
        return found[0].get("class").replace("badge", "").strip() if found else None

    in_row = "//main//table//tr[td][contains(., 'Support agreement')]"
    assert badge("/contracts", in_row) == tone
    assert badge(f"/assets/{asset.id}?tab=contracts", in_row) == tone
    assert badge(f"/business-apps/{business_app.id}", in_row) == tone
    assert badge(f"/contracts/{contract.id}", "//main//dt[.='End date']/..") == tone
    row = one(document_fromstring(admin_client.get(f"/assets/{asset.id}?tab=contracts").text).xpath(in_row), "row")
    status = one(row.xpath("./td[3]/span"), "renewal status")
    assert (text(status), status.get("class")) == (("Lapsed", "badge bad") if days == -1 else ("Upcoming", "badge quiet"))


# ------------------------------------------------------------------ #865 import errors
def _upload(client, content: str):
    return client.post("/import/assets", data={"csrf_token": client.csrf_token},
                       files={"file": ("assets.csv", content.encode("utf-8"), "text/csv")})


def test_a_refused_import_has_one_summary_that_takes_focus(admin_client):
    doc = document_fromstring(_upload(admin_client, "name,name\n1,2\n").text)
    summary = one(doc.find_class("errors"), "error summary")
    assert (summary.get("id"), summary.get("role"), summary.get("tabindex")) == ("form-errors", "alert", "-1")
    assert text(summary) and not doc.xpath("//h2[.='Dry run summary']")


def test_a_dry_run_with_row_errors_keeps_its_totals_rows_and_messages(admin_client):
    page = _upload(admin_client, "asset_tag,name,category\nZZ-999999,One,hardware\n,Two,nowhere\n,Three,hardware\n").text
    doc = document_fromstring(page)
    summary = one(doc.xpath("//*[@id='form-errors']"), "error summary")
    assert summary.get("role") == "alert" and len(doc.find_class("errors")) == 1
    rows = [text(li) for li in summary.xpath(".//li")]
    assert len(rows) >= 2 and all(re.match(r"Row \d+", row) for row in rows)
    card = one(summary.xpath("ancestor::*[contains(@class, 'card')]"), "dry run card")
    assert "3 rows read: 1 to create, 0 to update, 2 rows with errors." in text(card)
    assert not doc.xpath("//input[@name='token']")


def test_a_clean_dry_run_shows_no_error_summary(admin_client):
    doc = document_fromstring(_upload(admin_client, "asset_tag,name,category\n,Three,hardware\n").text)
    assert not doc.xpath("//*[@id='form-errors']") and doc.xpath("//input[@name='token']")


# ------------------------------------------------------------------ #888 names of repeated actions
def _names(page: str, verb: str) -> list[str]:
    """The accessible names, in page order, of the text actions in table rows that start with the verb."""
    found = []
    for node in document_fromstring(page).xpath("//tbody//button | //tbody//a"):
        if text(node) == verb or text(node).startswith(verb + " "):
            found.append(" ".join((node.get("aria-label") or text(node)).split()))
    return found


def test_remove_names_the_record_on_assets_and_business_apps(admin_client, db, make_asset, make_contract, modules_on):
    asset, one_to, two_to = make_asset(name="Web server"), make_asset(name="Switch <A>"), make_asset(name="Firewall")
    contracts = [make_contract(name="Support"), make_contract(name="Hosting")]
    crm = BusinessApplication(name="CRM")
    db.add(crm)
    db.flush()
    for other in (one_to, two_to):
        db.add(AssetLink(from_asset_id=asset.id, to_asset_id=other.id, relation="depends_on"))
        db.add(BusinessApplicationAsset(application_id=crm.id, asset_id=other.id))
    db.add_all([BusinessApplicationContract(application_id=crm.id, contract_id=c.id) for c in contracts])
    db.commit()
    names = _names(admin_client.get(f"/assets/{asset.id}?tab=relationships").text, "Remove")
    assert sorted(names) == sorted(f"Remove {a.asset_tag} {a.name}, depends on" for a in (one_to, two_to))
    names = _names(admin_client.get(f"/business-apps/{crm.id}").text, "Remove")
    assert sorted(names) == sorted(["Remove Support", "Remove Hosting"]
                                   + [f"Remove {a.asset_tag} {a.name}" for a in (one_to, two_to)])


def test_confirm_names_the_asset_on_my_items(admin_client, db, make_asset, modules_on):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    assets = [make_asset(name=name, owner_id=admin.id, next_review=today_utc() - timedelta(days=1))
              for name in ("Laptop", "Phone")]
    names = _names(admin_client.get("/my-assets").text, "Confirm")
    assert sorted(names) == sorted(f"Confirm {a.asset_tag} {a.name}" for a in assets)


def test_revoke_and_delete_name_the_token_and_the_tag(admin_client, db):
    for name in ("Payroll sync", "Wiki sync"):
        made = admin_client.post("/admin/tokens/new", data={"csrf_token": admin_client.csrf_token, "name": name,
                                                        "scope_read": "on"})
        assert made.status_code in (200, 303), made.text[-600:]
    page = admin_client.get("/admin/tokens").text
    assert sorted(_names(page, "Revoke")) == ["Revoke Payroll sync", "Revoke Wiki sync"]
    assert sorted(_names(page, "Rotate")) == ["Rotate Payroll sync", "Rotate Wiki sync"]
    db.add_all([Tag(name="Infra", name_key="infra"), Tag(name="Lab", name_key="lab")])
    db.commit()
    page = admin_client.get("/admin/tags").text
    assert sorted(_names(page, "Delete")) == ["Delete Infra", "Delete Lab"]
    assert sorted(_names(page, "Rename")) == ["Rename Infra", "Rename Lab"]


# A More menu is a group named after its record, and one is open at a time, so its items keep their plain words.
# The last is a help page, where the table lists controls rather than records.
PLAIN_BY_DESIGN = {"help_iso27001.html"}


TAG = r"""(?:[^>{]|\{\{.*?\}\}|\{%.*?%\})*"""


def test_every_fixed_text_action_in_a_table_row_names_its_record():
    """The rule of docs/DESIGN.md section 8: a button or button-like link with the same words on every row needs an
    aria-label or hidden text with the record, starting with the words shown."""
    unnamed = []
    for path in sorted([*APP.rglob("*.html"), *(ROOT / "ee").rglob("*.html")]):
        if path.name in PLAIN_BY_DESIGN:
            continue
        source = re.sub(r"\{#.*?#\}", "", path.read_text(encoding="utf-8"), flags=re.S)
        for body in re.findall(r"<tbody.*?</tbody>", source, re.S):
            for tag, attrs, inner in re.findall(rf"<(button|a)\b({TAG})>(.*?)</\1>", body, re.S):
                if "more-menu__item" in attrs or "visually-hidden" in inner:
                    continue
                words = " ".join(re.sub(r"<[^>]+>|\{%.*?%\}", " ", inner).split())
                label = re.search(r'aria-label="([^"]*)"', attrs)
                if label:
                    if "{{" not in words and not label.group(1).startswith(words):
                        unnamed.append(f"{path.name}: {label.group(1)!r} does not start with {words!r}")
                    elif "{{" not in label.group(1):
                        unnamed.append(f"{path.name}: {label.group(1)!r} names no record")
                elif "{{" not in words or (tag == "button" and re.fullmatch(r"\{\{ '[^']*' if .*? else '[^']*' \}\}", words)):
                    unnamed.append(f"{path.name}: {words}")
    assert not unnamed, unnamed
