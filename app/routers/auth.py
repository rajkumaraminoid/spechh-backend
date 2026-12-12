from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import User
from ..schemas import LoginIn, PasswordChange, TokenOut, UserCreate, UserOut
from ..security import audit, create_token, current_user, hash_password, login_blocked, login_failed, login_ok, require_roles, verify_password

router = APIRouter(tags=["auth"])
_DUMMY = hash_password("dummy-password-for-timing")


@router.post("/auth/login", response_model=TokenOut)
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if login_blocked(email):
        raise HTTPException(429, "Too many failed attempts. Try again in 15 minutes.")
    user = db.scalar(select(User).where(User.email == email))
    ok = verify_password(body.password, user.password_hash if user else _DUMMY)  # constant-ish time
    if not user or not ok or not user.is_active:
        login_failed(email)
        audit(db, None, "login_failed", "user", email, request=request, email=email)
        db.commit()
        raise HTTPException(401, "Incorrect email or password")
    login_ok(email)
    audit(db, user, "login", "user", user.id, request=request)
    db.commit()
    return TokenOut(access_token=create_token(user), user=UserOut.model_validate(user))


@router.get("/auth/me", response_model=UserOut)
def me(user: User = Depends(current_user)):
    return user


@router.post("/auth/logout", status_code=204)
def logout(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    # Stateless JWT: the client discards the token. Server records the event.
    audit(db, user, "logout", "user", user.id, request=request)
    db.commit()


@router.post("/auth/change-password", status_code=204)
def change_password(body: PasswordChange, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(400, "Current password is incorrect")
    user.password_hash = hash_password(body.new_password)
    audit(db, user, "password_change", "user", user.id, request=request)
    db.commit()


@router.get("/users", response_model=list[UserOut])
def list_users(_: User = Depends(require_roles("admin")), db: Session = Depends(get_db)):
    return db.scalars(select(User).order_by(User.id)).all()


@router.post("/users", response_model=UserOut, status_code=201)
def create_user(body: UserCreate, request: Request, admin: User = Depends(require_roles("admin")), db: Session = Depends(get_db)):
    email = body.email.lower()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "A user with this email already exists")
    u = User(email=email, name=body.name, role=body.role, title=body.title, password_hash=hash_password(body.password))
    db.add(u)
    db.flush()
    audit(db, admin, "create", "user", u.id, f"role={u.role}", request)
    db.commit()
    return u
