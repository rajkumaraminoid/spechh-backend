from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Case, Client, Recording, User
from ..schemas import CaseIn, CaseOut
from ..security import audit, current_user, require_roles
from ..services import ids
from ..services.storage import get_storage

router = APIRouter(prefix="/cases", tags=["cases"])


def _get(db: Session, cid: str) -> Case:
    c = db.get(Case, cid)
    if not c:
        raise HTTPException(404, "Case not found")
    return c


def _check_client(db: Session, client_id: str):
    if not db.get(Client, client_id):
        raise HTTPException(422, "Selected client does not exist")


@router.get("", response_model=list[CaseOut])
def list_cases(client_id: str | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(Case).order_by(Case.created_at.desc())
    if user.role != "admin":
        q = q.where((Case.owner_id == user.id) | (Case.owner_id.is_(None)))
    if client_id:
        q = q.where(Case.client_id == client_id)
    return db.scalars(q).all()


@router.get("/{cid}", response_model=CaseOut)
def get_case(cid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    if user.role != "admin" and c.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    return c


@router.post("", response_model=CaseOut, status_code=201)
def create_case(body: CaseIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _check_client(db, body.client_id)
    c = Case(id=f"cs_{ids.next_value(db, 'caseid')}", number=ids.case_number(db), owner_id=user.id, **body.model_dump())
    db.add(c)
    audit(db, user, "create", "case", c.id, c.number, request)
    db.commit()
    return c


@router.put("/{cid}", response_model=CaseOut)
def update_case(cid: str, body: CaseIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    if user.role != "admin" and c.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    _check_client(db, body.client_id)
    if body.client_id != c.client_id and c.meetings:
        raise HTTPException(422, "A case with recorded meetings cannot be moved to a different client")
    for k, v in body.model_dump().items():
        setattr(c, k, v)
    audit(db, user, "update", "case", cid, c.number, request)
    db.commit()
    return c


@router.delete("/{cid}", status_code=204)
def delete_case(cid: str, request: Request, user: User = Depends(require_roles("admin", "advocate")), db: Session = Depends(get_db)):
    c = _get(db, cid)
    if user.role != "admin" and c.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    keys = [k for (k,) in db.execute(select(Recording.storage_key).where(Recording.storage_key.is_not(None), Recording.meeting.has(case_id=cid)))]
    audit(db, user, "delete", "case", cid, f"{c.number}; cascades meetings/recordings", request)
    db.delete(c)
    db.commit()
    store = get_storage()
    for k in keys:
        store.delete(k)
