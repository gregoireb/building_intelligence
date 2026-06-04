# Building Intelligence

[![Runs with Docker Compose](https://img.shields.io/badge/docker--compose-ready-2496ED?logo=docker&logoColor=white)](#docker)

AI-powered technical inspection assistant for the construction industry.

Turns heterogeneous building data - inspection PDFs, IFC/BIM models, and cadastral open data - into actionable insights through a RAG pipeline backed by an open-source LLM.

Built as a take-home challenge for [SECO Group](https://groupseco.lu) (AI & Data Engineer position).

Implementation note: this project was built with the help of AI coding agents, specifically Claude Code and Codex.

Frontend note: this was my first React project. I chose to build the frontend in React because it was the technology used for the challenge and aligns with the stack used at SECO, so it felt more relevant to learn and apply it directly in that context.

---

## The problem

Marc is a building inspector at SECO. Every week he receives 2-3 new dossiers: a PDF inspection report from a previous visit, an IFC model from the architect, and cadastral context tied to the site address. To answer a client question like "is the 2nd-floor slab at risk?" he manually cross-references those documents, a process that can take 20-40 minutes per question. Building Intelligence gives Marc a single chat interface over all three sources. He uploads files once, the project address is enriched automatically, and he gets grounded answers with traceable citations in seconds.

## The product

A mini "Building Intelligence" assistant for inspectors and asset managers. Given a building dossier (PDFs + IFC model + contextual cadastral data), it answers natural language questions like:

- *"What structural defects were observed on the 2nd floor?"*
- *"What is the estimated embodied carbon of this building?"*
- *"Which elements are at risk of corrosion?"*
- *"What is the cadastral reference, parcel surface, and polygon for this site?"*

## Architecture

Strict separation between backend and frontend - swappable independently.

```text
building-intelligence/
|-- backend/        <- FastAPI - Python 3.12 - uv
|   |-- api/        <- REST endpoints (/api/v1/...)
|   |-- pipeline/   <- connectors (PDF, IFC, API) + transforms
|   |-- rag/        <- embeddings + retrieval + LLM
|   |-- db/         <- SQLite + sqlite-vec
|   `-- core/       <- config, settings
|-- frontend/       <- React 18 - Vite - TypeScript - Tailwind
|-- data/samples/   <- sample PDF and IFC files
`-- tests/
```

## Data sources

| Source | Format | What we extract |
|--------|--------|-----------------|
| Inspection reports (synthetic) | PDF (text + scanned) | Defects, observations, dates |
| IFC/BIM open models | `.ifc` | Materials, elements, storeys, quantities |
| geoportail.lu (API v4 + OGC Features) | API | Surface, parcel polygon, coordinates, cadastral reference, KML export |

**Extensible by design** - adding a new source means implementing one class (`DataConnector`), nothing else changes.

Future sources (documented, not implemented): IoT sensors, BMS logs, Copernicus satellite imagery, ADEME carbon API.

## Geoportail cadastre flow

When a project is created with an `address`, the backend:

1. calls Geoportail Luxembourg geocoding (`apiv4`) to normalize the address and retrieve parcel identifiers
2. calls Geoportail OGC Features to retrieve the parcel polygon
3. stores the result as API chunks in SQLite
4. embeds those chunks in the background for RAG retrieval
5. exposes the result in the `Cadastre` tab and as a downloadable KML export

This means the cadastral context is visible directly in the project UI and is also queryable through chat.

## Tech stack

| Layer | Technology |
|-------|-----------|
| API | FastAPI + Pydantic v2 |
| Package manager | uv |
| Database | SQLite + sqlite-vec (vector search) |
| Embeddings | sentence-transformers `all-MiniLM-L6-v2` |
| Agentic orchestration | LangGraph `create_react_agent` |
| BIM parsing | IfcOpenShell |
| PDF parsing | PyMuPDF + Tesseract (OCR fallback) |
| LLM | Groq - `llama-3.1-8b-instant` (free tier) |
| Frontend | React 18 + Vite + TypeScript + Tailwind |

## Running locally

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) - `curl -LsSf https://astral.sh/uv/install.sh | sh`
- Node.js 20+
- A free Groq API key - [console.groq.com](https://console.groq.com) (no credit card required)

### Backend

```bash
cp .env.example .env
# Set GROQ_API_KEY in .env

cd backend
uv sync
uv run uvicorn main:app --reload
# API available at http://localhost:8000
# Docs at http://localhost:8000/docs
```

### Frontend

```bash
cd frontend
npm install
npm run dev
# UI available at http://localhost:5173
```

## Docker

```bash
docker compose up --build -d
```

- Frontend: http://localhost:5173
- Backend API: http://localhost:8000
- Swagger docs: http://localhost:8000/docs

### First start / init checklist

1. Ensure `.env` exists at repo root and contains a valid `GROQ_API_KEY`.
2. Start stack:

```bash
docker compose up --build -d
```

3. Verify backend health:

```bash
curl http://localhost:8000/health
```

Expected:

```json
{"status":"ok"}
```

4. Open apps:
- Frontend: http://localhost:5173
- API docs: http://localhost:8000/docs
- Health: http://localhost:8000/health

5. Stop stack:

```bash
docker compose down
```

Data persistence is configured through the `./data:/app/data` volume in `docker-compose.yml`:
- SQLite database persists under `./data`
- Uploaded project files persist under `./data/projects`
- DB file path on host: `data/building_intelligence.sqlite3`
- DB file path in backend container: `/app/data/building_intelligence.sqlite3`

### SQLite + sqlite-vec note

`chunk_embeddings` is a `sqlite-vec` virtual table. Generic SQLite viewers often cannot read it correctly unless the `sqlite-vec` extension is loaded in that viewer session.
Use backend runtime checks if needed:

```bash
docker compose exec backend uv run python -c "from backend.db.database import get_connection; c=get_connection(); print(c.execute('select count(*) from chunk_embeddings').fetchone()[0]); c.close()"
```

## API endpoints

```text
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
DELETE /api/v1/projects/{id}/chat

GET    /api/v1/projects/{id}/carbon

GET    /health
```

## Technical decisions & trade-offs

| Decision | Rationale | Trade-off |
|----------|-----------|-----------|
| SQLite + sqlite-vec | Zero infrastructure, fully reproducible | Not suitable for concurrent writes at scale |
| Groq free tier | No cost, fast inference, no credit card | Rate limits (30 req/min), open-source models only |
| Connector pattern | Adding a source = 1 class, no pipeline changes | Slightly more boilerplate per connector |
| Synthetic PDFs | Fully public, reproducible demo | Less realistic than real inspection reports |
| ICE Database v3 factors | Open, widely used | Generic - not certifiable without supplier EPDs |

## Routing architecture trade-offs

| Dimension | Custom router | LangGraph agent |
|----------|---------------|-----------|
| Routing logic | Keyword frequency | LLM decision |
| Dependencies | None | `langgraph`, `groq`, `langchain-core` |
| Explainability | Low | High - tool execution is inspectable |
| Industry alignment | Poor | Strong |
| Complexity | Low | Medium |

## CSRD / Carbon module

Embodied carbon (scope A1-A3) is estimated from IFC material quantities x ICE Database v3 factors, aggregated per material and reported under **ESRS E1-6**.

**Limitations:** generic factors, not certifiable without supplier Environmental Product Declarations (EPDs). Clearly documented in the UI.

## Demo assets

### Demo video
<video src="docs/assets/video.mp4" controls width="100%"></video>

If the embedded player is not available in your Markdown viewer, open [the demo video](docs/assets/video.mp4) directly.

### Project overview
![Project board](docs/assets/project_board.png)

### Files tab
![Files board](docs/assets/files_board.png)

### Cadastre tab
![Cadastre board](docs/assets/cadastre_board.png)

### Chat interface
![Chat board](docs/assets/chat_board.png)

### Carbon dashboard
![Carbon dashboard](docs/assets/csrd_carbon_board.png)

## What would go to production tomorrow

- The connector architecture and RAG pipeline
- The SQLite schema (would migrate to PostgreSQL + pgvector)
- The FastAPI layer and Pydantic schemas

## What would be thrown away

- Synthetic PDF samples -> replaced by real anonymised inspection reports
- Generic ICE carbon factors -> replaced by supplier EPD database
- Groq free tier -> replaced by a self-hosted or enterprise LLM

## If we had 3 more months

- Real-time IoT integration (MQTT -> time-series anomaly detection)
- Computer vision on inspection photos (crack detection, YOLOv8)
- Multi-building portfolio view with CSRD dashboard
- Automated report generation (PDF export)
- Fine-tuned embedding model on construction domain vocabulary

---

*Deadline: Friday 5 June 2026*

