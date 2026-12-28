"""Asset change responses follow the same field permissions as a read (#838)."""

import pytest

from app.models import CustomField, CustomRole, Supplier, User, issue_token


@pytest.mark.parametrize("restricted", [True, False], ids=["assets-only", "admin"])
def test_asset_write_responses_match_reads(client, db, restricted):
    owner = db.query(User).filter_by(email="admin@example.test").one()
    writer = owner
    if restricted:
        role = CustomRole(name="Asset desk", name_key="asset desk", permissions={"areas": {"assets": "edit"}})
        db.add(role)
        db.flush()
        writer = User(email="desk@example.test", display_name="Asset desk", role="custom",
                      custom_role_id=role.id, is_active=True, company_id=owner.company_id)
        db.add(writer)
    supplier = Supplier(name="Laptop supplier")
    db.add_all([supplier, CustomField(key="contact", label="Contact", type="person"),
                CustomField(key="batch", label="Batch", type="text")])
    db.flush()
    _, token = issue_token(db, "Asset feed", writer, ("read", "assets:create", "assets:update", "assets:retire"))
    db.commit()
    headers = {"Authorization": f"Bearer {token}"}
    created = client.post("/api/v1/assets", headers=headers, json={
        "name": "Laptop", "category": "hardware", "classification": "Internal",
        "owner_id": owner.id, "owner_group": "Operations", "supplier_id": supplier.id,
        "custom_contact": owner.id, "custom_batch": "Batch A",
    })
    assert created.status_code == 201, created.text
    path = created.headers["Location"]

    def check_response(response):
        read = client.get(path, headers=headers)
        assert read.status_code == 200, read.text
        assert response.json() == read.json()
        assert response.headers["ETag"] == read.headers["ETag"]
        data = response.json()
        if restricted:
            assert data["owner"] is None and data["owner_group"] is None and data["supplier"] is None
            assert data["custom"] == {"batch": "Batch A"}
        else:
            assert data["owner"]["email"] == owner.email
            assert data["owner_group"] == "Operations" and data["supplier"] == supplier.name
            assert data["custom"] == {"batch": "Batch A", "contact": owner.id}

    check_response(created)
    updated = client.patch(path, headers={**headers, "If-Match": created.headers["ETag"]},
                           json={"name": "Renamed laptop"})
    assert updated.status_code == 200 and updated.json()["name"] == "Renamed laptop"
    check_response(updated)
    retired = client.post(f"{path}/retire", headers=headers)
    assert retired.status_code == 200 and retired.json()["lifecycle_stage"] == "retired"
    check_response(retired)
