from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..models import Counter


START = {"client": 1000, "meeting": 3000}


def next_value(db: Session, name: str) -> int:
    """Atomically increment and return a named counter."""

    dialect = db.get_bind().dialect.name
    initial_value = START.get(name, 0) + 1
    counter = Counter.__table__

    # MySQL / Railway MySQL
    if dialect in ("mysql", "mariadb"):

        stmt = mysql_insert(counter).values(
            name=name,
            value=initial_value
        )

        stmt = stmt.on_duplicate_key_update(
            value=counter.c.value + 1
        )

        db.execute(stmt)

        return db.execute(
            select(counter.c.value)
            .where(counter.c.name == name)
            .with_for_update()
        ).scalar_one()

    # PostgreSQL
    elif dialect == "postgresql":

        stmt = pg_insert(counter).values(
            name=name,
            value=initial_value
        )

    # SQLite
    elif dialect == "sqlite":

        stmt = sqlite_insert(counter).values(
            name=name,
            value=initial_value
        )

    else:
        raise RuntimeError(
            f"Unsupported database dialect: {dialect}"
        )

    stmt = stmt.on_conflict_do_update(
        index_elements=[counter.c.name],
        set_={"value": counter.c.value + 1}
    ).returning(counter.c.value)

    return db.execute(stmt).scalar_one()


def client_id(db: Session) -> str:
    return f"CL-{next_value(db, 'client')}"


def meeting_id(db: Session) -> str:
    return f"MT-{next_value(db, 'meeting')}"


def case_number(db: Session) -> str:
    year = datetime.now().year
    return f"CS-{year}-{next_value(db, f'case-{year}'):04d}"