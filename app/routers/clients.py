from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Client, Recording, User
from ..schemas import ClientIn, ClientOut
from ..security import audit, current_user, require_roles
from ..services import ids
from ..services.storage import get_storage

router = APIRouter(prefix="/clients", tags=["clients"])


def _get(db: Session, cid: str) -> Client:
    c = db.get(Client, cid)
    if not c:
        raise HTTPException(404, "Client not found")
    return c


@router.get("", response_model=list[ClientOut])
def list_clients(user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(Client).order_by(Client.created_at.desc())
    if user.role != "admin":
        q = q.where((Client.owner_id == user.id) | (Client.owner_id.is_(None)))
    return db.scalars(q).all()


@router.get("/{cid}", response_model=ClientOut)
def get_client(cid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    if user.role != "admin" and c.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    return c


@router.post("", response_model=ClientOut, status_code=201)
def create_client(body: ClientIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = Client(id=ids.client_id(db), owner_id=user.id, **body.model_dump())
    db.add(c)
    audit(db, user, "create", "client", c.id, c.name, request)
    db.commit()
    return c


@router.put("/{cid}", response_model=ClientOut)
def update_client(cid: str, body: ClientIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    if user.role != "admin" and c.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    for k, v in body.model_dump().items():
        setattr(c, k, v)
    audit(db, user, "update", "client", cid, c.name, request)
    db.commit()
    return c


@router.delete("/{cid}", status_code=204)
def delete_client(cid: str, request: Request, user: User = Depends(require_roles("admin", "advocate")), db: Session = Depends(get_db)):
    c = _get(db, cid)
    if user.role != "admin" and c.owner_id not in (None, user.id):
        raise HTTPException(403, "Forbidden")
    keys = [k for (k,) in db.execute(select(Recording.storage_key).join(Recording.meeting).where(Recording.storage_key.is_not(None), Recording.meeting.has(client_id=cid)))]
    audit(db, user, "delete", "client", cid, f"{c.name}; cascades cases/meetings/recordings", request)
    db.delete(c)
    db.commit()
    store = get_storage()
    for k in keys:  # remove files only after the DB commit succeeded
        store.delete(k)
