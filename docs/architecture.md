# Architecture - Building Intelligence

## Vision

AI assistant for building inspectors and asset managers. A user creates a project with an address; the dossier is automatically enriched with Geoportail cadastral data. The user then uploads files (PDF, IFC) and asks questions in natural language. Answers are sourced and traceable, and the cadastre stays visible in a dedicated tab with KML export.

---

## Stack

| Layer | Technology |
|--------|-------------|
| API | FastAPI + Pydantic v2 |
| Package manager | uv |
| Database | PostgreSQL 17 + pgvector |
| Embeddings | sentence-transformers `BAAI/bge-m3` (1024 dims) |
| Agent orchestration | LangGraph `create_react_agent` |
| LLM | Mistral (default) or Anthropic Claude via LangChain |
| BIM | IfcOpenShell |
| PDF | pypdfium2 (PDFium) + Tesseract (OCR fallback) |
| Frontend | React 18 + Vite + TypeScript + Tailwind |

---

## Agent loop

```text
question
  -> LLM reasons
  -> tool call(s), from the tenant's enabled modules (docs/modules.md)
     - vector_search   (core)
     - sql_query       (core)
     - carbon_summary  (carbon)
  -> tool outputs returned to LLM
  -> LLM reasons again (optionally calls another tool)
  -> final sourced response
```

This loop supports multi-intent questions in one answer.

---

## Ingestion and enrichment flows

### Project creation flow

```text
project created
  -> on_project_created hooks of enabled modules (cadastre)
  -> address provided
  -> Geoportail geocode lookup (apiv4)
  -> parcel lookup (features.geoportail.lu)
  -> API chunk persisted in chunks
  -> background embedding stored in chunk_embeddings
  -> cadastre exposed via dedicated API route and project tab
```

### File ingestion flow

```text
file uploaded
  -> connector selected (pdf, ifc)
  -> extract -> validate -> to_chunks
  -> chunks persisted in PostgreSQL
  -> embeddings stored in chunk_embeddings
  -> on_chunks_persisted hooks of enabled modules (carbon: carbon_reports for IFC)
  -> chat and analytics can query both file chunks and API chunks
```

---

## Runtime architecture

- Backend runs as FastAPI service on `http://localhost:8000`
- Frontend runs as React app on `http://localhost:5173`
- OpenAPI docs: `http://localhost:8000/docs`
- Health endpoint: `GET /health`
- Project cadastre summary: `GET /api/v1/projects/{id}/cadastre`
- Project cadastre KML export: `GET /api/v1/projects/{id}/cadastre/kml`

---

## Docker startup and persistence

Start:

```bash
docker compose up --build -d
```

Stop:

```bash
docker compose down
```

Persistence:

- PostgreSQL data: `pgdata` Docker volume
- Uploaded files on host: `data/projects/`
- Embedding model cache: `hf-cache` Docker volume

The schema is managed by ordered SQL migrations (`backend/db/migrations/<module>/NNNN_*.sql`, runner `backend/db/migrate.py`, history in `schema_migrations`). At startup the backend applies them (`DB_MIGRATE_ON_STARTUP=apply`, local stack) or only verifies them (default), and refuses to run as a superuser/BYPASSRLS role. See [database.md](database.md).

---

## Storage model

| Table | Purpose |
|-------|---------|
| `projects` | Building dossiers |
| `files` | Uploaded files and ingestion status |
| `chunks` | Source-agnostic text units, `metadata` as JSONB |
| `chunk_embeddings` | `vector(n)` per chunk, HNSW index with cosine distance, cascades on chunk delete |
| `chat_messages` | Chat history, `sources` as JSONB |
| `carbon_reports` | Quantities and embodied carbon per IFC element, with the emission factor / dataset / licence used |
| `emission_factor_datasets`, `emission_factors` | Tenant emission-factor library (imported under the tenant's licence, nothing bundled) |
| `pipeline_runs` | Ingestion audit log |

The vector dimension follows `EMBEDDING_MODEL`. Startup fails with an explicit error if the stored dimension does not match the configured model.

---

## LLM providers

`backend/rag/llm.py` returns a LangChain chat model for the configured `LLM_PROVIDER`:

| Provider | Package | Example `LLM_MODEL` |
|----------|---------|---------------------|
| `mistral` (default) | `langchain-mistralai` | `mistral-large-latest`, `mistral-medium-latest` |
| `anthropic` | `langchain-anthropic` | `claude-sonnet-5-5`, `claude-haiku-5-5` |

The agent only relies on `bind_tools` / `invoke`, so adding a provider means adding one branch to the factory.

---

## Trade-offs

| Dimension | Node graph | Tool-calling agent |
|----------|------------|--------------------|
| Multi-tool per question | No | Yes |
| Predictability | High | Medium |
| LLM calls per question | 2 | 2-4 |
| Explainability | Medium | High (tool calls are inspectable) |
