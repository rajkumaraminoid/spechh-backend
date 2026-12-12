import json


def _auth_header(client, email, password):
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['accessToken']}"}


def _seed_meeting(client, headers):
    c = client.post("/api/v1/clients", headers=headers, json={
        "name": "S2A Client", "email": "s2a@example.com", "phone": "9876543210",
    }).json()
    cs = client.post("/api/v1/cases", headers=headers, json={
        "title": "S2A Case", "clientId": c["id"], "type": "Civil", "court": "High Court",
    }).json()
    meta = json.dumps({
        "title": "S2A Meeting", "clientId": c["id"], "caseId": cs["id"],
        "type": "Initial Consultation", "consent": True, "durationSec": 5,
    })
    rec = client.post(
        "/api/v1/recordings", headers=headers, data={"meta": meta},
        files={"file": ("t.webm", b"\x1a\x45\xdf\xa3" + b"\x00" * 32, "audio/webm")},
    ).json()
    return rec["meeting"]["id"]


def test_speaker_mapping_and_isolation(client, admin_headers):
    client.post("/api/v1/users", headers=admin_headers, json={
        "email": "s2a_a@lexnote.demo", "name": "Adv A", "role": "advocate", "password": "Password@123",
    })
    client.post("/api/v1/users", headers=admin_headers, json={
        "email": "s2a_b@lexnote.demo", "name": "Adv B", "role": "advocate", "password": "Password@123",
    })
    h_a = _auth_header(client, "s2a_a@lexnote.demo", "Password@123")
    h_b = _auth_header(client, "s2a_b@lexnote.demo", "Password@123")
    mid = _seed_meeting(client, h_a)

    mappings = {"S1": {"name": "Adv. Arun", "role": "Advocate"}, "S2": {"name": "Karthik", "role": "Client"}}
    r = client.put(f"/api/v1/meetings/{mid}/speakers", headers=h_a, json={"mappings": mappings})
    assert r.status_code == 200, r.text
    assert r.json()["mappings"]["S1"]["name"] == "Adv. Arun"

    g = client.get(f"/api/v1/meetings/{mid}/speakers", headers=h_a)
    assert g.status_code == 200
    assert g.json()["mappings"]["S2"]["role"] == "Client"

    # Other advocate gets 403
    assert client.get(f"/api/v1/meetings/{mid}/speakers", headers=h_b).status_code == 403


def test_transcript_review_and_clear_on_edit(client, admin_headers):
    mid = _seed_meeting(client, admin_headers)
    r1 = client.post(f"/api/v1/meetings/{mid}/transcript/review", headers=admin_headers)
    assert r1.status_code == 200, r1.text
    assert r1.json()["transcriptReviewedAt"] is not None
    assert r1.json()["transcriptReviewedBy"] is not None

    # Editing transcript clears review flag
    r2 = client.put(f"/api/v1/meetings/{mid}/transcript", headers=admin_headers, json={
        "segments": [{"id": "seg_1", "speakerId": "S1", "text": "Updated"}],
    })
    assert r2.status_code == 200
    m = client.get(f"/api/v1/meetings/{mid}", headers=admin_headers).json()
    assert m["transcriptReviewedAt"] is None
    assert m["transcriptReviewedBy"] is None


def test_analysis_failed_status_and_metadata(client, admin_headers):
    mid = _seed_meeting(client, admin_headers)
    r = client.patch(f"/api/v1/meetings/{mid}", headers=admin_headers, json={
        "analysisStatus": "Failed",
        "analysisError": "Timeout from provider",
    })
    assert r.status_code == 200, r.text
    assert r.json()["analysisStatus"] == "Failed"
    assert r.json()["analysisError"] == "Timeout from provider"
