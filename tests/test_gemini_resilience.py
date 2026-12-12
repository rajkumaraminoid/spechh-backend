import json
import httpx
import pytest

import app.services.llm_provider as lp
from app.services.llm_provider import AI_LIST_KEYS, AI_SINGLE_KEYS, GeminiProvider, LLMError
from .conftest import WEBM, meta


def _valid_gemini_payload() -> dict:
    out: dict = {
        k: {"text": "Summary from seg_1", "sourceSegmentIds": ["seg_1"]}
        for k in AI_SINGLE_KEYS
    }
    for k in AI_LIST_KEYS:
        out[k] = [{"id": f"{k}_1", "text": "Fact", "sourceSegmentIds": ["seg_1"]}]
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(out)}]}}]}


def _resp(status_code: int, body: dict | None = None, headers: dict | None = None) -> httpx.Response:
    req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/test:generateContent")
    return httpx.Response(status_code, json=body if body is not None else {}, headers=headers or {}, request=req)


def _seed_meeting_with_transcript(client, admin, seeded):
    c, cs = seeded
    rec = client.post(
        "/api/v1/recordings", headers=admin, data={"meta": meta(c, cs)},
        files={"file": ("t.webm", WEBM, "audio/webm")},
    ).json()
    mid = rec["meeting"]["id"]
    segments = [{"id": "seg_1", "speakerId": "S1", "start": 0.0, "end": 5.0, "text": "Property dispute"}]
    put_r = client.put(f"/api/v1/meetings/{mid}/transcript", headers=admin, json={"segments": segments})
    assert put_r.status_code == 200, put_r.text
    return mid, segments


def test_gemini_503_twice_then_succeeds(monkeypatch):
    sleeps = []
    calls = []
    responses = [_resp(503), _resp(503), _resp(200, _valid_gemini_payload())]

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, timeout))
        return responses.pop(0)

    monkeypatch.setattr(lp.httpx, "post", fake_post)
    monkeypatch.setattr(lp.time, "sleep", lambda s: sleeps.append(s))

    provider = GeminiProvider(api_key="test-key-not-real", model="primary-model")
    result = provider.analyze("prompt", {})
    assert "overallSummary" in result
    assert len(calls) == 3
    assert len(sleeps) == 2
    assert all(s > 0 for s in sleeps)
    assert isinstance(calls[0][1], httpx.Timeout)
    assert provider.last_model == "primary-model"


def test_gemini_always_503_fails_with_busy_message_and_preserves_transcript(client, admin, seeded, monkeypatch):
    import app.routers.phase_a as pa

    sleeps = []
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return _resp(503)

    monkeypatch.setattr(lp.httpx, "post", fake_post)
    monkeypatch.setattr(lp.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(
        pa,
        "get_llm_provider",
        lambda settings: GeminiProvider(api_key="test-key-not-real", model="primary-model", fallback_model=""),
    )

    mid, orig_segments = _seed_meeting_with_transcript(client, admin, seeded)
    r = client.post(f"/api/v1/meetings/{mid}/analyze", headers=admin)
    assert r.status_code == 202, r.text

    st = client.get(f"/api/v1/meetings/{mid}/analysis-status", headers=admin)
    assert st.status_code == 200
    assert st.json()["analysisStatus"] == "Failed"
    assert st.json()["analysisError"] == "Gemini is busy. Please try again in a few minutes."
    assert len(calls) == 4  # 1 initial + 3 retries (job must not double-retry)
    assert len(sleeps) == 3

    tr = client.get(f"/api/v1/meetings/{mid}/transcript", headers=admin)
    assert tr.status_code == 200
    assert tr.json()["segments"] == orig_segments


@pytest.mark.parametrize("status_code,expected_msg", [
    (401, "Gemini authentication failed. Check GEMINI_API_KEY."),
    (403, "Gemini authentication failed. Check GEMINI_API_KEY."),
    (400, "Gemini API error (400)."),
    (404, "Gemini API error (404)."),
])
def test_gemini_non_retryable_status_never_retries(monkeypatch, status_code, expected_msg):
    sleeps = []
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return _resp(status_code)

    monkeypatch.setattr(lp.httpx, "post", fake_post)
    monkeypatch.setattr(lp.time, "sleep", lambda s: sleeps.append(s))

    provider = GeminiProvider(api_key="test-key-not-real", model="primary-model", fallback_model="fallback-model")
    with pytest.raises(LLMError, match=expected_msg.replace("(", r"\(").replace(")", r"\)")):
        provider.analyze("prompt", {})

    assert len(calls) == 1
    assert len(sleeps) == 0


def test_gemini_429_honours_retry_after_and_skips_daily_quota(monkeypatch):
    sleeps = []
    responses = [
        _resp(429, {"error": {"message": "Rate limit"}}, headers={"Retry-After": "4"}),
        _resp(200, _valid_gemini_payload()),
    ]
    monkeypatch.setattr(lp.httpx, "post", lambda *a, **kw: responses.pop(0))
    monkeypatch.setattr(lp.time, "sleep", lambda s: sleeps.append(s))

    provider = GeminiProvider(api_key="test-key-not-real", model="primary-model")
    res = provider.analyze("prompt", {})
    assert "overallSummary" in res
    assert sleeps == [4.0]

    # Daily quota error must not retry
    daily_calls = []
    daily_sleeps = []

    def fake_daily(*a, **kw):
        daily_calls.append(1)
        return _resp(429, {"error": {"message": "Quota exceeded for GenerateRequestsPerDayPerProjectPerModel"}})

    monkeypatch.setattr(lp.httpx, "post", fake_daily)
    monkeypatch.setattr(lp.time, "sleep", lambda s: daily_sleeps.append(s))
    with pytest.raises(LLMError, match="429"):
        provider.analyze("prompt", {})
    assert len(daily_calls) == 1
    assert daily_sleeps == []


def test_gemini_fallback_model_used_once_on_503_and_saved_in_metadata(client, admin, seeded, monkeypatch):
    import app.routers.phase_a as pa

    calls = []
    sleeps = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        if "fallback-model" in url:
            return _resp(200, _valid_gemini_payload())
        return _resp(503)

    monkeypatch.setattr(lp.httpx, "post", fake_post)
    monkeypatch.setattr(lp.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(
        pa,
        "get_llm_provider",
        lambda settings: GeminiProvider(
            api_key="test-key-not-real",
            model="primary-model",
            fallback_model="fallback-model",
        ),
    )

    mid, _ = _seed_meeting_with_transcript(client, admin, seeded)
    r = client.post(f"/api/v1/meetings/{mid}/analyze", headers=admin)
    assert r.status_code == 202

    st = client.get(f"/api/v1/meetings/{mid}/analysis-status", headers=admin)
    assert st.json()["analysisStatus"] == "Completed"

    an = client.get(f"/api/v1/meetings/{mid}/ai-analysis", headers=admin)
    assert an.status_code == 200
    assert an.json()["model"] == "fallback-model"
    assert len(calls) == 5  # 4 attempts on primary + 1 on fallback
    assert len(sleeps) == 3


def test_build_analysis_prompt_depth_and_grounding():
    segments = [{"id": "seg_1", "speakerId": "S1", "start": 0.0, "text": "Client paid 50000 on 12/01/2026."}]
    speakers = {"S1": {"name": "Gokul", "role": "Client"}}
    prompt = lp.build_analysis_prompt(segments, speakers)
    assert "2 to 3 complete sentences" in prompt
    assert "speaker role" in prompt
    assert "overallSummary" in prompt
    assert "quickSummary" in prompt
    assert "Speaker N" in prompt
    assert "Tamil, Tanglish, and English" in prompt
    assert "not mentioned" in prompt
    assert "legal conclusions as facts" in prompt
    assert "If the transcript is short, the analysis may be short" in prompt
    assert "Gokul (Client)" in prompt


def test_gemini_generation_config_and_truncation_fails_without_saving(client, admin, seeded, monkeypatch):
    import app.routers.phase_a as pa

    captured_payloads = []

    def fake_post(url, headers=None, json=None, timeout=None):
        captured_payloads.append(json)
        body = {
            "candidates": [{
                "finishReason": "MAX_TOKENS",
                "content": {"parts": [{"text": '{"overallSummary": {"text": "cut'}]},
            }]
        }
        return _resp(200, body)

    monkeypatch.setattr(lp.httpx, "post", fake_post)
    monkeypatch.setattr(
        pa,
        "get_llm_provider",
        lambda settings: GeminiProvider(api_key="test-key-not-real", model="primary-model"),
    )

    mid, _ = _seed_meeting_with_transcript(client, admin, seeded)
    r = client.post(f"/api/v1/meetings/{mid}/analyze", headers=admin)
    assert r.status_code == 202

    assert captured_payloads[0]["generationConfig"]["temperature"] == 0.1
    assert captured_payloads[0]["generationConfig"]["maxOutputTokens"] >= 8192

    st = client.get(f"/api/v1/meetings/{mid}/analysis-status", headers=admin)
    assert st.status_code == 200
    assert st.json()["analysisStatus"] == "Failed"
    assert "cut off" in st.json()["analysisError"].lower()

    an = client.get(f"/api/v1/meetings/{mid}/ai-analysis", headers=admin)
    assert an.status_code == 404


def test_validate_and_ground_analysis_flags_unsupported_numbers():
    raw = {k: {"text": "Summary", "sourceSegmentIds": ["seg_1"]} for k in AI_SINGLE_KEYS}
    for k in AI_LIST_KEYS:
        raw[k] = [{"id": f"{k}_1", "text": "Amount 99999 on 01/02/2025", "sourceSegmentIds": ["seg_1"]}]
    segments = [{"id": "seg_1", "text": "Client mentioned property dispute."}]
    grounded = lp.validate_and_ground_analysis(raw, segments)
    assert grounded["amounts"][0]["unsupported"] is True
    assert grounded["dates"][0]["unsupported"] is True
