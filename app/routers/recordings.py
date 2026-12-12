import json
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..models import Case, Client, Meeting, Recording, User, now
from ..schemas import MeetingMeta, MeetingOut, RecordingCreated, RecordingOut
from ..security import audit, current_user, require_roles
from ..services import ids
from ..services.storage import StorageTooLarge, get_storage

router = APIRouter(prefix="/recordings", tags=["recordings"])


def sniff(head: bytes) -> tuple[str, str] | None:
    """Identify the audio container from magic bytes; never trust the client's filename/content-type alone."""
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm", ".webm"
    if head[:4] == b"OggS":
        return "audio/ogg", ".ogg"
    if head[4:8] == b"ftyp":
        return "audio/mp4", ".m4a"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav", ".wav"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "audio/mpeg", ".mp3"
    return None


def _rec(db: Session, rid: str, user: User | None = None) -> Recording:
    r = db.get(Recording, rid)
    if not r:
        raise HTTPException(404, "Recording not found")
    if user and user.role != "admin" and r.meeting:
        case = db.get(Case, r.meeting.case_id)
        client = db.get(Client, r.meeting.client_id)
        if (case and case.owner_id not in (None, user.id)) or (client and client.owner_id not in (None, user.id)):
            raise HTTPException(403, "Forbidden")
    return r


@router.get("", response_model=list[RecordingOut])
def list_recordings(user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(Recording).order_by(Recording.created_at.desc())
    if user.role != "admin":
        q = q.join(Meeting, Recording.meeting_id == Meeting.id).join(Case, Meeting.case_id == Case.id).where((Case.owner_id == user.id) | (Case.owner_id.is_(None)))
    return db.scalars(q).all()


@router.post("", response_model=RecordingCreated, status_code=201)
def create_recording(
    request: Request,
    meta: str = Form(..., description="JSON: MeetingMeta"),
    file: UploadFile = File(...),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Creates the meeting and stores its audio in one step (what the Recording Studio's Save does)."""
    try:
        m = MeetingMeta.model_validate(json.loads(meta))
    except (ValueError, ValidationError) as e:
        raise HTTPException(422, f"Invalid meeting data: {e}")
    if m.consent is not True:
        raise HTTPException(422, "Recording consent is required")
    if not m.client_id or not m.case_id:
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
        m.client_id, m.case_id = client.id, case.id
    else:
        client, case = db.get(Client, m.client_id), db.get(Case, m.case_id)
        if not client or not case:
            raise HTTPException(422, "Client or case does not exist")
    if case.client_id != client.id:
        raise HTTPException(422, "The selected case does not belong to this client")

    head = file.file.read(16)
    file.file.seek(0)
    kind = sniff(head)
    if not kind:
        raise HTTPException(415, "Unsupported or corrupt audio file (expected webm, ogg, mp4/m4a, wav or mp3)")
    base_mime, suffix = kind
    claimed = (file.content_type or "").strip()
    mime = claimed if claimed.split(";")[0].lower() == base_mime and re.fullmatch(r"[a-z0-9/.+;=, -]{1,80}", claimed, re.I) else base_mime

    settings = get_settings()
    store = get_storage()
    try:
        key, size, digest = store.save(file.file, suffix, settings.max_audio_mb * 1024 * 1024)
    except StorageTooLarge:
        raise HTTPException(413, f"Audio file exceeds the {settings.max_audio_mb} MB limit")
    if size == 0:
        store.delete(key)
        raise HTTPException(422, "The audio file is empty")

    try:
        meeting = Meeting(
            id=ids.meeting_id(db), title=m.title.strip(), client_id=client.id, case_id=case.id, type=m.type,
            date=m.date or now(), duration_sec=m.duration_sec, participants=[p.model_dump() for p in m.participants],
            consent=m.consent, consent_recorded_at=now(), consent_recorded_by=user.id, created_by=user.id,
        )
        db.add(meeting)
        db.flush()
        rec = Recording(id=f"rec_{meeting.id.split('-')[1]}", meeting_id=meeting.id, title=meeting.title, duration_sec=m.duration_sec,
                        mime_type=mime, size=size, storage_key=key, sha256=digest)
        db.add(rec)
        audit(db, user, "create", "recording", rec.id, f"meeting={meeting.id} size={size} sha256={digest[:12]}", request)
        db.commit()
    except BaseException:
        db.rollback()
        store.delete(key)  # do not leave an orphaned file if the DB write failed
        raise
    db.refresh(meeting)
    return RecordingCreated(meeting=MeetingOut.model_validate(meeting), recording=RecordingOut.model_validate(rec))


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    mt = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not mt or (mt.group(1) == "" and mt.group(2) == ""):
        return None
    if mt.group(1) == "":  # suffix range: last N bytes
        n = int(mt.group(2))
        return (max(0, size - n), size - 1) if n > 0 else None
    start = int(mt.group(1))
    end = int(mt.group(2)) if mt.group(2) else size - 1
    end = min(end, size - 1)
    return (start, end) if start <= end and start < size else None


@router.get("/{rid}/audio")
def stream_audio(rid: str, request: Request, user: User = Depends(require_roles("admin", "advocate")), db: Session = Depends(get_db)):
    r = _rec(db, rid, user)
    if not r.storage_key:
        raise HTTPException(404, "No audio stored for this recording")
    store = get_storage()
    try:
        size = store.size(r.storage_key)
    except FileNotFoundError:
        raise HTTPException(404, "Audio file is missing from storage")
    if not request.headers.get("range"):  # log the access once per playback, not per range request
        audit(db, user, "audio_access", "recording", rid, request=request)
        db.commit()
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    rng = request.headers.get("range")
    if rng:
        parsed = _parse_range(rng, size)
        if not parsed:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
        start, end = parsed
        headers.update({"Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(end - start + 1)})
        return StreamingResponse(store.open_range(r.storage_key, start, end), status_code=206, media_type=r.mime_type, headers=headers)
    headers["Content-Length"] = str(size)
    return StreamingResponse(store.open_range(r.storage_key, 0, size - 1), media_type=r.mime_type, headers=headers)


@router.delete("/{rid}", status_code=204)
def delete_recording(rid: str, request: Request, user: User = Depends(require_roles("admin", "advocate")), db: Session = Depends(get_db)):
    r = _rec(db, rid, user)
    key = r.storage_key
    audit(db, user, "delete", "recording", rid, f"meeting={r.meeting_id}", request)
    db.delete(r)
    db.commit()
    if key:
        get_storage().delete(key)
