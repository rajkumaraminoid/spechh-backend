import time
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from .config import get_settings
from .database import get_db
from .models import AuditLog, User

bearer = HTTPBearer(auto_error=False)
ALGO = "HS256"


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt(rounds=12)).decode()


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode()[:72], hashed.encode())
    except ValueError:
        return False


def create_token(user: User) -> str:
    s = get_settings()
    exp = datetime.now(timezone.utc) + timedelta(minutes=s.access_token_minutes)
    return jwt.encode({"sub": str(user.id), "role": user.role, "exp": exp}, s.secret_key, algorithm=ALGO)


def current_user(creds: HTTPAuthorizationCredentials | None = Depends(bearer), db: Session = Depends(get_db)) -> User:
    err = HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    if not creds:
        raise err
    try:
        payload = jwt.decode(creds.credentials, get_settings().secret_key, algorithms=[ALGO])
        user = db.get(User, int(payload["sub"]))
    except (jwt.PyJWTError, KeyError, ValueError):
        raise err
    if not user or not user.is_active:
        raise err
    return user


def require_roles(*roles: str):
    def dep(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have permission to perform this action")
        return user
    return dep


def audit(db: Session, user: User | None, action: str, entity: str, entity_id: str = "", detail: str = "", request: Request | None = None, email: str = ""):
    db.add(AuditLog(user_id=user.id if user else None, user_email=user.email if user else email, action=action, entity=entity,
                    entity_id=str(entity_id), detail=detail[:2000], ip=(request.client.host if request and request.client else "")))


# --- simple in-memory login throttle (per email). Use Redis when running multiple workers. ---
_fails: dict[str, list[float]] = {}
MAX_FAILS, WINDOW = 5, 15 * 60


def login_blocked(email: str) -> bool:
    now = time.time()
    _fails[email] = [t for t in _fails.get(email, []) if now - t < WINDOW]
    return len(_fails[email]) >= MAX_FAILS


def login_failed(email: str):
    _fails.setdefault(email, []).append(time.time())


def login_ok(email: str):
    _fails.pop(email, None)
