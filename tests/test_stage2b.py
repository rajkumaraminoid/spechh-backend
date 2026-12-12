import json
from app.services.llm_provider import AI_LIST_KEYS, AI_SINGLE_KEYS, LLMError, LLMProvider


class _StubGoodProvider(LLMProvider):
    name = "stub"
    model = "stub-1"

    def analyze(self, prompt, schema):
        out: dict = {k: {"text": "Summary from seg_1", "sourceSegmentIds": ["seg_1", "bad_id"]} for k in AI_SINGLE_KEYS}
        for k in AI_LIST_KEYS:
            if k == "amounts":
                out[k] = [{"id": "a1", "text": "Amount 99999 not in seg", "sourceSegmentIds": ["seg_1"]}]
            else:
                out[k] = [{"id": f"{k}_1", "text": "Fact", "sourceSegmentIds": ["seg_1"]}]
        return out


class _StubBadProvider(LLMProvider):
    name = "stub-bad"
    model = "stub-bad-1"

    def analyze(self, prompt, schema):
        raise LLMError("Malformed AI output")


def _seed_transcript(client, headers):
    c = client.post("/api/v1/clients", headers=headers, json={
        "name": "S2B Client", "email": "s2b@example.com", "phone": "9876543210",
    }).json()
    cs = client.post("/api/v1/cases", headers=headers, json={
        "title": "S2B Case", "clientId": c["id"], "type": "Civil", "court": "High Court",
    }).json()
    meta = json.dumps({
        "title": "S2B Meeting", "clientId": c["id"], "caseId": cs["id"],
        "type": "Initial Consultation", "consent": True, "durationSec": 5,
    })
    rec = client.post(
        "/api/v1/recordings", headers=headers, data={"meta": meta},
        files={"file": ("t.webm", b"\x1a\x45\xdf\xa3" + b"\x00" * 32, "audio/webm")},
    ).json()
    mid = rec["meeting"]["id"]
    client.put(f"/api/v1/meetings/{mid}/transcript", headers=headers, json={
        "segments": [{"id": "seg_1", "speakerId": "S1", "start": 0.0, "end": 5.0, "text": "Property dispute"}],
    })
    return mid


def test_analyze_with_stub_provider_success_and_grounding(client, admin_headers, monkeypatch):
    import app.routers.phase_a as pa
    monkeypatch.setattr(pa, "get_llm_provider", lambda settings: _StubGoodProvider())

    mid = _seed_transcript(client, admin_headers)
    r = client.post(f"/api/v1/meetings/{mid}/analyze", headers=admin_headers)
    assert r.status_code == 202, r.text

    st = client.get(f"/api/v1/meetings/{mid}/analysis-status", headers=admin_headers)
    assert st.status_code == 200
    assert st.json()["analysisStatus"] == "Completed"

    an = client.get(f"/api/v1/meetings/{mid}/ai-analysis", headers=admin_headers)
    assert an.status_code == 200
    body = an.json()
    assert body["provider"] == "stub"
    assert body["model"] == "stub-1"
    assert body["promptVersion"] == "v1.0"
    assert body["generatedAt"] is not None
    # Unknown segment id dropped
    assert body["data"]["overallSummary"]["sourceSegmentIds"] == ["seg_1"]
    # Unsupported number flagged
    assert body["data"]["amounts"][0]["unsupported"] is True


def test_analyze_with_stub_provider_failure_sets_failed_status(client, admin_headers, monkeypatch):
    import app.routers.phase_a as pa
    monkeypatch.setattr(pa, "get_llm_provider", lambda settings: _StubBadProvider())

    mid = _seed_transcript(client, admin_headers)
    r = client.post(f"/api/v1/meetings/{mid}/analyze", headers=admin_headers)
    assert r.status_code == 202

    st = client.get(f"/api/v1/meetings/{mid}/analysis-status", headers=admin_headers)
    assert st.status_code == 200
    assert st.json()["analysisStatus"] == "Failed"
    assert "Malformed" in st.json()["analysisError"]
