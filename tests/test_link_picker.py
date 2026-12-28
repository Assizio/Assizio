"""Link search can reach matches beyond the former 500-row cut-off (#148)."""
from app.models import Asset, Company


def test_search_and_link(db, make_asset, make_contract, admin_client):
    source = make_asset()
    contract = make_contract(name="Lease")
    other = Company(name="Elsewhere", name_key="elsewhere")
    db.add(other)
    db.add_all([Asset(asset_tag=f"ZZ-{i:04}", name=f"Device {i}", category="hardware") for i in range(501)])
    db.commit()
    visible = db.query(Asset).filter_by(asset_tag="ZZ-0500").one()
    visible.name = "Needle %_"
    db.commit()
    make_asset(name="Needle %_ hidden", company_id=other.id)
    for url in (f"/assets/{source.id}?tab=relationships", f"/contracts/{contract.id}?tab=assets"):
        assert "Next matches" in admin_client.get(url).text
        page = admin_client.get(url, params={"tab": "relationships", "pick_q": "%_"}).text
        assert "ZZ-0500" in page and "Needle %_ hidden" not in page and "ZZ-0499" not in page
    foreign = make_contract(name="Outside", company_id=other.id)
    assert admin_client.get(f"/contracts/{foreign.id}").status_code == 404
    csrf = {"csrf_token": admin_client.csrf_token}
    assert admin_client.post(f"/assets/{source.id}/links", data={
        **csrf, "to_asset_id": str(visible.id), "relation": "part_of",
    }).status_code == 303
    assert admin_client.post(f"/contracts/{contract.id}/assets", data={
        **csrf, "asset_id": str(visible.id),
    }).status_code == 303
    assert admin_client.post(f"/contracts/{foreign.id}/assets", data={
        **csrf, "asset_id": str(visible.id),
    }).status_code == 404
