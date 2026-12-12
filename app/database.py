from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str | None = None):
    url = url or get_settings().database_url

    # PostgreSQL configuration
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]

    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]

    # MySQL configuration
    elif url.startswith("mysql://"):
        url = "mysql+pymysql://" + url[len("mysql://"):]

    elif url.startswith("mysql+mysqldb://"):
        url = "mysql+pymysql://" + url[len("mysql+mysqldb://"):]

    # Database connection settings
    kwargs = (
        {"connect_args": {"check_same_thread": False}}
        if url.startswith("sqlite")
        else {"pool_pre_ping": True}
    )

    return create_engine(url, **kwargs)


engine = make_engine()

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    expire_on_commit=False
)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()