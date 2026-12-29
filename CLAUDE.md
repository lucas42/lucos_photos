# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This System Is

A self-hosted personal photo library managing ~100,000 photos / ~500GB. Core features: authenticated web browsing, Android backup uploads, automatic face detection and recognition, manual face/person correction, and integration with an external contact list API.

Designed to evolve toward ML-driven automation (object detection, rule engine, profile photo selection) without requiring re-architecture.

## Documentation

- Architecture Decision Records: [`docs/adr/`](docs/adr/)
- Architectural reviews: [`docs/reviews/`](docs/reviews/)

## Current State & What's Next

**Built so far:**
- Full Docker Compose scaffold (api, worker, postgres, redis)
- `/_info` endpoint (standard lucos monitoring endpoint)
- Database schema with Alembic migrations (runs automatically on API startup)
- Basic web UI scaffold (landing page + app icon)
- Authentication via lucos_aithne for the web UI

**Next up:**
- Worker job queue implementation (library not yet chosen — discuss trade-offs when implementing)
  - Worker should consume jobs from Redis, pick up files from `/data/uploads/`, move originals to `/data/photos/originals/`, and update processing status

## Commands

```bash
# Run unit tests (no Docker required — uses SQLite in-memory)
cd api && pytest

# Build and start all containers
docker compose up --build

# Start without rebuilding
docker compose up

# Run a one-off command in the api container
docker compose run --rm api <command>

# Run a one-off command in the worker container
docker compose run --rm worker <command>

# Apply migrations manually (also runs automatically on api startup)
docker compose run --rm api alembic upgrade head
```

**Generating a new migration** — because `alembic/versions/` isn't volume-mounted, files generated inside the container are lost when it exits. Use this pattern to copy the file out:

```bash
# After updating models in shared/lucos_photos_common/models.py:
docker compose build api
ID=$(docker compose run -d api alembic revision --autogenerate -m "description")
docker wait "$ID"
docker cp "$ID:/app/alembic/versions/." api/alembic/versions/
docker rm "$ID"
# Review the generated file before committing
```

To refresh the `.env` file from lucos_creds (the `localcreds` alias is not available to Claude):
```bash
scp -P 2202 "creds.l42.eu:${PWD##*/}/development/.env" .
```

## Diagnosing a Stalled Process

py-spy and gdb aren't available, so `faulthandler` (registered for `SIGUSR1` in both `worker/app/main.py` and `api/app/main.py`) is the way to see what a stalled process is doing. It dumps every thread's stack to stderr without stopping the process.

```bash
docker kill -s USR1 lucos_photos_worker   # or lucos_photos_api
docker logs --tail 200 lucos_photos_worker
```

`docker kill -s` signals PID 1 only. The worker also has child processes: the RQ scheduler, and a separate work-horse process forked per job, so if the stall is inside a job, signal the work horse instead. Their command lines look identical, so list the pids, then signal them one at a time (simultaneous dumps interleave); the work horse's dump contains `main_work_horse`:

```bash
docker exec lucos_photos_worker python -c "import os;[print(p) for p in os.listdir('/proc') if p.isdigit()]"
docker exec lucos_photos_worker python -c "import os,signal;os.kill(<pid>, signal.SIGUSR1)"
```

## Repository Layout

```
api/                        FastAPI application
  app/main.py               Entry point — /_info and UI routes
  app/static/               Static assets for the web UI (index.html, icon.png)
  alembic.ini               Alembic config
  alembic/
    env.py                  Imports models to register with Base.metadata
    versions/               Migration files
  entrypoint.sh             Runs alembic upgrade head then starts uvicorn
  Dockerfile                Build context is repo root (to access shared/)
  requirements.txt
worker/                     Background job processor
  app/main.py               Entry point (job queue consumer — not yet implemented)
  Dockerfile                Build context is repo root (to access shared/)
  requirements.txt
shared/                     Python package installed into both api and worker
  lucos_photos_common/
    database.py             SQLAlchemy Base, engine, SessionLocal; constructs
                            DATABASE_URL from POSTGRES_USER + POSTGRES_PASSWORD
    models.py               SQLAlchemy ORM models for all tables
docker-compose.yml
.env.example
```

## Container Architecture

Four Docker Compose containers:

| Container | Tech | Role |
|-----------|------|------|
| **api** | Python 3, FastAPI, SQLAlchemy, Alembic, Pydantic | HTTP server + orchestration only |
| **worker** | Python 3, InsightFace, OpenCV, Pillow, YOLO (future) | Background ML processing |
| **postgres** | PostgreSQL + pgvector | Relational metadata, face embeddings + similarity search |
| **redis** | Redis | Internal job queue only |

## Strict Boundaries

**API must NOT:** run face detection, perform image compression, or do any heavy ML work. It is HTTP + orchestration only.

**Worker must NOT:** handle HTTP requests.

**Redis:** internal task queue only (`process_photo`, `reprocess_photo`). Not used as a cross-system event bus, audit log, or for long-term persistence.


**Storage volume** (`/data/photos/`) is mounted read-write into worker, read-only into API. Layout:
- `/data/photos/originals/` — immutable; written by worker after upload
- `/data/photos/derivatives/` — generated by worker only

**Uploads staging volume** (`/data/uploads/`) is mounted read-write into both API and worker. The API writes uploaded files here (named `{sha256_hash}.{ext}`); the worker moves them into `/data/photos/originals/` during processing.

## Data Model (PostgreSQL)

All tables use UUID primary keys. Models are in `shared/lucos_photos_common/models.py`.

| Table | Key columns | Notes |
|---|---|---|
| `photo` | `id`, `file_extension`, `taken_at`, `uploaded_at`, `width`, `height` | `width`/`height` nullable until processed |
| `processing_status` | `photo_id` (PK/FK), `state`, `updated_at`, `error_message` | States: `pending`, `processing`, `complete`, `failed` |
| `person` | `id`, `contact_id`, `display_name`, `created_at` | `contact_id` links to lucos_contacts; nullable |
| `face` | `id`, `photo_id`, `person_id`, `person_confirmed`, `bbox_x/y/width/height`, `created_at` | bounding box in normalised coords (0.0–1.0); `person_confirmed` distinguishes ML guess from human-verified |
| `face_embedding` | `face_id` (PK/FK, cascade), `embedding` | 512-dimension pgvector vector with the HNSW index; one row per face that has one. Separate from `face` so person changes don't rewrite the vector index |
| `photo_person` | `photo_id`, `person_id` | A **view** over `face` (distinct photo/person pairs with a person assigned), so it cannot disagree with face assignments; read-only. Direct non-face links would need their own table UNIONed in |

## Environment Variables

Sensitive and environment-varying variables come from lucos_creds (see `.env.example`). Non-sensitive constants are hardcoded in `docker-compose.yml` directly.

| Variable | Source | Notes |
|---|---|---|
| `PORT`, `APP_ORIGIN`, `ENVIRONMENT`, `SYSTEM` | lucos_creds | Standard lucos vars, always present |
| `POSTGRES_PASSWORD` | lucos_creds | |
| `LOGANNE_ENDPOINT` | lucos_creds | Named this way for cross-project consistency |
| `LUCOS_CONTACTS_ORIGIN` | lucos_creds | |
| `CLIENT_KEYS` | lucos_creds | Semicolon-separated `$system:$environment=$key` pairs; used by `POST /photos` and any future authenticated endpoints. A key with scopes (`$key|scope,scope`) only opens routes asking for one of them: `photos:depictions:read` opens `GET /people/profile-pictures` |
| `POSTGRES_USER` | docker-compose (hardcoded) | Always `photos` |
| `POSTGRES_DB` | docker-compose (hardcoded) | Always `photos` |
| `DATABASE_URL` | constructed in code | Built via `URL.create()` in `shared/lucos_photos_common/database.py` from `POSTGRES_USER`, `POSTGRES_PASSWORD`, and hardcoded host/port/db |
| `REDIS_URL` | docker-compose (hardcoded) | Always `redis://redis:6379` |

## External Service Integrations

The API and worker integrate with existing lucos services. Exact interfaces to be documented here as each is implemented.

- **lucos_aithne** — handles web UI authentication; domain is always `aithne.l42.eu`
- **lucos_loganne** — receives external domain events (`photoProcessed`, `personTagged`, `profilePhotoUpdated`); env var is `LOGANNE_ENDPOINT`. The worker calls Loganne directly after photo processing completes.
- **lucos_contacts** — provides the contact list used for person identification/linking; env var is `LUCOS_CONTACTS_ORIGIN`

## Event Strategy

Two separate event concepts — do not conflate them:

1. **Internal jobs (Redis):** operational tasks like `process_photo(photo_id)`. Never emitted externally.
2. **External domain events:** high-level events emitted to **lucos_loganne**. Never emit low-level operational events externally. The worker emits `photoProcessed` directly to Loganne after processing completes; the API need not be involved in this notification path.

## Architectural Principles

- All processing must be idempotent.
- The API/worker separation must be preserved even as the system grows. The worker may later split into ingestion + automation workers, but should not merge with the API.
- The architecture must accommodate adding object detection, a rule engine, and horizontal worker scaling without structural redesign.

## Data Migration Policy

When a new feature populates a column that previously had no value (i.e. existing rows could be `NULL`), an Alembic data migration must be included alongside the schema migration to backfill existing rows. This prevents a situation where new code works correctly for new data but silently leaves old data in a broken state.

Example: if a new column `display_name` is added and populated for new inserts, a migration should also `UPDATE` existing rows to populate it from the canonical source.

## Known Issues / TODOs

- **Redis data volume not explicitly declared** — the global CLAUDE.md requires all volumes to be declared explicitly in `docker-compose.yml` and registered in `lucos_configy/config/volumes.yaml`. Redis currently has no named volume mount, meaning its data volume is anonymous and won't be tracked by `lucos_backups`. This needs fixing before production data matters.
