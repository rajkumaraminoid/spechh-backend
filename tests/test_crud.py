from .conftest import CLIENT


def test_client_crud_and_validation(client, admin):
    r = client.post("/api/v1/clients", headers=admin, json={**CLIENT, "email": "not-an-email"})
    assert r.status_code == 422
    r = client.post("/api/v1/clients", headers=admin, json={**CLIENT, "name": "  "})
    assert r.status_code == 422
    c = client.post("/api/v1/clients", headers=admin, json=CLIENT)
    assert c.status_code == 201
    c = c.json()
    assert c["id"].startswith("CL-") and c["createdAt"].endswith(("Z", "+00:00")) and c["idProof"] == ""
    n = int(c["id"][3:])
    assert int(client.post("/api/v1/clients", headers=admin, json=CLIENT).json()["id"][3:]) == n + 1
    upd = client.put(f"/api/v1/clients/{c['id']}", headers=admin, json={**CLIENT, "name": "Renamed Client", "status": "Inactive"}).json()
    assert upd["name"] == "Renamed Client" and upd["status"] == "Inactive"
    assert client.get("/api/v1/clients/CL-0", headers=admin).status_code == 404


def test_case_rules(client, admin, seeded):
    c, cs = seeded
    assert cs["number"].startswith("CS-") and cs["id"].startswith("cs_")
    bad = client.post("/api/v1/cases", headers=admin, json={"title": "Orphan case title", "clientId": "CL-99999"})
    assert bad.status_code == 422
    assert client.get(f"/api/v1/cases?client_id={c['id']}", headers=admin).json()[0]["id"] == cs["id"]


def test_clerk_cannot_delete(client, clerk, seeded):
    c, cs = seeded
    assert client.post("/api/v1/clients", headers=clerk, json=CLIENT).status_code == 201  # clerks can create
    assert client.delete(f"/api/v1/clients/{c['id']}", headers=clerk).status_code == 403
    assert client.delete(f"/api/v1/cases/{cs['id']}", headers=clerk).status_code == 403
