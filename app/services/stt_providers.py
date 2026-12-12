import json
import pathlib
import tempfile
from fastapi import HTTPException

MAX_SEGMENTS = 500
MAX_SEGMENT_TEXT = 5000


def _norm_speaker(raw_spk) -> str:
    s = str(raw_spk or "0")
    if s.startswith("S") and s[1:].isdigit():
        return f"S{max(int(s[1:]), 1)}"
    if s.isdigit():
        return f"S{max(int(s) + 1, 1)}"
    return "S1"


def transcribe_with_sarvam(audio_path: pathlib.Path, duration_sec: int, settings, num_speakers: int | None = None) -> tuple[str, list[dict]]:
    if not settings.sarvam_api_key:
        raise HTTPException(503, "SARVAM_API_KEY is not configured")
    from sarvamai import SarvamAI

    job_kwargs = {
        "model": "saaras:v3",
        "mode": "codemix",
        "language_code": "unknown",
        "with_diarization": True,
    }
    if num_speakers is not None and int(num_speakers) > 0:
        job_kwargs["num_speakers"] = int(num_speakers)
    client = SarvamAI(api_subscription_key=settings.sarvam_api_key)
    job = client.speech_to_text_job.create_job(**job_kwargs)
    job.upload_files(file_paths=[str(audio_path)])
    job.start()
    job.wait_until_complete(timeout=1800)

    with tempfile.TemporaryDirectory() as tmpdir:
        job.download_outputs(output_dir=tmpdir)
        files = list(pathlib.Path(tmpdir).glob("*.json"))
        if not files:
            raise HTTPException(502, "Sarvam AI returned no transcript output")
        raw = json.loads(files[0].read_text(encoding="utf-8"))

    entries = (raw.get("diarized_transcript") or {}).get("entries") or []
    segments = []
    for i, e in enumerate(entries[:MAX_SEGMENTS]):
        spk = _norm_speaker(e.get("speaker_id"))
        segments.append({
            "id": f"seg_{i + 1}",
            "speaker": spk,
            "speakerId": spk,
            "start": float(e.get("start_time_seconds") or 0),
            "end": float(e.get("end_time_seconds") or 0),
            "text": str(e.get("transcript") or "")[:MAX_SEGMENT_TEXT],
        })
    if not segments and raw.get("transcript"):
        segments = [{
            "id": "seg_1",
            "speaker": "S1",
            "speakerId": "S1",
            "start": 0.0,
            "end": float(duration_sec or 0),
            "text": str(raw["transcript"])[:MAX_SEGMENT_TEXT],
        }]
    return raw.get("language_code") or "Tamil + English", segments

