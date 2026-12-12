from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..models import Counter

START = {"client": 1000, "meeting": 3000}


def next_value(db: Session, name: str) -> int:
    """Atomically increment and return a named counter (row lock on Postgres, serialized write on SQLite)."""
    res = db.execute(update(Counter).where(Counter.name == name).values(value=Counter.value + 1).returning(Counter.value)).first()
    if res is None:
        db.add(Counter(name=name, value=START.get(name, 0) + 1))
        try:
            db.flush()
        except Exception:  # another request created it first
            db.rollback()
            return next_value(db, name)
        return START.get(name, 0) + 1
    return res[0]


def client_id(db: Session) -> str:
    return f"CL-{next_value(db, 'client')}"


def meeting_id(db: Session) -> str:
    return f"MT-{next_value(db, 'meeting')}"


def case_number(db: Session) -> str:
    year = datetime.now().year
    return f"CS-{year}-{next_value(db, f'case-{year}'):04d}"
