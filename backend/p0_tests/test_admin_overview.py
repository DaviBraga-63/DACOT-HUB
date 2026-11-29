"""Verify administrative dashboard access against the local test database."""
from uuid import uuid4


def test_overview_is_staff_only_and_uses_active_tenant_population(services):
    staff = services.call("GET", "/hub/overview")
    assert staff.status_code == 200
    before = staff.json()
    email = f"overview-{uuid4().hex}@example.com"
    created = services.call("POST", "/hub/tenants", json={
        "name": "Visão teste", "owner_name": "Responsável", "email": email, "status": "active",
    })
    created.raise_for_status()
    tenant_id = created.json()["id"]
    owner = services.db.tenant_users.find_one({"tenant_id": tenant_id, "email": email})
    reset = services.call("POST", f"/hub/tenants/{tenant_id}/users/{owner['_id']}/reset-password")
    reset.raise_for_status()
    headers = services.login(email, reset.json()["temp_password"])
    ticket = services.call("POST", "/portal/support/tickets", headers=headers, json={
        "subject": "Teste de indicadores", "message": "Mensagem privada", "category": "technical",
        "request_id": str(uuid4()),
    })
    ticket.raise_for_status()
    assert services.call("GET", "/hub/overview", headers=headers).status_code == 403
    assert services.call("GET", "/hub/overview", headers={}).status_code == 401
    viewer_email = f"viewer-{uuid4().hex}@example.com"
    viewer = services.call("POST", "/hub/users", json={
        "name": "Consulta", "email": viewer_email, "role": "viewer", "password": services.password,
    })
    viewer.raise_for_status()
    viewer_headers = services.login(viewer_email, services.password)
    viewer_result = services.call("GET", "/hub/overview", headers=viewer_headers)
    assert viewer_result.status_code == 200 and viewer_result.json()["support"] is None
    after = services.call("GET", "/hub/overview").json()
    assert after["active"] == before["active"] + 1
    assert after["no_modules"] == before["no_modules"] + 1
    assert after["support"]["open"] == before["support"]["open"] + 1
    assert after["support"]["awaiting"] == before["support"]["awaiting"] + 1
    assert any(event["label"] == "Chamado aberto" for event in after["activity"])
    assert "Mensagem privada" not in str(after)
    assert [item["key"] for item in after["modules"]] == ["orders", "inventory", "analytics"]
    listing = services.call("GET", "/hub/overview/restaurants", params={"kind": "no_modules"})
    assert listing.status_code == 200
    assert tenant_id in [item["id"] for item in listing.json()["items"]]
    assert services.call("GET", "/hub/overview/restaurants", headers=headers,
                         params={"kind": "no_modules"}).status_code == 403
    services.db.tenant_modules.insert_one({"tenant_id": tenant_id, "module_key": "orders", "active": True})
    updated = services.call("GET", "/hub/overview").json()
    assert updated["modules"][0]["activations"] == after["modules"][0]["activations"] + 1
    assert updated["no_modules"] == before["no_modules"]
    assert updated["opportunities"]["inventory"] == after["opportunities"]["inventory"] + 1
    listing = services.call("GET", "/hub/overview/restaurants", params={"kind": "inventory"})
    assert tenant_id in [item["id"] for item in listing.json()["items"]]
