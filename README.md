# LexNote API (Phase 1)

FastAPI + PostgreSQL backend for the LexNote frontend. Phase 1 covers auth, clients, cases, meetings and
audio recordings. Transcription, diarization, AI notes, approvals and tasks are **not** implemented yet
(the frontend still simulates them locally).

## Run locally
Linux/macOS:
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000     # docs: http://localhost:8000/docs
```
Windows (PowerShell):
```powershell
python -m venv .venv; .venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
uvicorn app.main:app --reload --port 8000
```
The default `.env` uses SQLite (no database server needed). For PostgreSQL also run
`pip install -r requirements-postgres.txt`, switch `DATABASE_URL`, or use `docker compose up --build`. The first start creates tables and a bootstrap admin from `.env`.
Set `SEED_DEMO_DATA=true` (dev only) to load 5 sample clients and cases.

## Tests
`pip install -r requirements-dev.txt` then `pytest -q` (SQLite). Against PostgreSQL: `DATABASE_URL=postgresql+psycopg://... pytest -q`.

## Security model
- JWT bearer auth, bcrypt passwords, login throttling (5 failures / 15 min per email, in-memory).
- Roles: `admin` (everything, users, audit log), `advocate` (clients, cases, meetings, audio, deletes),
  `clerk` (create/edit records; cannot delete or play/download audio).
- Uploads are checked by magic bytes, size-limited (`MAX_AUDIO_MB`), hashed (SHA-256) and consent is mandatory.
- Every create/update/delete, login and audio playback is written to `audit_logs`.
- `ENVIRONMENT=prod` refuses to start with a weak `SECRET_KEY` and disables `/docs`.

## Not done yet (before real client data)
Alembic migrations (tables are created with `create_all`), refresh tokens / token revocation, password reset,
S3 storage backend, at-rest encryption of audio, Redis-backed rate limiting, HTTPS termination, backups,
pagination on list endpoints.
