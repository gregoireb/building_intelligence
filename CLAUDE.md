# CLAUDE.md — Building Intelligence

Context file for Claude Code. Read this before touching any file.

---

## What this project is

An open-source (MIT) "Building Intelligence" product for the construction and building inspection domain.

Technical inspection and engineering firms inspect buildings, assess risks, and produce huge volumes of technical data (inspection reports, BIM models, measurements) that remain largely underexploited.

**The product:** an AI-powered assistant that lets an inspector or asset manager query heterogeneous building data (PDFs, IFC/BIM files, open datasets) in natural language and get structured, sourced answers.

---

## Architecture — strict separation

```
building-intelligence/
├── backend/      ← Python, FastAPI, owns ALL business logic
├── frontend/     ← React + Vite, thin UI layer, calls backend only
├── data/         ← samples and raw data, never committed if large
└── tests/
```

**The frontend never touches the database or runs any pipeline logic.**

**The backend exposes everything via REST API (`/api/v1/...`).**

**Every `/api/v1` router is protected by the `get_current_user` OIDC dependency (`backend/api/dependencies.py`); see `docs/authentication.md`.**


---

## Backend conventions

- **Package manager:** `uv` only. Never use `pip install` directly. Use `uv add <package>`.
- **Python:** 3.12
- **Framework:** FastAPI with Pydantic v2 schemas
- **Config:** all settings via `backend/core/config.py` using `pydantic-settings`. No hardcoded values anywhere else.
- **Database:** PostgreSQL 17 + pgvector, via `psycopg` 3 (`backend/db/database.py`). Plain SQL with `%s` placeholders, dict rows, autocommit. JSON columns are JSONB.
- **Schema changes:** add a new migration file `backend/db/migrations/core/NNNN_name.sql` (never edit an applied one: checksums are verified). The API runs as `bi_app` (`DATABASE_URL`, no superuser), migrations as `bi_owner` (`DATABASE_MIGRATION_URL`). See `docs/database.md`.
- **Embeddings:** `sentence-transformers` — default model `BAAI/bge-m3` (1024 dims, multilingual). Tests use `all-MiniLM-L6-v2`.
- **LLM:** provider-agnostic factory in `backend/rag/llm.py` (LangChain chat models). Default Mistral `mistral-large-latest`; Anthropic Claude supported via `LLM_PROVIDER=anthropic`.
- **Agent orchestration:** LangGraph `create_react_agent` with tool-calling (`vector_search`, `sql_query`, `carbon_summary`).
- **BIM parsing:** `ifcopenshell`
- **PDF parsing:** `pypdfium2` (PDFium) + `pytesseract` fallback for scanned PDFs; `reportlab` generates PDFs (eval corpus, test fixtures). No PyMuPDF (AGPL).

### Pipeline structure

Every data source is a connector that extends `DataConnector` in `backend/pipeline/connectors/base.py`.

```python
class MyConnector(DataConnector):
    source_type = SourceType.XXX

    def extract(self) -> dict: ...      # pull raw data
    def validate(self, raw) -> ValidationReport: ...  # check quality
    def to_chunks(self, raw) -> list[Chunk]: ...      # convert to embeddable units
```

Adding a new source = implementing these 3 methods and declaring the connector in a module.

### Modules

Features are modules (`backend/modules/`, ADR 0003, `docs/modules.md`): each `ModuleSpec` declares its routers, agent tools (`ToolSpec`), connectors and hooks (`on_project_created`, `on_chunks_persisted`). The registry mounts routers, builds the agent's tools and fires hooks for the modules enabled for the tenant (`tenant_modules`); routes of a disabled module answer 404.

### API routes

```
GET    /api/v1/me
GET    /api/v1/me/access
GET    /api/v1/modules
PUT    /api/v1/admin/modules/{key}
GET    /api/v1/admin/audit-events
GET    /api/v1/admin/audit-events/export
GET    /api/v1/admin/audit-retention
PUT    /api/v1/admin/audit-retention
GET    /api/v1/projects
POST   /api/v1/projects
GET    /api/v1/projects/{id}
DELETE /api/v1/projects/{id}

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

POST   /api/v1/auth/login/webauthn
GET    /api/v1/auth/mfa/passkeys
POST   /api/v1/auth/mfa/passkeys/register/options
POST   /api/v1/auth/mfa/passkeys
DELETE /api/v1/auth/mfa/passkeys/{passkey_id}

GET    /api/v1/projects/{id}/corpora
PUT    /api/v1/projects/{id}/corpora/{corpus_id}
DELETE /api/v1/projects/{id}/corpora/{corpus_id}

POST   /api/v1/corpora
GET    /api/v1/corpora
GET    /api/v1/corpora/{corpus_id}
PATCH  /api/v1/corpora/{corpus_id}
DELETE /api/v1/corpora/{corpus_id}
POST   /api/v1/corpora/{corpus_id}/files
GET    /api/v1/corpora/{corpus_id}/files
DELETE /api/v1/corpora/{corpus_id}/files/{corpus_file_id}

POST   /api/v1/emission-factors/datasets
GET    /api/v1/emission-factors/datasets
GET    /api/v1/emission-factors/datasets/{dataset_id}
PATCH  /api/v1/emission-factors/datasets/{dataset_id}
DELETE /api/v1/emission-factors/datasets/{dataset_id}
POST   /api/v1/emission-factors/datasets/{dataset_id}/import
GET    /api/v1/emission-factors/datasets/{dataset_id}/factors
POST   /api/v1/emission-factors/recalculate
GET    /health
```

---

## Frontend conventions

- **Framework:** React 18 + Vite + TypeScript
- **Styling:** Tailwind CSS
- **State:** React Query for server state, useState/useContext for UI state
- **HTTP:** all calls go through `frontend/src/services/api.ts` — never fetch directly in components
- **No business logic in components** — components render, services fetch, that's it

---

## Data sources (MVP)

| Source | Connector | Status |
|--------|-----------|--------|
| Inspection PDFs (synthetic) | `PDFConnector` | to implement |
| IFC/BIM files (open source) | `IFCConnector` | to implement |
| geoportail.lu WFS | `GeoportailConnector` | to implement |

Future sources (documented, not implemented): IoT/MQTT, BMS logs, Copernicus satellite, ADEME carbon API.

---

## Key domain concepts

- **Chunk:** atomic text unit stored in PostgreSQL, embedded as a vector. Source-agnostic.
- **Building:** cross-source anchor. PDFs, IFC files, and API enrichments are linked to a `building_id`.
- **Carbon report:** per-element embodied carbon estimate (A1-A3 scope) from IFC quantities and the tenant's emission-factor library (`emission_factor_datasets` / `emission_factors`, imported by the tenant under its own licence, `docs/modules.md`). No factor values in code or seed data; a material without a usable factor is reported as "no factor", never estimated. CSRD indicator: ESRS E1-6.
- **Defect taxonomy:** normalized labels — `crack`, `corrosion`, `moisture`, `spalling`, `deformation`, `other`.

---

## Commit conventions

```
feat: short description       ← new functionality
fix: short description        ← bug fix
chore: short description      ← config, deps, tooling
test: short description       ← tests only
docs: short description       ← README, comments
refactor: short description   ← no behavior change
```

One logical unit per commit. No "WIP" or "various fixes" commits.

---

## What NOT to do

- No OpenCV for crack detection — out of scope for MVP
- No YOLOv8 — out of scope
- No direct DB access from frontend
- No SQLite: PostgreSQL + pgvector only
- No hardcoded API keys anywhere
- No `pip install` — use `uv add`
- No single giant commit

---

## Running locally

Get a Mistral API key at https://console.mistral.ai (or use Anthropic with `LLM_PROVIDER=anthropic`).

```bash
cp .env.example .env
# edit .env and set MISTRAL_API_KEY

# Database
docker compose up -d db

# Backend
cd backend
uv sync
# The app is imported as the `backend` package, so the repo root must be on PYTHONPATH
PYTHONPATH=.. uv run uvicorn backend.main:app --reload --port 8000

# Frontend
cd frontend
npm install
npm run dev
```

## Running with Docker

```bash
docker compose up --build -d
```

- Frontend: `http://localhost:5173`
- Backend API: `http://localhost:8000`
- Docs: `http://localhost:8000/docs`
- Health: `http://localhost:8000/health`

---

## Language

All code, comments, UI strings and documentation are in English.
