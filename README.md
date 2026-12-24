# Building Intelligence

[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](backend/pyproject.toml)
[![Runs with Docker Compose](https://img.shields.io/badge/docker--compose-ready-2496ED?logo=docker&logoColor=white)](#docker)

**Open-source AI assistant for building inspection data.**

Building Intelligence turns heterogeneous building data (inspection reports in PDF, IFC/BIM models, and open cadastral data) into structured, sourced answers. It runs on PostgreSQL + pgvector, open-source multilingual embeddings, and a pluggable LLM (Mistral by default, Claude supported). Inspectors and asset managers ask questions in natural language and get grounded responses with traceable citations.

![Chat interface](docs/assets/chat_board.png)

---

## Why

A building inspector typically receives, for each site, a PDF report from a previous visit, an IFC model from the architect, and cadastral context tied to the address. Answering a client question such as *"Is the 2nd-floor slab at risk?"* means manually cross-referencing those documents, which takes 20–40 minutes per question.

Building Intelligence gives a single chat interface over all of those sources. Files are uploaded once, the project address is enriched automatically, and answers come back in seconds with their sources.

## Features

- **Multi-source ingestion**: native and scanned PDFs (OCR fallback), IFC/BIM models, and Luxembourg Geoportail cadastral data.
- **Agentic RAG**: a LangGraph tool-calling agent picks between vector search, SQL queries and carbon summaries, and can combine them in a single answer.
- **Multilingual retrieval**: `BAAI/bge-m3` embeddings match questions and documents across French, German and English.
- **Pluggable LLM**: Mistral or Anthropic Claude, selected through configuration.
- **Sourced answers**: every response lists the chunks and documents it relies on.
- **Cadastre view**: parcel reference, surface, polygon and KML export per project.
- **Embodied carbon (CSRD)**: A1–A3 estimate per IFC element from model quantities × emission factors from the tenant's own factor library (datasets it is licensed to use, imported as CSV), reported under ESRS E1-6. No factor is bundled.
- **Extensible connectors**: adding a data source means implementing a single class.

Example questions:

- *"What structural defects were observed on the 2nd floor?"*
- *"What is the estimated embodied carbon of this building?"*
- *"Which elements are at risk of corrosion?"*
- *"What is the cadastral reference, parcel surface, and polygon for this site?"*

## Architecture

The backend owns all business logic and exposes it through a REST API. The frontend is a thin UI layer. Each side can be replaced independently.

```text
building-intelligence/
|-- backend/        <- FastAPI - Python 3.12 - uv
|   |-- api/        <- REST endpoints (/api/v1/...)
|   |-- pipeline/   <- connectors (PDF, IFC, Geoportail) + orchestrator
|   |-- rag/        <- embeddings, retrieval, LLM agent
|   |-- db/         <- PostgreSQL + pgvector access layer
|   `-- core/       <- configuration
|-- frontend/       <- React 18 - Vite - TypeScript - Tailwind
|-- data/samples/   <- synthetic sample PDF and IFC files
|-- scripts/        <- seeding and end-to-end checks
`-- tests/
```

See [docs/architecture.md](docs/architecture.md) for the agent loop and ingestion flows.
See [docs/compliance/ai-act-article-50.md](docs/compliance/ai-act-article-50.md) for EU AI Act Art. 50 transparency (AI disclosure and provenance markers).

### Agent loop

```text
question -> LLM reasons -> tool call(s): vector_search | sql_query | carbon_summary
         -> tool outputs -> LLM reasons again (optionally calls another tool)
         -> final sourced answer
```

## Data sources

| Source | Format | What is extracted |
|--------|--------|-------------------|
| Inspection reports | PDF (text + scanned) | Defects, observations, dates |
| BIM models | `.ifc` | Materials, elements, storeys, quantities |
| geoportail.lu (API v4 + OGC Features) | REST API | Cadastral reference, parcel surface, polygon, coordinates, KML |

Adding a source means implementing `extract`, `validate` and `to_chunks` on a `DataConnector` subclass ([backend/pipeline/connectors/base.py](backend/pipeline/connectors/base.py)). Nothing else changes.

## Tech stack

| Layer | Technology |
|-------|-----------|
| API | FastAPI + Pydantic v2 |
| Package manager | uv |
| Database | PostgreSQL 17 + pgvector (HNSW cosine index) |
| Embeddings | sentence-transformers `BAAI/bge-m3` (1024 dims, multilingual, open source) |
| Agent orchestration | LangGraph `create_react_agent` |
| LLM | Mistral `mistral-large-latest` (default) or Anthropic Claude, via LangChain |
| BIM parsing | IfcOpenShell |
| PDF parsing | pypdfium2 (PDFium) + Tesseract (OCR fallback) |
| Frontend | React 18 + Vite + TypeScript + Tailwind + React Query |

## Getting started

### Prerequisites

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- Node.js 20+
- Docker (for PostgreSQL + pgvector)
- Tesseract OCR (for scanned PDFs)
- An LLM API key: [Mistral](https://console.mistral.ai) (default, free "Experiment" plan available) or [Anthropic](https://console.anthropic.com)

### Configuration

```bash
cp .env.example .env
# set MISTRAL_API_KEY (or LLM_PROVIDER=anthropic + ANTHROPIC_API_KEY)
```

All settings are documented in [.env.example](.env.example) and defined in [backend/core/config.py](backend/core/config.py).

### Database

```bash
docker compose up -d db
```

This starts PostgreSQL 17 with the pgvector extension on `localhost:5432` (change it with `POSTGRES_PORT`) and, on first start, creates the `bi_owner` (schema owner, migrations) and `bi_app` (runtime, `NOSUPERUSER NOBYPASSRLS`) roles. With `DB_MIGRATE_ON_STARTUP=apply` (as in `.env.example`) the backend applies pending SQL migrations at startup; otherwise run `PYTHONPATH=.. uv run python -m backend.db.migrate upgrade` from `backend/`. The backend refuses to start as a superuser. **Upgrading an existing database** created before the role split: see [docs/database.md](docs/database.md#existing-setups-database-created-as-building-by-init_db).

### Backend

```bash
cd backend
uv sync
# The app is imported as the `backend` package, so the repo root must be on PYTHONPATH
PYTHONPATH=.. uv run uvicorn backend.main:app --reload --port 8000
# API:  http://localhost:8000
# Docs: http://localhost:8000/docs
```

The first ingestion downloads the embedding model (~2 GB for `BAAI/bge-m3`) into the Hugging Face cache.

### Frontend

```bash
cd frontend
npm install
npm run dev
# UI: http://localhost:5173
# If the API is not on port 8000: VITE_API_URL=http://localhost:8010 npm run dev
```

### Sample data

```bash
cd backend
uv run python ../scripts/seed.py
```

This creates a demo project and ingests the synthetic samples from [data/samples/](data/samples/README.md).

## Docker

```bash
docker compose up --build -d
```

| Service | URL |
|---------|-----|
| Frontend | http://localhost:5173 |
| Backend API | http://localhost:8000 |
| Swagger docs | http://localhost:8000/docs |
| Health check | http://localhost:8000/health |

Ports clash with another local stack? Set `POSTGRES_PORT`, `API_PORT` and `FRONTEND_PORT` in `.env` (and add the frontend origin to `CORS_ORIGINS`), e.g. `API_PORT=8010`, `FRONTEND_PORT=5174`.

Persistence:

- PostgreSQL data lives in the `pgdata` Docker volume.
- Uploaded files are stored under `./data/projects` (bind mount).
- The embedding model is cached in the `hf-cache` volume, so it is downloaded only once.

## API

```text
GET    /api/v1/me

GET    /api/v1/projects
POST   /api/v1/projects
GET    /api/v1/projects/{id}
DELETE /api/v1/projects/{id}

GET    /api/v1/projects/{id}/cadastre
GET    /api/v1/projects/{id}/cadastre/kml

POST   /api/v1/projects/{id}/files
GET    /api/v1/projects/{id}/files
GET    /api/v1/projects/{id}/files/{file_id}/status
DELETE /api/v1/projects/{id}/files/{file_id}

POST   /api/v1/projects/{id}/chat
GET    /api/v1/projects/{id}/chat
GET    /api/v1/projects/{id}/chat/export
GET    /api/v1/projects/{id}/chat/{message_id}/provenance
DELETE /api/v1/projects/{id}/chat

GET    /api/v1/projects/{id}/carbon
POST   /api/v1/projects/{id}/carbon/recalculate
GET    /api/v1/emission-factors/datasets              (+ POST, GET/PATCH/DELETE /{dataset_id})
POST   /api/v1/emission-factors/datasets/{id}/import
GET    /api/v1/emission-factors/datasets/{id}/factors
POST   /api/v1/emission-factors/recalculate

GET    /health
```

Full interactive documentation is available at `/docs` when the backend is running.

### Pagination

List endpoints (projects, files, chat history, project members, and the admin lists of users,
role mappings, invitations, audit events and sessions) use keyset (cursor) pagination:

- `limit`: page size, default `PAGINATION_DEFAULT_LIMIT` (100), at most `PAGINATION_MAX_LIMIT`
  (500); a larger value answers `422`.
- `cursor`: the opaque value of the previous page's `X-Next-Cursor` header. A malformed cursor, or
  one issued by another list, answers `400`.

The body stays a JSON array. When more rows follow, the response carries `X-Next-Cursor` and a
`Link: </api/v1/...?cursor=...&limit=...>; rel="next"` header; the last page has neither.

```bash
curl -i "http://localhost:8000/api/v1/projects?limit=20"
# X-Next-Cursor: eyJrIjoicHJvamVjdHMiLC...
curl -i "http://localhost:8000/api/v1/projects?limit=20&cursor=eyJrIjoicHJvamVjdHMiLC..."
```

Order is stable: projects, files, invitations and sessions newest first (`created_at`, `id`);
audit events newest first (`id`; the older `before_id` parameter still works); members and users
by email or name, then user id; role mappings by IdP value. The chat history pages from the end:
the first page holds the latest messages, the cursor loads earlier ones, and each page is oldest
first. The chat export is never paginated.

All `/api/v1` routes require an OIDC bearer token when `AUTH_ENABLED=true` (`/health` stays open).
See [docs/authentication.md](docs/authentication.md) for Keycloak and Microsoft Entra ID setup.
Security headers, upload validation, malware scanning, sandboxed parsing, non-root containers, rate limits and the production startup guard are described in
[docs/security.md](docs/security.md); report vulnerabilities as explained in [SECURITY.md](SECURITY.md).

## Tests

Tests run against a real PostgreSQL server; each test creates and drops its own database.

```bash
docker compose up -d db
cd backend
uv sync --extra dev
uv run pytest ../tests
```

Set `TEST_DATABASE_URL` (environment or `.env`) to use another server; it must be a superuser, the suite creates throw-away databases and `bi_test_*` roles and runs as a non-superuser app role. Tests use the small `all-MiniLM-L6-v2` model (override with `TEST_EMBEDDING_MODEL`) and never call a real LLM.

The citation-grounded QA evaluation harness (retrieval recall@k/MRR, opt-in answer, citation and abstention metrics on a FR/DE/NL/EN synthetic corpus) is documented in [docs/eval.md](docs/eval.md).

## Configuration reference

| Variable | Default | Purpose |
|----------|---------|---------|
| `DATABASE_URL` | `postgresql://bi_app:bi_app@localhost:5432/building_intelligence` | Runtime connection (`bi_app`, never a superuser) |
| `DATABASE_MIGRATION_URL` | — (falls back to `DATABASE_URL`) | Schema owner (`bi_owner`) used by migrations |
| `DB_MIGRATE_ON_STARTUP` | `verify` | `apply` runs pending migrations at startup (dev); `verify` refuses to start while some are pending |
| `LLM_PROVIDER` | `mistral` | `mistral` or `anthropic` |
| `LLM_MODEL` | `mistral-large-latest` | Model name for the chosen provider |
| `MISTRAL_API_KEY` / `ANTHROPIC_API_KEY` | — | Key for the chosen provider |
| `ANSWER_ABSTAIN_MAX_DISTANCE` | `0.8` | Answer policy: cosine distance above which a retrieved chunk is not evidence; with no evidence the assistant abstains without calling the LLM (`2.0` disables; see [docs/architecture.md](docs/architecture.md#answer-policy)) |
| `ANSWER_NUMBER_CHECK` | `true` | Flag numbers in an answer that appear in none of its cited sources (answer marked partially supported) |
| `ANSWER_LLM_SUPPORT_CHECK` | `false` | Advisory LLM grading of answer support (extra LLM call; recorded in provenance, never changes the status) |
| `EMBEDDING_MODEL` | `BAAI/bge-m3` | Any model listed in `backend/core/embedding_constants.py` |
| `AUTH_ENABLED` | `false` | Require OIDC tokens on `/api/v1` (see [docs/authentication.md](docs/authentication.md)) |
| `OIDC_ISSUER_URL` / `OIDC_AUDIENCE` | — | Token issuer and accepted audiences |
| `VITE_AUTH_ENABLED` | `false` | Enable the SPA login (Authorization Code + PKCE) |
| `VITE_AUTH_MODE` | auto | `oidc`, `local` (password accounts with optional TOTP MFA) or `both`; see [docs/authentication.md](docs/authentication.md) |
| `ENVIRONMENT` | `dev` | `dev`, `test`, `staging` or `prod`; staging/prod refuse insecure settings at startup (see [docs/security.md](docs/security.md)) |
| `MAX_UPLOAD_SIZE_MB` / `ALLOWED_UPLOAD_EXTENSIONS` | `100` / `.pdf,.ifc` | Upload limits |
| `UPLOAD_SCAN` | `none` | `clamav`: scan uploads with clamd (`CLAMAV_HOST`, `CLAMAV_PORT`; `docker compose --profile clamav up -d clamav`); infected files are refused |
| `UPLOAD_SCAN_ON_ERROR` | `auto` | Scanner down: `auto` (reject in staging/prod, accept in dev), `reject` or `accept` |
| `PARSER_SANDBOX_ENABLED` | `true` | Parse PDF/IFC files in a child process limited by `PARSER_SANDBOX_CPU_SECONDS`, `PARSER_SANDBOX_MEMORY_MB` and `PIPELINE_TIMEOUT_SECONDS` |
| `APP_UID` / `APP_GID` | `10001` | Docker build args: non-root backend user owning `./data` (use `id -u` / `id -g` on Linux) |
| `CORPUS_UPLOAD_EXTENSIONS` | `.pdf` | Accepted licensed-corpus documents (module `corpora`) |
| `RATE_LIMIT_ENABLED` | `true` | Per-user limits on chat and uploads |
| `RATE_LIMIT_STORE` | `memory` | `redis`: buckets shared by every worker/replica in a Redis-compatible server at `REDIS_URL` (`docker compose --profile redis up -d redis` runs Valkey) |
| `PAGINATION_DEFAULT_LIMIT` / `PAGINATION_MAX_LIMIT` | `100` / `500` | Page size of the list endpoints when `limit` is omitted / largest `limit` accepted |

Changing `EMBEDDING_MODEL` changes the vector dimension: the backend refuses to start until the `chunk_embeddings` table is dropped and project chunks are re-embedded. See [.env.example](.env.example) for every setting.

## Carbon module limitations

The product ships **no emission factor**. Each tenant imports the emission-factor datasets it is licensed to use (national databases, EPD registries, commercial databases under its own licence; see [docs/modules.md](docs/modules.md#emission-factor-library)). Until a dataset is imported, carbon rows say "no factor" and are left out of the totals: there is no fallback value. Results are indicative and **not certifiable** without product-specific Environmental Product Declarations (EPDs); the UI names the datasets and licences actually used.

## Screenshots

| Projects | Files |
|----------|-------|
| ![Projects](docs/assets/project_board.png) | ![Files](docs/assets/files_board.png) |

| Cadastre | Carbon dashboard |
|----------|------------------|
| ![Cadastre](docs/assets/cadastre_board.png) | ![Carbon](docs/assets/csrd_carbon_board.png) |

## Roadmap

- [ ] Schema migrations with Alembic and a connection pool
- [ ] Re-embedding command for embedding model changes
- [ ] Supplier EPD database for certifiable carbon figures
- [ ] Multi-building portfolio view with CSRD dashboard
- [ ] IoT / BMS time-series integration (MQTT)
- [ ] Additional open data sources (Copernicus, ADEME carbon API)

## Contributing

Contributions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## License

Released under the [MIT License](LICENSE).
