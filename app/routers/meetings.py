from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..database import get_db
from ..models import Case, Client, Meeting, User
from ..schemas import MeetingOut, MeetingPatch
from ..security import audit, current_user, require_roles
from ..services.storage import get_storage

router = APIRouter(prefix="/meetings", tags=["meetings"])


def _get(db: Session, mid: str, user: User | None = None) -> Meeting:
    m = db.get(Meeting, mid)
    if not m:
        raise HTTPException(404, "Meeting not found")
    if user and user.role != "admin":
        case = db.get(Case, m.case_id)
        client = db.get(Client, m.client_id)
        if (case and case.owner_id not in (None, user.id)) or (client and client.owner_id not in (None, user.id)):
            raise HTTPException(403, "Forbidden")
    return m


@router.get("", response_model=list[MeetingOut])
def list_meetings(client_id: str | None = None, case_id: str | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(Meeting).options(selectinload(Meeting.recording)).order_by(Meeting.date.desc())
    if user.role != "admin":
        q = q.join(Case, Meeting.case_id == Case.id).where((Case.owner_id == user.id) | (Case.owner_id.is_(None)))
    if client_id:
        q = q.where(Meeting.client_id == client_id)
    if case_id:
        q = q.where(Meeting.case_id == case_id)
    return db.scalars(q).all()


@router.get("/{mid}", response_model=MeetingOut)
def get_meeting(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _get(db, mid, user)


@router.patch("/{mid}", response_model=MeetingOut)
def patch_meeting(mid: str, body: MeetingPatch, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _get(db, mid, user)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    for k, v in changes.items():
        setattr(m, k, v)
    audit(db, user, "update", "meeting", mid, ",".join(changes), request)
    db.commit()
    return m


@router.delete("/{mid}", status_code=204)
def delete_meeting(mid: str, request: Request, user: User = Depends(require_roles("admin", "advocate")), db: Session = Depends(get_db)):
    m = _get(db, mid, user)
    key = m.recording.storage_key if m.recording else None
    audit(db, user, "delete", "meeting", mid, m.title, request)
    db.delete(m)
    db.commit()
    if key:
        get_storage().delete(key)
