def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_requires_auth(client):
    for path in ("/clients", "/cases", "/meetings", "/recordings", "/auth/me", "/audit-logs"):
        assert client.get(f"/api/v1{path}").status_code == 401, path
    assert client.get("/api/v1/clients", headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_login_and_me(client, admin):
    me = client.get("/api/v1/auth/me", headers=admin).json()
    assert me["email"] == "admin@example.com" and me["role"] == "admin" and "passwordHash" not in me


def test_wrong_password_and_lockout(client):
    for _ in range(5):
        assert client.post("/api/v1/auth/login", json={"email": "nobody@example.com", "password": "bad"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": "nobody@example.com", "password": "bad"}).status_code == 429


def test_only_admin_manages_users(client, clerk):
    assert client.get("/api/v1/users", headers=clerk).status_code == 403
    assert client.get("/api/v1/audit-logs", headers=clerk).status_code == 403


def test_weak_password_rejected(client, admin):
    r = client.post("/api/v1/users", headers=admin, json={"email": "w@example.com", "name": "Weak User", "password": "short"})
    assert r.status_code == 422
