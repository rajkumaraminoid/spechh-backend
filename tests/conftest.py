import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="lexnote-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/test.db")
os.environ["STORAGE_DIR"] = f"{_tmp}/storage"
os.environ["MAX_AUDIO_MB"] = "1"
os.environ["BOOTSTRAP_ADMIN_EMAIL"] = "admin@example.com"
os.environ["BOOTSTRAP_ADMIN_PASSWORD"] = "AdminPass#2026"
os.environ["SECRET_KEY"] = "x" * 40

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


def _login(client, email, password):
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['accessToken']}"}


@pytest.fixture(scope="session")
def admin(client):
    return _login(client, "admin@example.com", "AdminPass#2026")


@pytest.fixture(scope="session")
def admin_headers(admin):
    return admin


@pytest.fixture(scope="session")
def clerk(client, admin):
    r = client.post("/api/v1/users", headers=admin, json={"email": "clerk@example.com", "name": "Clerk Murali", "role": "clerk", "title": "Clerk", "password": "ClerkPass#2026"})
    assert r.status_code == 201, r.text
    return _login(client, "clerk@example.com", "ClerkPass#2026")


CLIENT = {"name": "Test Client", "email": "tc@example.com", "phone": "+91 98765 43210", "address": "1 Test Street, Chennai"}
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 60 + b"fake-opus-frames" * 50


@pytest.fixture()
def seeded(client, admin):
    c = client.post("/api/v1/clients", headers=admin, json=CLIENT).json()
    cs = client.post("/api/v1/cases", headers=admin, json={"title": "Test vs Other – Title Suit", "clientId": c["id"], "advocate": "Adv. A", "type": "Civil – Property", "court": "City Civil Court, Chennai"}).json()
    return c, cs


def meta(c, cs, **over):
    import json
    m = {"title": "Initial consult", "clientId": c["id"], "caseId": cs["id"], "type": "Initial Consultation", "consent": True, "durationSec": 12,
         "participants": [{"name": "Adv. A", "role": "Advocate"}, {"name": c["name"], "role": "Client"}]}
    m.update(over)
    return json.dumps(m)
