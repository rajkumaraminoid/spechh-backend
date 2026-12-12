import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import get_settings
from .database import Base, SessionLocal, engine
from .routers import audit, auth, cases, clients, meetings, phase_a, recordings
from .seed import bootstrap

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    if s.environment == "prod" and (s.secret_key == "change-me" or len(s.secret_key) < 32):
        raise RuntimeError("SECRET_KEY must be a random string of at least 32 characters when ENVIRONMENT=prod")
    # Dev convenience. For production use Alembic migrations instead of create_all.
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        for tbl in ("clients", "cases"):
            cols = [r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({tbl})")] if engine.dialect.name == "sqlite" else []
            if cols and "owner_id" not in cols:
                conn.exec_driver_sql(f"ALTER TABLE {tbl} ADD COLUMN owner_id INTEGER REFERENCES users(id)")
        if engine.dialect.name == "sqlite":
            sn_cols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(smart_notes)")]
            if sn_cols and "version" not in sn_cols:
                conn.exec_driver_sql("ALTER TABLE smart_notes ADD COLUMN version INTEGER DEFAULT 1")
            for tbl, col_defs in [
                ("meetings", [("transcript_reviewed_at", "DATETIME"), ("transcript_reviewed_by", "INTEGER REFERENCES users(id)"), ("analysis_error", "TEXT DEFAULT ''")]),
                ("ai_analyses", [("provider", "VARCHAR(40) DEFAULT ''"), ("model", "VARCHAR(80) DEFAULT ''"), ("prompt_version", "VARCHAR(40) DEFAULT ''"), ("generated_at", "DATETIME"), ("source_transcript_updated_at", "DATETIME")]),
                ("smart_notes", [("provider", "VARCHAR(40) DEFAULT ''"), ("model", "VARCHAR(80) DEFAULT ''"), ("prompt_version", "VARCHAR(40) DEFAULT ''"), ("generated_at", "DATETIME"), ("source_transcript_updated_at", "DATETIME")]),
            ]:
                existing = [r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({tbl})")]
                for col, ctype in col_defs:
                    if existing and col not in existing:
                        conn.exec_driver_sql(f"ALTER TABLE {tbl} ADD COLUMN {col} {ctype}")
    with SessionLocal() as db:
        bootstrap(db)
    yield


app = FastAPI(title="LexNote API", version="0.1.0", lifespan=lifespan,
              docs_url=None if get_settings().environment == "prod" else "/docs",
              redoc_url=None, openapi_url=None if get_settings().environment == "prod" else "/openapi.json")

app.add_middleware(
    CORSMiddleware, allow_origins=get_settings().cors_list, allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"], allow_headers=["Authorization", "Content-Type", "Range"],
    expose_headers=["Content-Range", "Accept-Ranges", "Content-Length"],
)

for r in (auth.router, clients.router, cases.router, meetings.router, recordings.router, audit.router, phase_a.router):
    app.include_router(r, prefix="/api/v1")


@app.get("/health", tags=["ops"])
def health():
    return {"status": "ok"}
