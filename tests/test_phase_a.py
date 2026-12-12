def _auth_header(client, email, password):
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['accessToken']}"}


def _seed_meeting(client, headers):
    c = client.post("/api/v1/clients", headers=headers, json={
        "name": "Test Client", "email": "tc@example.com", "phone": "9876543210",
    })
    assert c.status_code == 201, c.text
    cid = c.json()["id"]

    cs = client.post("/api/v1/cases", headers=headers, json={
        "title": "Test Case", "clientId": cid, "type": "Civil", "court": "High Court",
    })
    assert cs.status_code == 201, cs.text
    case_id = cs.json()["id"]

    # Create meeting via recording upload (minimal valid webm header)
    import json
    meta = json.dumps({
        "title": "Consultation 1",
        "clientId": cid,
        "caseId": case_id,
        "type": "Initial Consultation",
        "consent": True,
        "durationSec": 5,
    })
    rec = client.post(
        "/api/v1/recordings",
        headers=headers,
        data={"meta": meta},
        files={"file": ("test.webm", b"\x1a\x45\xdf\xa3" + b"\x00" * 32, "audio/webm")},
    )
    assert rec.status_code == 201, rec.text
    return cid, case_id, rec.json()["meeting"]["id"]


def test_unauthorized_without_token(client):
    assert client.get("/api/v1/clients").status_code == 401
    assert client.get("/api/v1/action-items").status_code == 401
    assert client.get("/api/v1/settings").status_code == 401


def test_notes_status_derived_version_conflict_and_approval_roles(client, admin_headers):
    # Create an advocate and a clerk
    adv = client.post("/api/v1/users", headers=admin_headers, json={
        "email": "adv1@lexnote.demo", "name": "Adv One", "role": "advocate", "password": "Password@123",
    })
    assert adv.status_code == 201, adv.text
    clk = client.post("/api/v1/users", headers=admin_headers, json={
        "email": "clerk1@lexnote.demo", "name": "Clerk One", "role": "clerk", "password": "Password@123",
    })
    assert clk.status_code == 201, clk.text

    adv_h = _auth_header(client, "adv1@lexnote.demo", "Password@123")
    clk_h = _auth_header(client, "clerk1@lexnote.demo", "Password@123")

    _, _, mid = _seed_meeting(client, adv_h)

    # Client tries to force status=Approved on PUT /notes -> derived as Pending Review
    n1 = client.put(f"/api/v1/meetings/{mid}/notes", headers=adv_h, json={
        "sections": {"summary": "Draft 1"},
        "status": "Approved",
        "isAiDraft": False,
    })
    assert n1.status_code == 200, n1.text
    assert n1.json()["status"] == "Pending Review"
    assert n1.json()["isAiDraft"] is True
    assert n1.json()["version"] == 1

    # Clerk cannot approve -> 403
    r_clk = client.post(f"/api/v1/meetings/{mid}/approval", headers=clk_h, json={"action": "Approved", "comment": "ok"})
    assert r_clk.status_code == 403

    # Rejected without comment -> 422
    r_rej = client.post(f"/api/v1/meetings/{mid}/approval", headers=adv_h, json={"action": "Rejected", "comment": "   "})
    assert r_rej.status_code == 422

    # Advocate approves -> Approved
    r_app = client.post(f"/api/v1/meetings/{mid}/approval", headers=adv_h, json={"action": "Approved", "comment": "Verified"})
    assert r_app.status_code == 200, r_app.text
    assert r_app.json()["status"] == "Approved"
    assert r_app.json()["isAiDraft"] is False
    v_approved = r_app.json()["version"]

    # Stale version on PUT /notes -> 409
    r_409 = client.put(f"/api/v1/meetings/{mid}/notes", headers=adv_h, json={
        "sections": {"summary": "Stale"},
        "version": 1,
    })
    assert r_409.status_code == 409

    # Valid version edit on Approved note -> returns to Pending Review & logs ApprovalHistory
    r_edit = client.put(f"/api/v1/meetings/{mid}/notes", headers=adv_h, json={
        "sections": {"summary": "Edited after approval"},
        "version": v_approved,
    })
    assert r_edit.status_code == 200, r_edit.text
    assert r_edit.json()["status"] == "Pending Review"
    assert r_edit.json()["isAiDraft"] is True

    hist = client.get(f"/api/v1/meetings/{mid}/approval-history", headers=adv_h)
    assert hist.status_code == 200
    actions = [h["action"] for h in hist.json()]
    assert "Approved" in actions
    assert "Edited" in actions


def test_advocate_isolation_and_transcript_validation(client, admin_headers):
    client.post("/api/v1/users", headers=admin_headers, json={
        "email": "adv_a@lexnote.demo", "name": "Adv A", "role": "advocate", "password": "Password@123",
    })
    client.post("/api/v1/users", headers=admin_headers, json={
        "email": "adv_b@lexnote.demo", "name": "Adv B", "role": "advocate", "password": "Password@123",
    })
    h_a = _auth_header(client, "adv_a@lexnote.demo", "Password@123")
    h_b = _auth_header(client, "adv_b@lexnote.demo", "Password@123")

    cid, case_id, mid = _seed_meeting(client, h_a)

    # Adv B gets 403 on Adv A's client, case, meeting, transcript, notes
    assert client.get(f"/api/v1/clients/{cid}", headers=h_b).status_code == 403
    assert client.get(f"/api/v1/cases/{case_id}", headers=h_b).status_code == 403
    assert client.get(f"/api/v1/meetings/{mid}", headers=h_b).status_code == 403
    assert client.put(f"/api/v1/meetings/{mid}/transcript", headers=h_b, json={"segments": []}).status_code == 403

    # Transcript validation: invalid speaker id -> 422
    bad_spk = client.put(f"/api/v1/meetings/{mid}/transcript", headers=h_a, json={
        "segments": [{"speakerId": "HACKER", "text": "hello"}],
    })
    assert bad_spk.status_code == 422

    # Valid transcript
    ok_tr = client.put(f"/api/v1/meetings/{mid}/transcript", headers=h_a, json={
        "segments": [{"speakerId": "S1", "text": "Good morning"}],
    })
    assert ok_tr.status_code == 200
