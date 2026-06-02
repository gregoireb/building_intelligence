# Architecture - Building Intelligence

## Vision

Assistant IA pour inspecteurs SECO. L'utilisateur cree un projet avec une adresse, enrichit automatiquement le dossier avec les donnees Geoportail, uploade des fichiers (PDF, IFC), puis pose des questions en langage naturel. Les reponses sont sourcees et tracables, et le cadastre reste visible dans un onglet dedie avec export KML.

---

## Stack

| Couche | Technologie |
|--------|-------------|
| API | FastAPI + Pydantic v2 |
| Package manager | uv |
| Database | SQLite + sqlite-vec |
| Embeddings | sentence-transformers `all-MiniLM-L6-v2` |
| Agent orchestration | LangChain `create_agent` (built on LangGraph runtime) |
| LLM | Groq `llama-3.1-8b-instant` |
| BIM | IfcOpenShell |
| PDF | PyMuPDF + Tesseract (OCR fallback) |
| Frontend | React 18 + Vite + TypeScript + Tailwind |

---

## Agent loop

question
  -> LLM reasons
  -> tool call(s)
     - vector_search
     - sql_query
     - carbon_summary
  -> tool outputs returned to LLM
  -> LLM reasons again (optionally calls another tool)
  -> final sourced response

This loop supports multi-intent questions in one answer.

---

## Ingestion and enrichment flows

### Project creation flow

project created
  -> address provided
  -> Geoportail geocode lookup (`apiv4`)
  -> parcel lookup (`features.geoportail.lu`)
  -> API chunk persisted in `chunks`
  -> background embedding stored in `chunk_embeddings`
  -> cadastre exposed via dedicated API route and project tab

### File ingestion flow

file uploaded
  -> connector selected (`pdf`, `ifc`)
  -> extract -> validate -> to_chunks
  -> chunks persisted in SQLite
  -> embeddings stored in `chunk_embeddings`
  -> chat and analytics can query both file chunks and API chunks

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

- Docker volume mapping: `./data:/app/data`
- SQLite file on host: `data/building_intelligence.sqlite3`
- SQLite file in container: `/app/data/building_intelligence.sqlite3`
- Uploaded files on host: `data/projects/`

Database initialization is performed at backend startup (`init_db()` in FastAPI lifespan).

---

## sqlite-vec virtual table note

`chunk_embeddings` is a `sqlite-vec` virtual table (`vec0`).
Some SQLite viewers cannot query it unless they load the `sqlite-vec` extension explicitly.
If a viewer shows empty or invalid vector tables, verify with backend runtime instead.

---

## Trade-offs

| Dimension | Node graph | Tool-calling agent |
|----------|------------|--------------------|
| Multi-tool per question | No | Yes |
| Predictability | High | Medium |
| LLM calls per question | 2 | 2-4 |
| Groq free tier impact | Low | Medium |
| Interview signal | Good | Strong |
| Added dependencies | None | `langchain`, `langchain-groq` |

