from datetime import datetime, timezone
from typing import Any
import json
import pathlib
import tempfile
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings as get_app_settings
from ..database import SessionLocal, get_db
from ..models import ActionItem, AIAnalysis, ApprovalHistory, Case, Client, Meeting, Recording, SmartNote, SpeakerMapping, Transcript, User, UserSettings, VoiceProfile, VoiceSample
from ..schemas import (
    ActionItemIn,
    ActionItemOut,
    ActionItemPatch,
    AIAnalysisIn,
    AIAnalysisOut,
    ApprovalActionIn,
    ApprovalHistoryOut,
    MeetingOut,
    SmartNoteIn,
    SmartNoteOut,
    SpeakerMappingIn,
    SpeakerMappingOut,
    TranscriptIn,
    TranscriptOut,
    UserSettingsIn,
    UserSettingsOut,
    VoiceProfileOut,
    VoiceSampleOut,
)
from ..security import audit, current_user, require_roles
from ..services import ids, speaker_id
from ..services.storage import get_storage
from ..services.llm_provider import ANALYSIS_SCHEMA, LLMError, PROMPT_VERSION, build_analysis_prompt, get_llm_provider, validate_and_ground_analysis
from ..services.stt_providers import transcribe_with_sarvam

router = APIRouter(tags=["phase_a"])

ALLOWED_SPEAKERS = {"S1", "S2", "S3", "S4", "S5"}
MAX_SEGMENTS = 500
MAX_SEGMENT_TEXT = 5000
ALLOWED_APPROVAL_ACTIONS = {"Approved", "Rejected", "Regenerated"}


def _get_meeting(db: Session, mid: str, user: User) -> Meeting:
    m = db.get(Meeting, mid)
    if not m:
        raise HTTPException(404, "Meeting not found")
    if user.role != "admin":
        case = db.get(Case, m.case_id)
        client = db.get(Client, m.client_id)
        case_owner = case.owner_id if case else None
        client_owner = client.owner_id if client else None
        if case_owner not in (None, user.id) or client_owner not in (None, user.id):
            raise HTTPException(403, "Forbidden")
    return m


def _validate_segments(segments: list) -> None:
    if len(segments) > MAX_SEGMENTS:
        raise HTTPException(422, f"Too many transcript segments (max {MAX_SEGMENTS})")
    for i, seg in enumerate(segments):
        if not isinstance(seg, dict):
            raise HTTPException(422, f"Segment {i} must be an object")
        spk = seg.get("speakerId") or seg.get("speaker")
        if spk is not None and spk not in ALLOWED_SPEAKERS:
            raise HTTPException(422, f"Invalid speaker id '{spk}' in segment {i}")
        text = seg.get("text", "")
        if not isinstance(text, str) or len(text) > MAX_SEGMENT_TEXT:
            raise HTTPException(422, f"Segment {i} text exceeds {MAX_SEGMENT_TEXT} characters")


@router.get("/meetings/{mid}/transcript", response_model=TranscriptOut)
def get_transcript(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _get_meeting(db, mid, user)
    t = db.scalar(select(Transcript).where(Transcript.meeting_id == mid))
    if not t:
        raise HTTPException(404, "Transcript not found")
    return t


@router.put("/meetings/{mid}/transcript", response_model=TranscriptOut)
def put_transcript(mid: str, body: TranscriptIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _get_meeting(db, mid, user)
    _validate_segments(body.segments)
    t = db.scalar(select(Transcript).where(Transcript.meeting_id == mid))
    if t:
        t.language = body.language
        t.segments = body.segments
    else:
        t = Transcript(meeting_id=mid, language=body.language, segments=body.segments)
        db.add(t)
    m.transcript_status = "Completed"
    m.transcript_reviewed_at = None
    m.transcript_reviewed_by = None
    audit(db, user, "upsert", "transcript", mid, request=request)
    db.commit()
    db.refresh(t)
    return t


@router.post("/meetings/{mid}/transcript/review", response_model=MeetingOut)
def review_transcript(mid: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _get_meeting(db, mid, user)
    m.transcript_reviewed_at = datetime.now(timezone.utc)
    m.transcript_reviewed_by = user.id
    audit(db, user, "transcript_review", "meeting", mid, request=request)
    db.commit()
    db.refresh(m)
    return m


@router.get("/meetings/{mid}/speakers", response_model=SpeakerMappingOut)
def get_speakers(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _get_meeting(db, mid, user)
    s = db.scalar(select(SpeakerMapping).where(SpeakerMapping.meeting_id == mid))
    if not s:
        return SpeakerMappingOut(meeting_id=mid, mappings={}, updated_at=datetime.now(timezone.utc))
    return s


@router.put("/meetings/{mid}/speakers", response_model=SpeakerMappingOut)
def put_speakers(mid: str, body: SpeakerMappingIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _get_meeting(db, mid, user)
    s = db.scalar(select(SpeakerMapping).where(SpeakerMapping.meeting_id == mid))
    if s:
        s.mappings = body.mappings
    else:
        s = SpeakerMapping(meeting_id=mid, mappings=body.mappings)
        db.add(s)
    audit(db, user, "upsert", "speaker_mapping", mid, request=request)
    db.commit()
    db.refresh(s)
    return s


@router.post("/meetings/{mid}/transcribe", response_model=TranscriptOut)
def transcribe_meeting(mid: str, request: Request, num_speakers: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _get_meeting(db, mid, user)
    if not m.recording or not m.recording.storage_key:
        raise HTTPException(404, "No recorded audio found for this meeting")
    settings = get_app_settings()
    audio_path = pathlib.Path(settings.storage_dir) / m.recording.storage_key
    if not audio_path.exists():
        raise HTTPException(404, "Audio file missing from storage")

    lang, segments = transcribe_with_sarvam(audio_path, m.duration_sec, settings, num_speakers=num_speakers)

    t = db.scalar(select(Transcript).where(Transcript.meeting_id == mid))
    if t:
        t.language = lang
        t.segments = segments
    else:
        t = Transcript(meeting_id=mid, language=lang, segments=segments)
        db.add(t)
    m.transcript_status = "Completed"
    _identify_and_validate_speakers(db, mid, audio_path, segments, user)
    audit(db, user, "transcribe", "transcript", mid, f"segments={len(segments)}", request=request)
    db.commit()
    db.refresh(t)
    return t


def _load_eligible_profiles(db: Session, user: User) -> list[dict]:
    q = select(VoiceProfile).where(VoiceProfile.consent.is_(True), VoiceProfile.status == "active")
    if user.role != "admin":
        q = q.where((VoiceProfile.owner_id == user.id) | (VoiceProfile.owner_id.is_(None)))
    profiles = db.scalars(q).all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "role": p.role,
            "samples": [s.embedding for s in p.samples if s.embedding],
        }
        for p in profiles
        if p.samples
    ]


def _identify_and_validate_speakers(db: Session, mid: str, audio_path: pathlib.Path, segments: list[dict], user: User) -> None:
    detected = []
    for seg in segments:
        spk = seg.get("speakerId") or seg.get("speaker")
        if spk and spk not in detected:
            detected.append(spk)
    if not detected:
        return

    profiles = _load_eligible_profiles(db, user)
    seg_embs = speaker_id.extract_segment_embeddings(audio_path, segments)
    spk_embs = speaker_id.aggregate_speaker_embeddings(segments, seg_embs) if seg_embs else {}

    mappings: dict[str, Any] = {}
    unknown_idx = 1
    for spk in detected:
        emb = spk_embs.get(spk)
        if emb and profiles:
            matched, score, ambiguous = speaker_id.match_speaker(emb, profiles)
            if matched and not ambiguous:
                mappings[spk] = {
                    "name": matched["name"],
                    "role": matched["role"],
                    "profileId": matched["id"],
                    "confidence": score,
                    "status": "matched",
                }
                continue
            mappings[spk] = {
                "name": f"Unknown Speaker {unknown_idx}",
                "role": "Other",
                "profileId": None,
                "confidence": score,
                "status": "ambiguous" if ambiguous else "unknown",
            }
        else:
            mappings[spk] = {
                "name": f"Unknown Speaker {unknown_idx}",
                "role": "Other",
                "profileId": None,
                "confidence": 0.0,
                "status": "unknown",
            }
        unknown_idx += 1

    hints = speaker_id.validate_segments(segments, seg_embs, profiles, mappings) if seg_embs and profiles else []
    if hints:
        mappings["_hints"] = hints

    row = db.scalar(select(SpeakerMapping).where(SpeakerMapping.meeting_id == mid))
    if row:
        row.mappings = mappings
    else:
        db.add(SpeakerMapping(meeting_id=mid, mappings=mappings))


def _profile_out(p: VoiceProfile) -> VoiceProfileOut:
    return VoiceProfileOut(
        id=p.id,
        name=p.name,
        role=p.role,
        consent=p.consent,
        status=p.status,
        sample_count=len(p.samples),
        samples=[
            VoiceSampleOut(
                id=s.id,
                profile_id=s.profile_id,
                duration_sec=s.duration_sec,
                source_meeting_id=s.source_meeting_id,
                created_at=s.created_at,
            )
            for s in p.samples
        ],
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


@router.get("/voice-profiles", response_model=list[VoiceProfileOut])
def list_voice_profiles(user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(VoiceProfile).order_by(VoiceProfile.created_at.desc())
    if user.role != "admin":
        q = q.where((VoiceProfile.owner_id == user.id) | (VoiceProfile.owner_id.is_(None)))
    return [_profile_out(p) for p in db.scalars(q).all()]


@router.post("/voice-profiles", response_model=VoiceProfileOut, status_code=201)
def create_voice_profile(
    request: Request,
    name: str = Form(...),
    role: str = Form("Other"),
    consent: bool = Form(False),
    file: UploadFile | None = File(None),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not consent:
        raise HTTPException(422, "Explicit consent is required before saving a voice profile")
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(422, "Profile name is required")

    pid = f"vp_{ids.next_value(db, 'voiceprofile')}"
    profile = VoiceProfile(
        id=pid,
        name=clean_name,
        role=role.strip() or "Other",
        consent=True,
        consent_recorded_at=datetime.now(timezone.utc),
        status="active",
        owner_id=user.id,
    )
    db.add(profile)
    db.flush()

    if file is not None:
        with tempfile.NamedTemporaryFile(suffix=pathlib.Path(file.filename or "sample.webm").suffix or ".webm", delete=False) as tmp:
            tmp.write(file.file.read())
            tmp_path = pathlib.Path(tmp.name)
        try:
            emb, dur = speaker_id.extract_embedding_from_file(tmp_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        if emb is None:
            raise HTTPException(422, "Audio sample is too short, silent, or ECAPA model is unavailable")
        db.add(VoiceSample(
            id=f"vs_{ids.next_value(db, 'voicesample')}",
            profile_id=pid,
            embedding=emb,
            duration_sec=dur,
        ))

    audit(db, user, "create", "voice_profile", pid, request=request)
    db.commit()
    db.refresh(profile)
    return _profile_out(profile)


@router.post("/voice-profiles/{pid}/samples", response_model=VoiceProfileOut, status_code=201)
def add_voice_sample(
    pid: str,
    request: Request,
    consent: bool = Form(False),
    file: UploadFile = File(...),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    p = db.get(VoiceProfile, pid)
    if not p:
        raise HTTPException(404, "Voice profile not found")
    if user.role != "admin" and p.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    if not (consent or p.consent):
        raise HTTPException(422, "Explicit consent is required")

    with tempfile.NamedTemporaryFile(suffix=pathlib.Path(file.filename or "sample.webm").suffix or ".webm", delete=False) as tmp:
        tmp.write(file.file.read())
        tmp_path = pathlib.Path(tmp.name)
    try:
        emb, dur = speaker_id.extract_embedding_from_file(tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    if emb is None:
        raise HTTPException(422, "Audio sample is too short, silent, or ECAPA model is unavailable")

    db.add(VoiceSample(
        id=f"vs_{ids.next_value(db, 'voicesample')}",
        profile_id=pid,
        embedding=emb,
        duration_sec=dur,
    ))
    audit(db, user, "add_sample", "voice_profile", pid, request=request)
    db.commit()
    db.refresh(p)
    return _profile_out(p)


@router.delete("/voice-profiles/{pid}", status_code=204)
def delete_voice_profile(pid: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = db.get(VoiceProfile, pid)
    if not p:
        raise HTTPException(404, "Voice profile not found")
    if user.role != "admin" and p.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    audit(db, user, "delete", "voice_profile", pid, request=request)
    db.delete(p)
    db.commit()


@router.post("/meetings/{mid}/speakers/{spk_id}/enroll", response_model=VoiceProfileOut, status_code=201)
def enroll_meeting_speaker(
    mid: str,
    spk_id: str,
    request: Request,
    name: str = Form(...),
    role: str = Form("Other"),
    consent: bool = Form(False),
    profile_id: str | None = Form(None),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not consent:
        raise HTTPException(422, "Explicit consent is required before saving a voice sample")
    m = _get_meeting(db, mid, user)
    if not m.recording or not m.recording.storage_key:
        raise HTTPException(404, "No recorded audio found for this meeting")
    tr = db.scalar(select(Transcript).where(Transcript.meeting_id == mid))
    if not tr or not tr.segments:
        raise HTTPException(422, "Transcript is required before enrolling a speaker")

    settings = get_app_settings()
    audio_path = pathlib.Path(settings.storage_dir) / m.recording.storage_key
    if not audio_path.exists():
        raise HTTPException(404, "Audio file missing from storage")

    spk_segs = [s for s in tr.segments if (s.get("speakerId") or s.get("speaker")) == spk_id]
    seg_embs = speaker_id.extract_segment_embeddings(audio_path, spk_segs)
    spk_embs = speaker_id.aggregate_speaker_embeddings(spk_segs, seg_embs) if seg_embs else {}
    emb = spk_embs.get(spk_id)
    if not emb:
        raise HTTPException(422, "Could not extract a usable voice sample for this speaker")

    dur = round(sum(max(0.0, float(s.get("end", 0)) - float(s.get("start", 0))) for s in spk_segs), 2)
    if profile_id:
        profile = db.get(VoiceProfile, profile_id)
        if not profile:
            raise HTTPException(404, "Voice profile not found")
        if user.role != "admin" and profile.owner_id not in (None, user.id):
            raise HTTPException(403, "Forbidden")
    else:
        pid = f"vp_{ids.next_value(db, 'voiceprofile')}"
        profile = VoiceProfile(
            id=pid,
            name=name.strip() or spk_id,
            role=role.strip() or "Other",
            consent=True,
            consent_recorded_at=datetime.now(timezone.utc),
            status="active",
            owner_id=user.id,
        )
        db.add(profile)
        db.flush()

    db.add(VoiceSample(
        id=f"vs_{ids.next_value(db, 'voicesample')}",
        profile_id=profile.id,
        embedding=emb,
        duration_sec=dur,
        source_meeting_id=mid,
    ))
    audit(db, user, "enroll_speaker", "voice_profile", profile.id, f"meeting={mid} speaker={spk_id}", request=request)
    db.commit()
    db.refresh(profile)
    return _profile_out(profile)


@router.get("/meetings/{mid}/ai-analysis", response_model=AIAnalysisOut)
def get_ai_analysis(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _get_meeting(db, mid, user)
    a = db.scalar(select(AIAnalysis).where(AIAnalysis.meeting_id == mid))
    if not a:
        raise HTTPException(404, "AI analysis not found")
    return a


def _run_analysis_job(mid: str, user_id: int) -> None:
    settings = get_app_settings()
    with SessionLocal() as db:
        m = db.get(Meeting, mid)
        tr = db.scalar(select(Transcript).where(Transcript.meeting_id == mid))
        if not m or not tr or not tr.segments:
            if m:
                m.analysis_status = "Failed"
                m.analysis_error = "No transcript segments available to analyze."
                db.commit()
            return
        sp = db.scalar(select(SpeakerMapping).where(SpeakerMapping.meeting_id == mid))
        prompt = build_analysis_prompt(tr.segments, sp.mappings if sp else {})
        provider = get_llm_provider(settings)

        last_err = ""
        parsed = None
        for _ in range(2):  # try once, retry once on malformed output
            try:
                raw = provider.analyze(prompt, ANALYSIS_SCHEMA)
                parsed = validate_and_ground_analysis(raw, tr.segments)
                break
            except LLMError as e:
                last_err = str(e)
                if "malformed" not in last_err.lower():
                    break

        if parsed is None:
            m.analysis_status = "Failed"
            m.analysis_error = last_err or "AI analysis failed."
            db.commit()
            return

        used_model = getattr(provider, "last_model", provider.model)
        now_ts = datetime.now(timezone.utc)
        a = db.scalar(select(AIAnalysis).where(AIAnalysis.meeting_id == mid))
        if a:
            a.data = parsed
            a.edited = False
            a.provider = provider.name
            a.model = used_model
            a.prompt_version = PROMPT_VERSION
            a.generated_at = now_ts
            a.source_transcript_updated_at = tr.updated_at
        else:
            db.add(AIAnalysis(
                meeting_id=mid,
                data=parsed,
                edited=False,
                provider=provider.name,
                model=used_model,
                prompt_version=PROMPT_VERSION,
                generated_at=now_ts,
                source_transcript_updated_at=tr.updated_at,
            ))
        m.analysis_status = "Completed"
        m.analysis_error = ""
        db.commit()


@router.post("/meetings/{mid}/analyze", status_code=202)
def analyze_meeting(mid: str, background_tasks: BackgroundTasks, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _get_meeting(db, mid, user)
    tr = db.scalar(select(Transcript).where(Transcript.meeting_id == mid))
    if not tr or not tr.segments:
        raise HTTPException(422, "Transcript is required before running AI analysis")
    m.analysis_status = "Processing"
    m.analysis_error = ""
    audit(db, user, "analyze", "ai_analysis", mid, request=request)
    db.commit()
    background_tasks.add_task(_run_analysis_job, mid, user.id)
    return {"meetingId": mid, "analysisStatus": "Processing"}


@router.get("/meetings/{mid}/analysis-status")
def get_analysis_status(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _get_meeting(db, mid, user)
    settings = get_app_settings()
    return {
        "meetingId": mid,
        "analysisStatus": m.analysis_status,
        "analysisError": m.analysis_error or "",
        "llmAllowRealData": settings.llm_allow_real_data,
    }


@router.post("/meetings/{mid}/suggest-case")
def suggest_case(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _get_meeting(db, mid, user)
    tr = db.scalar(select(Transcript).where(Transcript.meeting_id == mid))
    an = db.scalar(select(AIAnalysis).where(AIAnalysis.meeting_id == mid))
    summary = (an.data.get("overallSummary") or {}).get("text", "") if an and an.data else ""
    if not tr or not tr.segments:
        return {"clientName": "", "caseTitle": m.title, "caseType": "Civil – Property", "court": "", "summary": summary}

    settings = get_app_settings()
    schema = {
        "type": "OBJECT",
        "properties": {
            "clientName": {"type": "STRING"},
            "caseTitle": {"type": "STRING"},
            "caseType": {"type": "STRING"},
            "court": {"type": "STRING"},
            "summary": {"type": "STRING"},
        },
        "required": ["clientName", "caseTitle", "caseType", "court", "summary"],
    }
    text_block = "\n".join(f"{s.get('text', '')}" for s in tr.segments[:50])
    prompt = (
        "Based ONLY on this legal meeting transcript, suggest the client name, a short case title, "
        "case type, court (or empty if not mentioned), and a 2-sentence summary.\n\n"
        f"TRANSCRIPT:\n{text_block}"
    )
    try:
        return get_llm_provider(settings).analyze(prompt, schema)
    except LLMError:
        return {"clientName": "", "caseTitle": m.title, "caseType": "Civil – Property", "court": "", "summary": summary}


@router.put("/meetings/{mid}/ai-analysis", response_model=AIAnalysisOut)
def put_ai_analysis(mid: str, body: AIAnalysisIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _get_meeting(db, mid, user)
    a = db.scalar(select(AIAnalysis).where(AIAnalysis.meeting_id == mid))
    if a:
        a.data = body.data
        a.edited = body.edited
    else:
        a = AIAnalysis(meeting_id=mid, data=body.data, edited=body.edited)
        db.add(a)
    m.analysis_status = "Completed"
    audit(db, user, "upsert", "ai_analysis", mid, request=request)
    db.commit()
    db.refresh(a)
    return a


@router.get("/meetings/{mid}/notes", response_model=SmartNoteOut)
def get_notes(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _get_meeting(db, mid, user)
    n = db.scalar(select(SmartNote).where(SmartNote.meeting_id == mid))
    if not n:
        raise HTTPException(404, "Smart notes not found")
    return n


@router.put("/meetings/{mid}/notes", response_model=SmartNoteOut)
def put_notes(mid: str, body: SmartNoteIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _get_meeting(db, mid, user)
    n = db.scalar(select(SmartNote).where(SmartNote.meeting_id == mid))
    if n:
        if body.version is not None and body.version != n.version:
            raise HTTPException(409, "Note version conflict; please reload and try again")
        was_approved = n.status == "Approved"
        n.sections = body.sections
        n.status = "Pending Review"
        n.is_ai_draft = True
        n.version = (n.version or 1) + 1
        if was_approved:
            db.add(ApprovalHistory(
                meeting_id=mid,
                action="Edited",
                reviewer_id=user.id,
                reviewer_name=user.name,
                comment="Edited after approval; returned to Pending Review",
            ))
    else:
        n = SmartNote(
            meeting_id=mid,
            sections=body.sections,
            status="Pending Review",
            is_ai_draft=True,
            version=1,
        )
        db.add(n)
    audit(db, user, "upsert", "smart_note", mid, request=request)
    db.commit()
    db.refresh(n)
    return n


@router.post("/meetings/{mid}/approval", response_model=SmartNoteOut)
def approve_notes(mid: str, body: ApprovalActionIn, request: Request, user: User = Depends(require_roles("admin", "advocate")), db: Session = Depends(get_db)):
    _get_meeting(db, mid, user)
    if body.action not in ALLOWED_APPROVAL_ACTIONS:
        raise HTTPException(422, f"Invalid approval action '{body.action}'")
    if body.action == "Rejected" and not body.comment.strip():
        raise HTTPException(422, "A non-empty comment is required when rejecting notes")
    n = db.scalar(select(SmartNote).where(SmartNote.meeting_id == mid))
    if not n:
        raise HTTPException(404, "Smart notes not found")
    n.status = body.action
    n.version = (n.version or 1) + 1
    if body.action == "Approved":
        n.is_ai_draft = False
        n.approved_by = user.id
        n.approved_at = datetime.now(timezone.utc)
    else:
        n.is_ai_draft = True
    db.add(ApprovalHistory(
        meeting_id=mid,
        action=body.action,
        reviewer_id=user.id,
        reviewer_name=user.name,
        comment=body.comment.strip(),
    ))
    audit(db, user, f"approval_{body.action.lower()}", "smart_note", mid, body.comment, request=request)
    db.commit()
    db.refresh(n)
    return n


@router.get("/meetings/{mid}/approval-history", response_model=list[ApprovalHistoryOut])
def get_approval_history(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _get_meeting(db, mid, user)
    return db.scalars(select(ApprovalHistory).where(ApprovalHistory.meeting_id == mid).order_by(ApprovalHistory.id.desc())).all()


@router.get("/action-items", response_model=list[ActionItemOut])
def list_action_items(user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(ActionItem).order_by(ActionItem.created_at.desc())
    if user.role != "admin":
        q = q.where((ActionItem.owner_id == user.id) | (ActionItem.owner_id.is_(None)))
    return db.scalars(q).all()


@router.post("/action-items", response_model=ActionItemOut, status_code=201)
def create_action_item(body: ActionItemIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    aid = f"T{ids.next_value(db, 'taskid'):04d}"
    item = ActionItem(id=aid, owner_id=user.id, **body.model_dump())
    db.add(item)
    audit(db, user, "create", "action_item", aid, body.title, request=request)
    db.commit()
    db.refresh(item)
    return item


@router.patch("/action-items/{aid}", response_model=ActionItemOut)
def patch_action_item(aid: str, body: ActionItemPatch, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    item = db.get(ActionItem, aid)
    if not item:
        raise HTTPException(404, "Action item not found")
    if user.role != "admin" and item.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(item, k, v)
    audit(db, user, "update", "action_item", aid, request=request)
    db.commit()
    db.refresh(item)
    return item


@router.delete("/action-items/{aid}", status_code=204)
def delete_action_item(aid: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    item = db.get(ActionItem, aid)
    if not item:
        raise HTTPException(404, "Action item not found")
    if user.role != "admin" and item.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    db.delete(item)
    audit(db, user, "delete", "action_item", aid, request=request)
    db.commit()


@router.get("/settings", response_model=UserSettingsOut)
def get_settings(user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = db.scalar(select(UserSettings).where(UserSettings.user_id == user.id))
    if not s:
        s = UserSettings(user_id=user.id, data={})
        db.add(s)
        db.commit()
        db.refresh(s)
    return s


@router.put("/settings", response_model=UserSettingsOut)
def put_settings(body: UserSettingsIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = db.scalar(select(UserSettings).where(UserSettings.user_id == user.id))
    if s:
        s.data = body.data
    else:
        s = UserSettings(user_id=user.id, data=body.data)
        db.add(s)
    audit(db, user, "update", "user_settings", str(user.id), request=request)
    db.commit()
    db.refresh(s)
    return s


@router.post("/quick-record/process")
def quick_record_process(
    request: Request,
    file: UploadFile = File(...),
    consent: bool = Form(True),
    duration_sec: int = Form(0),
    title: str = Form("Quick Recording"),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    settings = get_app_settings()

    # 1. Ensure temporary Unassigned client/case for this user
    client = db.scalar(select(Client).where(Client.name == "Unassigned (Quick Record)", Client.owner_id == user.id))
    if not client:
        client = Client(id=ids.client_id(db), name="Unassigned (Quick Record)", email="", phone="", owner_id=user.id)
        db.add(client)
        db.flush()
    case = db.scalar(select(Case).where(Case.client_id == client.id, Case.title == "Quick Record – Pending Case"))
    if not case:
        case = Case(id=f"cs_{ids.next_value(db, 'caseid')}", number=ids.case_number(db), title="Quick Record – Pending Case", client_id=client.id, owner_id=user.id)
        db.add(case)
        db.flush()

    mid = ids.meeting_id(db)
    rid = f"REC-{ids.next_value(db, 'recid'):04d}"
    key, size, _ = get_storage().save(file.file, ".webm", settings.max_audio_mb * 1024 * 1024)
    audio_path = pathlib.Path(settings.storage_dir) / key

    m = Meeting(
        id=mid, title=title, client_id=client.id, case_id=case.id,
        duration_sec=duration_sec, consent=True, consent_recorded_at=datetime.now(timezone.utc),
        consent_recorded_by=user.id, created_by=user.id,
    )
    rec = Recording(id=rid, meeting_id=mid, title=title, duration_sec=duration_sec, mime_type=file.content_type or "audio/webm", size=size, storage_key=key)
    db.add_all([m, rec])
    db.flush()

    # 2. Sarvam STT + Diarization
    lang, segments = transcribe_with_sarvam(audio_path, duration_sec, settings)
    tr = Transcript(meeting_id=mid, language=lang, segments=segments)
    db.add(tr)
    m.transcript_status = "Completed"

    # 3. Gemini AI Analysis & Case Suggestion
    prompt = build_analysis_prompt(segments, {})
    provider = get_llm_provider(settings)
    analysis_data = validate_and_ground_analysis(provider.analyze(prompt, ANALYSIS_SCHEMA), segments)
    used_model = getattr(provider, "last_model", provider.model)
    now_ts = datetime.now(timezone.utc)
    db.add(AIAnalysis(
        meeting_id=mid, data=analysis_data, edited=False,
        provider=provider.name, model=used_model, prompt_version=PROMPT_VERSION,
        generated_at=now_ts, source_transcript_updated_at=now_ts,
    ))
    m.analysis_status = "Completed"

    suggest_schema = {
        "type": "OBJECT",
        "properties": {
            "clientName": {"type": "STRING"},
            "clientPhone": {"type": "STRING"},
            "clientEmail": {"type": "STRING"},
            "oppositeParty": {"type": "STRING"},
            "caseTitle": {"type": "STRING"},
            "caseCategory": {"type": "STRING"},
            "court": {"type": "STRING"},
            "caseDescription": {"type": "STRING"},
            "legalIssues": {"type": "STRING"},
            "summary": {"type": "STRING"},
        },
        "required": ["clientName", "clientPhone", "clientEmail", "oppositeParty", "caseTitle", "caseCategory", "court", "caseDescription", "legalIssues", "summary"],
    }
    text_block = "\n".join(f"[{s.get('speakerId')}] {s.get('text', '')}" for s in segments[:60])
    suggest_prompt = (
        "Extract legal case details from ONLY this transcript. "
        "Never invent missing information; write 'Not Provided' for any field not mentioned.\n\n"
        f"TRANSCRIPT:\n{text_block}"
    )
    try:
        suggested_case = provider.analyze(suggest_prompt, suggest_schema)
    except LLMError:
        summary = (analysis_data.get("overallSummary") or {}).get("text", "")
        suggested_case = {
            "clientName": "Not Provided",
            "clientPhone": "Not Provided",
            "clientEmail": "Not Provided",
            "oppositeParty": "Not Provided",
            "caseTitle": title,
            "caseCategory": "Civil – Property",
            "court": "Not Provided",
            "caseDescription": summary,
            "legalIssues": "Not Provided",
            "summary": summary,
        }

    audit(db, user, "quick_record_process", "meeting", mid, request=request)
    db.commit()
    return {
        "meetingId": mid,
        "recordingId": rid,
        "transcript": segments,
        "analysis": analysis_data,
        "suggestedCase": suggested_case,
    }


@router.post("/quick-record/{mid}/save")
def quick_record_save(mid: str, body: dict, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _get_meeting(db, mid, user)
    mode = body.get("mode") or "new"

    if mode == "existing":
        cid = body.get("caseId")
        case = db.get(Case, cid) if cid else None
        if not case:
            raise HTTPException(404, "Selected case not found")
        if user.role != "admin" and case.owner_id not in (None, user.id):
            raise HTTPException(403, "Forbidden")
        client = db.get(Client, case.client_id)
        m.client_id = case.client_id
        m.case_id = case.id
        m.title = (body.get("caseTitle") or m.title).strip()
    elif mode == "unassigned":
        client = db.get(Client, m.client_id)
        case = db.get(Case, m.case_id)
    else:
        client_name = (body.get("clientName") or "").strip()
        case_title = (body.get("caseTitle") or "").strip()
        if not client_name or client_name == "Not Provided" or not case_title:
            raise HTTPException(422, "Client name and Case title are required to create a new case")

        client = db.scalar(select(Client).where(Client.name == client_name, Client.owner_id == user.id))
        if not client:
            client = Client(
                id=ids.client_id(db),
                name=client_name,
                phone=(body.get("clientPhone") or "") if body.get("clientPhone") != "Not Provided" else "",
                email=(body.get("clientEmail") or "") if body.get("clientEmail") != "Not Provided" else "",
                owner_id=user.id,
            )
            db.add(client)
            db.flush()

        case = Case(
            id=f"cs_{ids.next_value(db, 'caseid')}",
            number=ids.case_number(db),
            title=case_title,
            client_id=client.id,
            advocate=user.name,
            type=body.get("caseCategory") or "Civil – Property",
            court=(body.get("court") or "") if body.get("court") != "Not Provided" else "",
            description=body.get("caseDescription") or body.get("summary") or "",
            owner_id=user.id,
        )
        db.add(case)
        db.flush()

        m.client_id = client.id
        m.case_id = case.id
        m.title = case.title

    sections = {
        "meetingInfo": f"Live Meeting: {m.title}",
        "clientInfo": f"{client.name if client else 'Unassigned'}",
        "caseSummary": body.get("summary") or "",
        "legalIssues": body.get("legalIssues") or "Not Provided",
        "oppositeParty": body.get("oppositeParty") or "Not Provided",
    }
    n = db.scalar(select(SmartNote).where(SmartNote.meeting_id == mid))
    if n:
        n.sections = sections
        n.status = "Pending Review"
        n.is_ai_draft = True
        n.version = (n.version or 1) + 1
    else:
        db.add(SmartNote(meeting_id=mid, sections=sections, status="Pending Review", is_ai_draft=True, version=1))

    audit(db, user, "quick_record_save", "case", case.id if case else mid, f"mode={mode};meeting={mid}", request=request)
    db.commit()
    return {"clientId": client.id if client else "", "caseId": case.id if case else "", "caseNumber": case.number if case else "", "meetingId": mid}
