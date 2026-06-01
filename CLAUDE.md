# CLAUDE.md — Building Intelligence

Context file for Claude Code. Read this before touching any file.

---

## What this project is

A "Building Intelligence" mini-product built as a take-home challenge for SECO Group (AI & Data Engineer position).

SECO is a technical inspection and engineering bureau active in construction. They inspect buildings, assess risks, and produce huge volumes of technical data (inspection reports, BIM models, measurements) that remain largely underexploited.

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

If Streamlit is needed as a fallback UI, it lives in `backend/app_streamlit.py` and imports from the same backend modules — zero duplication.

---

## Backend conventions

- **Package manager:** `uv` only. Never use `pip install` directly. Use `uv add <package>`.
- **Python:** 3.12
- **Framework:** FastAPI with Pydantic v2 schemas
- **Config:** all settings via `backend/core/config.py` using `pydantic-settings`. No hardcoded values anywhere else.
- **Database:** SQLite (`backend/db/database.py`). Vector search via `sqlite-vec`.
- **Embeddings:** `sentence-transformers` — model `all-MiniLM-L6-v2` (384 dims)
- **LLM:** Groq via `groq` SDK. Model: `llama-3.1-8b-instant` (free tier, no credit card required).
- **Agent orchestration:** LangGraph `create_react_agent` with tool-calling (`vector_search`, `sql_query`, `carbon_summary`).
- **BIM parsing:** `ifcopenshell`
- **PDF parsing:** `pymupdf` + `pytesseract` fallback for scanned PDFs

### Pipeline structure

Every data source is a connector that extends `DataConnector` in `backend/pipeline/connectors/base.py`.

```python
class MyConnector(DataConnector):
    source_type = SourceType.XXX

    def extract(self) -> dict: ...      # pull raw data
    def validate(self, raw) -> ValidationReport: ...  # check quality
    def to_chunks(self, raw) -> list[Chunk]: ...      # convert to embeddable units
```

Adding a new source = implementing these 3 methods. Nothing else changes.

### API routes

```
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
DELETE /api/v1/projects/{id}/chat

GET    /api/v1/projects/{id}/carbon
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

- **Chunk:** atomic text unit stored in SQLite, embedded as a vector. Source-agnostic.
- **Building:** cross-source anchor. PDFs, IFC files, and API enrichments are linked to a `building_id`.
- **Carbon report:** per-material embodied carbon estimate (A1-A3 scope) using ICE Database v3 factors. CSRD indicator: ESRS E1-6.
- **Defect taxonomy:** normalized labels — `fissure`, `corrosion`, `humidite`, `spalling`, `deformation`, `autre`.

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
- No hardcoded API keys anywhere
- No `pip install` — use `uv add`
- No single giant commit

---

## Running locally

Get a free Groq API key (no credit card) at https://console.groq.com

```bash
cp .env.example .env
# edit .env and set GROQ_API_KEY

# Backend
cd backend
uv sync
uv run uvicorn main:app --reload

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

## Deadline

Friday 5 June 2026 — GitHub repo (public or private with RaiSECO as collaborator).
