import json
import random
import re
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import httpx

PROMPT_VERSION = "v1.1"

AI_LIST_KEYS = [
    "topics", "facts", "legalIssues", "dates", "amounts", "documents",
    "claims", "arguments", "questions", "admissions", "risks", "nextSteps",
    "actionItems", "followUp",
]
AI_SINGLE_KEYS = ["overallSummary", "quickSummary"]

ANALYSIS_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        **{
            k: {
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING"},
                    "sourceSegmentIds": {"type": "ARRAY", "items": {"type": "STRING"}},
                },
                "required": ["text", "sourceSegmentIds"],
            }
            for k in AI_SINGLE_KEYS
        },
        **{
            k: {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "id": {"type": "STRING"},
                        "text": {"type": "STRING"},
                        "sourceSegmentIds": {"type": "ARRAY", "items": {"type": "STRING"}},
                    },
                    "required": ["id", "text", "sourceSegmentIds"],
                },
            }
            for k in AI_LIST_KEYS
        },
    },
    "required": [*AI_SINGLE_KEYS, *AI_LIST_KEYS],
}


class LLMError(RuntimeError):
    pass


class LLMProvider(ABC):
    name: str = "base"
    model: str = ""

    @abstractmethod
    def analyze(self, prompt: str, schema: dict) -> dict:
        ...


class GeminiProvider(LLMProvider):
    name = "gemini"
    MAX_RETRIES = 3
    BACKOFF_SECONDS = (2.0, 5.0, 12.0)
    TRANSIENT_STATUS_CODES = frozenset({500, 502, 503, 504})
    NON_RETRYABLE_STATUS_CODES = frozenset({400, 401, 403, 404})
    DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
    BUSY_MESSAGE = "Gemini is busy. Please try again in a few minutes."

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        fallback_model: str = "",
        timeout: httpx.Timeout | float | None = None,
    ):
        self.api_key = api_key
        self.model = model
        self.fallback_model = (fallback_model or "").strip()
        self.last_model = model
        self.timeout = timeout if timeout is not None else self.DEFAULT_TIMEOUT

    @staticmethod
    def _is_daily_quota_error(response: httpx.Response) -> bool:
        try:
            body = response.text.lower()
        except Exception:
            return False
        return any(tok in body for tok in ("perday", "per_day", "requestsperday", "daily"))

    @staticmethod
    def _parse_retry_after(response: httpx.Response) -> float | None:
        raw = response.headers.get("Retry-After")
        if not raw:
            return None
        val = raw.strip()
        try:
            return max(0.0, float(val))
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError):
            return None

    def _backoff_delay(self, attempt: int) -> float:
        base = self.BACKOFF_SECONDS[min(attempt, len(self.BACKOFF_SECONDS) - 1)]
        return base * random.uniform(0.85, 1.15)

    def _post_once(self, model_name: str, payload: dict) -> tuple[dict | None, int | None, str | None, float | None]:
        """Execute a single Gemini request.

        Returns (parsed_json, status_code, error_message, retry_after_seconds).
        Raises LLMError immediately on non-retryable errors.
        """
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        try:
            r = httpx.post(
                url,
                headers={"x-goog-api-key": self.api_key},
                json=payload,
                timeout=self.timeout,
            )
        except httpx.TimeoutException:
            return None, None, self.BUSY_MESSAGE, None
        except httpx.HTTPError:
            return None, None, self.BUSY_MESSAGE, None

        if r.status_code in (401, 403):
            raise LLMError("Gemini authentication failed. Check GEMINI_API_KEY.")
        if r.status_code in (400, 404):
            raise LLMError(f"Gemini API error ({r.status_code}).")
        if r.status_code == 429:
            msg = "Gemini rate limit or quota exceeded (429). Please wait and retry."
            if self._is_daily_quota_error(r):
                raise LLMError(msg)
            return None, 429, msg, self._parse_retry_after(r)
        if r.status_code in self.TRANSIENT_STATUS_CODES:
            return None, r.status_code, self.BUSY_MESSAGE, None
        if r.status_code != 200:
            raise LLMError(f"Gemini API error ({r.status_code}).")

        try:
            data = r.json()
            cand = data["candidates"][0]
            if cand.get("finishReason") == "MAX_TOKENS":
                raise LLMError("Gemini response was cut off (output limit reached). Please try again.")
            text = cand["content"]["parts"][0]["text"]
            return json.loads(text), 200, None, None
        except LLMError:
            raise
        except (KeyError, IndexError, ValueError, TypeError):
            raise LLMError("Gemini returned malformed JSON output.")

    def analyze(self, prompt: str, schema: dict) -> dict:
        if not self.api_key:
            raise LLMError("GEMINI_API_KEY is not configured.")
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 8192,
                "responseMimeType": "application/json",
                "responseSchema": schema,
            },
        }

        last_status: int | None = None
        last_err: str = self.BUSY_MESSAGE
        for attempt in range(self.MAX_RETRIES + 1):
            parsed, status_code, err_msg, retry_after = self._post_once(self.model, payload)
            if parsed is not None:
                self.last_model = self.model
                return parsed
            last_status = status_code
            last_err = err_msg or self.BUSY_MESSAGE
            if attempt < self.MAX_RETRIES:
                delay = retry_after if retry_after is not None else self._backoff_delay(attempt)
                time.sleep(delay)

        if last_status == 503 and self.fallback_model and self.fallback_model != self.model:
            parsed, _status_code, err_msg, _retry_after = self._post_once(self.fallback_model, payload)
            if parsed is not None:
                self.last_model = self.fallback_model
                return parsed
            last_err = err_msg or self.BUSY_MESSAGE

        raise LLMError(last_err)


def get_llm_provider(settings) -> LLMProvider:
    if settings.llm_provider == "gemini":
        return GeminiProvider(
            settings.gemini_api_key,
            settings.gemini_model,
            getattr(settings, "gemini_fallback_model", ""),
        )
    raise LLMError(f"Unsupported LLM_PROVIDER: {settings.llm_provider}")


def build_analysis_prompt(segments: list[dict], speaker_mappings: dict) -> str:
    lines = []
    for seg in segments:
        sid = seg.get("speakerId") or seg.get("speaker") or "S1"
        mapped = (speaker_mappings or {}).get(sid) or {}
        if mapped.get("name"):
            role = f"{mapped['name']} ({mapped.get('role') or 'Participant'})"
        else:
            num = sid.replace("S", "") if sid.startswith("S") else sid
            role = f"Speaker {num} (unassigned)"
        lines.append(f"[{seg.get('id')}] ({seg.get('start', 0)}s) {role}: {seg.get('text', '')}")

    transcript_block = "\n".join(lines)
    return (
        "You are a legal meeting assistant. Analyze ONLY the transcript below.\n"
        "Extract EVERY relevant item that appears in the transcript. Return an empty list [] ONLY if that kind of information truly does not appear.\n\n"
        "Summary Rules:\n"
        "- overallSummary: one short, neutral plain-narrative paragraph. Do NOT mention 'Speaker 1', 'Speaker 2', or 'unassigned'; refer to who did what by their mapped role or as 'the person' only if the transcript says so.\n"
        "- quickSummary: one or two neutral plain-narrative sentences with the same rule (no 'Speaker 1', 'Speaker 2', or 'unassigned').\n\n"
        "Section Guide (map to the JSON schema keys):\n"
        "- Key Facts (facts): concrete factual events or statements from the transcript.\n"
        "- Client Statements (claims) & Advocate Discussion (arguments): if speaker roles are mapped, use them; if speakers are unassigned, group statements under 'Speaker N' rather than leaving the sections empty.\n"
        "- Client Concerns (risks): worries, risks, or adverse outcomes raised.\n"
        "- Legal Topics (topics, legalIssues): legal subjects, statutes, or disputes discussed.\n"
        "- Important Dates (dates): every date, deadline, or timeframe mentioned.\n"
        "- Documents Mentioned (documents): every deed, notice, agreement, receipt, or record mentioned.\n"
        "- Important Names (claims/facts): include exact names of people, places, and entities as spoken.\n"
        "- Financial Details (amounts): every amount, fee, payment, or valuation mentioned.\n"
        "- Next Steps & Action Items (nextSteps, actionItems): concrete next actions or tasks.\n"
        "- Missing Information & Follow-up Questions (questions, followUp): gaps to clarify and follow-up questions.\n\n"
        "Depth & Style:\n"
        "- Write each list item in 2 to 3 complete sentences stating who said it, the speaker role (or 'Speaker N' if unassigned), and exact details (names, amounts, dates, document names as spoken).\n"
        "- Keep Tamil, Tanglish, and English terms as spoken.\n"
        "- Do NOT add content that is not in the transcript just to look more detailed. If the transcript is short, the analysis may be short.\n\n"
        "Grounding Rules:\n"
        "- Use ONLY facts explicitly stated in the transcript.\n"
        "- Do NOT invent names, dates, amounts, or documents.\n"
        "- Do NOT state legal conclusions as facts.\n"
        "- Write 'not mentioned' when information is missing.\n"
        "- Every item MUST include sourceSegmentIds referencing the [seg_id]s above.\n\n"
        f"TRANSCRIPT:\n{transcript_block}"
    )


_NUM_RE = re.compile(r"\b\d+(?:[.,:/-]\d+)*\b")


def validate_and_ground_analysis(raw: dict, segments: list[dict]) -> dict:
    if not isinstance(raw, dict):
        raise LLMError("Malformed AI output: expected JSON object.")
    seg_map = {str(s.get("id")): str(s.get("text") or "") for s in segments}

    for k in AI_SINGLE_KEYS:
        if k not in raw or not isinstance(raw[k], dict) or "text" not in raw[k]:
            raise LLMError(f"Malformed AI output: missing '{k}'.")
        ids = [i for i in (raw[k].get("sourceSegmentIds") or []) if i in seg_map]
        raw[k]["sourceSegmentIds"] = ids

    for k in AI_LIST_KEYS:
        if k not in raw or not isinstance(raw[k], list):
            raise LLMError(f"Malformed AI output: missing list '{k}'.")
        cleaned = []
        for idx, item in enumerate(raw[k]):
            if not isinstance(item, dict) or "text" not in item:
                raise LLMError(f"Malformed AI output item in '{k}'.")
            ids = [i for i in (item.get("sourceSegmentIds") or []) if i in seg_map]
            cited_text = " ".join(seg_map[i] for i in ids)
            nums = _NUM_RE.findall(str(item["text"]))
            unsupported = any(n not in cited_text for n in nums) if nums else False
            cleaned.append({
                "id": str(item.get("id") or f"{k}_{idx + 1}"),
                "text": str(item["text"]),
                "sourceSegmentIds": ids,
                **({"unsupported": True} if unsupported else {}),
            })
        raw[k] = cleaned

    return raw
