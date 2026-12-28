"""Post a contract edit as the page does: with the revision its form was opened at (after 3.19.1)."""
from lxml.html import document_fromstring


def revision(client, contract_id):
    page = client.get(f"/contracts/{contract_id}/edit")
    return document_fromstring(page.text).xpath("//input[@name='revision']/@value")[0]


def edit_contract(client, contract_id, data):
    return client.post(f"/contracts/{contract_id}/edit", data={**data, "revision": revision(client, contract_id)})
