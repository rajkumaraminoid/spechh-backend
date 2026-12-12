from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import AuditLog, User
from ..schemas import AuditOut
from ..security import require_roles

router = APIRouter(tags=["audit"])


@router.get("/audit-logs", response_model=list[AuditOut])
def audit_logs(limit: int = Query(200, ge=1, le=1000), _: User = Depends(require_roles("admin")), db: Session = Depends(get_db)):
    return db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)).all()
