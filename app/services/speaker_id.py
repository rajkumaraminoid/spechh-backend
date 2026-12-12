from __future__ import annotations

import os
import pathlib
from typing import Any

EMBEDDING_DIM = 192
DEFAULT_THRESHOLD = float(os.environ.get("SPEAKER_MATCH_THRESHOLD", "0.72"))
AMBIGUITY_MARGIN = float(os.environ.get("SPEAKER_AMBIGUITY_MARGIN", "0.05"))
SEGMENT_HINT_THRESHOLD = float(os.environ.get("SPEAKER_SEGMENT_HINT_THRESHOLD", "0.60"))
TARGET_SR = 16000

_classifier: Any = None
_load_error: str | None = None


def get_classifier(models_dir: pathlib.Path | None = None):
    """Lazily load SpeechBrain ECAPA-TDNN model (speechbrain/spkrec-ecapa-voxceleb)."""
    global _classifier, _load_error
    if _classifier is not None:
        return _classifier
    if _load_error is not None:
        return None
    try:
        from speechbrain.inference.speaker import EncoderClassifier
        from speechbrain.utils.fetching import LocalStrategy

        savedir = (models_dir or pathlib.Path("./storage/models/ecapa"))
        savedir.mkdir(parents=True, exist_ok=True)
        _classifier = EncoderClassifier.from_hparams(
            source="speechbrain/spkrec-ecapa-voxceleb",
            savedir=str(savedir),
            run_opts={"device": "cpu"},
            local_strategy=LocalStrategy.COPY,
        )
        return _classifier
    except Exception as e:
        _load_error = str(e)
        return None


def is_model_available() -> bool:
    return get_classifier() is not None


def decode_audio_16k(audio_path: pathlib.Path):
    """Decode any audio file to mono 16kHz float32 numpy array using PyAV."""
    import av
    import numpy as np

    resampler = av.AudioResampler(format="flt", layout="mono", rate=TARGET_SR)
    chunks: list[np.ndarray] = []
    with av.open(str(audio_path)) as container:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            return np.zeros(0, dtype=np.float32)
        for frame in container.decode(stream):
            for out_frame in resampler.resample(frame):
                arr = out_frame.to_ndarray()
                chunks.append(arr.reshape(-1).astype(np.float32))
        for out_frame in resampler.resample(None):
            arr = out_frame.to_ndarray()
            chunks.append(arr.reshape(-1).astype(np.float32))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks)


def _l2_norm(vec):
    import numpy as np

    arr = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-9:
        return arr
    return arr / norm


def is_usable_audio(samples, min_secs: float = 0.8, min_rms: float = 0.003) -> bool:
    """Check minimum duration and RMS energy to skip silence or ultra-short clips."""
    import numpy as np

    if len(samples) < int(min_secs * TARGET_SR):
        return False
    rms = float(np.sqrt(np.mean(np.square(samples))))
    return rms >= min_rms


def extract_embedding_from_samples(samples) -> list[float] | None:
    """Compute a normalized 192-d ECAPA-TDNN embedding from 16kHz mono samples."""
    clf = get_classifier()
    if clf is None or len(samples) < int(0.4 * TARGET_SR):
        return None
    import numpy as np
    import torch

    with torch.no_grad():
        tensor = torch.from_numpy(samples).unsqueeze(0)
        emb = clf.encode_batch(tensor).squeeze().cpu().numpy().astype(np.float32)
    return _l2_norm(emb).tolist()


def extract_embedding_from_file(audio_path: pathlib.Path) -> tuple[list[float] | None, float]:
    """Decode an audio file and extract a 192-d ECAPA-TDNN embedding + duration."""
    try:
        samples = decode_audio_16k(audio_path)
    except Exception:
        return None, 0.0
    dur = round(len(samples) / TARGET_SR, 2) if len(samples) else 0.0
    if not is_usable_audio(samples, min_secs=0.8):
        return None, dur
    return extract_embedding_from_samples(samples), dur


def extract_segment_embeddings(audio_path: pathlib.Path, segments: list[dict]) -> dict[str, list[float]]:
    """Extract normalized ECAPA-TDNN embeddings for each usable transcript segment."""
    if not segments:
        return {}
    clf = get_classifier()
    if clf is None:
        return {}
    try:
        audio = decode_audio_16k(audio_path)
    except Exception:
        return {}
    if len(audio) == 0:
        return {}

    seg_embs: dict[str, list[float]] = {}
    for s in segments:
        sid = s.get("id")
        if not sid:
            continue
        start_i = max(0, int(float(s.get("start", 0)) * TARGET_SR))
        end_i = min(len(audio), int(float(s.get("end", 0)) * TARGET_SR))
        clip = audio[start_i:end_i]
        if not is_usable_audio(clip, min_secs=0.8):
            continue
        emb = extract_embedding_from_samples(clip)
        if emb is not None:
            seg_embs[sid] = emb
    return seg_embs


def aggregate_speaker_embeddings(segments: list[dict], seg_embs: dict[str, list[float]]) -> dict[str, list[float]]:
    """Compute one L2-normalized embedding per diarized speaker ID."""
    import numpy as np

    by_spk: dict[str, list[list[float]]] = {}
    for s in segments:
        sid = s.get("id")
        spk = s.get("speakerId") or s.get("speaker")
        if sid and spk and sid in seg_embs:
            by_spk.setdefault(spk, []).append(seg_embs[sid])
    out: dict[str, list[float]] = {}
    for spk, embs in by_spk.items():
        mean_vec = np.mean(np.asarray(embs, dtype=np.float32), axis=0)
        out[spk] = _l2_norm(mean_vec).tolist()
    return out


def cosine_similarity(a: list[float], b: list[float]) -> float:
    import numpy as np

    va = _l2_norm(np.asarray(a, dtype=np.float32))
    vb = _l2_norm(np.asarray(b, dtype=np.float32))
    if va.shape != vb.shape or va.size == 0:
        return 0.0
    return float(np.dot(va, vb))


def match_speaker(
    emb: list[float],
    profiles: list[dict],
    threshold: float = DEFAULT_THRESHOLD,
    margin: float = AMBIGUITY_MARGIN,
) -> tuple[dict | None, float, bool]:
    """Compare an embedding against all consented voice profiles.

    Each profile dict has: {"id", "name", "role", "samples": [[float, ...], ...]}.
    Returns (best_profile_or_None, best_score, is_ambiguous).
    """
    if not emb or not profiles:
        return None, 0.0, False

    scored: list[tuple[float, dict]] = []
    for p in profiles:
        samples = p.get("samples") or []
        if not samples:
            continue
        best_sample_score = max(cosine_similarity(emb, s) for s in samples)
        scored.append((best_sample_score, p))

    if not scored:
        return None, 0.0, False

    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best_profile = scored[0]
    if best_score < threshold:
        return None, round(best_score, 4), False

    if len(scored) > 1 and (best_score - scored[1][0]) < margin:
        return None, round(best_score, 4), True

    return best_profile, round(best_score, 4), False


def validate_segments(
    segments: list[dict],
    seg_embs: dict[str, list[float]],
    profiles: list[dict],
    current_mappings: dict[str, dict],
    hint_threshold: float = SEGMENT_HINT_THRESHOLD,
) -> list[dict]:
    """Detect suspicious segments whose embedding strongly matches a different profile."""
    if not seg_embs or not profiles:
        return []
    hints: list[dict] = []
    for s in segments:
        sid = s.get("id")
        spk = s.get("speakerId") or s.get("speaker")
        if not sid or not spk or sid not in seg_embs:
            continue
        cur_profile_id = (current_mappings.get(spk) or {}).get("profileId")
        best_p, score, ambiguous = match_speaker(seg_embs[sid], profiles, threshold=hint_threshold, margin=AMBIGUITY_MARGIN)
        if best_p and not ambiguous and best_p["id"] != cur_profile_id:
            hints.append({
                "segmentId": sid,
                "currentSpeaker": spk,
                "suggestedProfileId": best_p["id"],
                "suggestedName": best_p["name"],
                "suggestedRole": best_p.get("role") or "Other",
                "confidence": score,
            })
    return hints
