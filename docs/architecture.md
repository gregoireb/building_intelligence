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

## Answer policy

Abstain when unsupported (`backend/rag/answer_policy.py`, applied by `backend/rag/chain.py` on
top of the grounded-response guard). Deterministic rules decide; an LLM only advises.

Every assistant answer gets a status, stored in its provenance (`answer_support`) and returned
by the chat API (`support`) and the history, and shown as a badge in the UI:

| Status | Badge | Meaning |
|--------|-------|---------|
| `supported` | Supported by N sources | Cites chunks retrieved in this turn (or rests on structured tool data only) and passes every check |
| `partially_supported` | Partially supported | Evidence exists, but a check failed (below) |
| `unsupported` | No supporting source | The assistant abstained: fixed reply, no LLM answer |

Flow:

1. The agent runs its tools. Its answer is kept only when it is non-empty, has sources, does not
   look hallucinated (existing guard) **and** has evidence: a retrieved chunk within
   `ANSWER_ABSTAIN_MAX_DISTANCE` (cosine distance; unknown distances are admitted) or a
   structured tool that returned data. Otherwise its text is discarded.
2. The grounded fallback retrieves for the question. **Retrieval gate**: no chunk at all
   (`no_retrieved_chunks`) or every chunk farther than the threshold (`low_relevance`) → the
   assistant abstains with a fixed English reply that says the project documents do not support
   an answer and what is likely missing (upload the documents covering the topic, rephrase with
   the documents' terms). **No LLM is called for an answer.** Only chunks that pass the gate are
   given to the model. An empty completion also abstains (`empty_completion`).
3. Checks on the LLM answer (agent or fallback):
   - `citations_present`: the answer cites `[chunk <id>]`; not required when no chunk was
     retrieved and the answer rests on structured tool data only.
   - `citations_retrieved`: citations of chunks **not retrieved in this turn** are stripped from
     the answer text and listed (`stripped_chunk_ids`).
   - `numbers_in_sources` (`ANSWER_NUMBER_CHECK`): every number of the answer appears in a cited
     chunk (all retrieved chunks when nothing is cited), in tool data or in the structured facts
     given to the fallback. Heuristic: numbers glued to letters (`m2`, `CO2`, `C30`) and list
     markers are not numbers; integers 0-9 and numbers that occur in the question are ignored;
     `.` and `,` are read as decimal or thousands marks; a source value rounded to the answer's
     decimals matches (`1228.8` supports `1229`). It flags, it does not prove: a number can be in
     a source and still be misused.
   - `structured_tool_data`: which structured tools returned data.
4. Optional **advisory** LLM check (`ANSWER_LLM_SUPPORT_CHECK`, off by default): one extra LLM
   call grades the answer against its sources (`supported` / `partial` / `unsupported`). The
   verdict and the prompt version (`support-check-v1`) are recorded in `answer_support.llm_check`;
   it never changes the status, because an LLM grading an LLM is not a control.

**Tool-only answers.** `sql_query` and `carbon_summary` compute from project data with fixed
SQL. Such an answer counts as supported when the tool returned data: a non-empty carbon summary,
or at least one non-null, non-zero metric; an empty result is not evidence. `source_count` adds
the tool's sources (one per material for the carbon summary) to the cited chunks.

**Provenance.** `answer_support` holds `policy_version` (`answer-policy-v1`), `status`,
`abstained`, `reason` (abstention reason or first failed check), `source_count`,
`cited_chunk_ids`, every check performed with its details (best distance and threshold,
stripped ids, unverified numbers) and `llm_check`. Abstentions keep the chunks that were looked
at in `retrieval.chunks`, so the provenance bundle shows why nothing qualified. Refusals and
errors have no status.

**Calibration.** The default threshold (0.8) is conservative for `BAAI/bge-m3`, whose cosine
distances are compressed (unrelated passages often sit around 0.6-0.7): it mainly catches empty
or clearly off-topic projects. Tune it per embedding model with the evaluation set
(`docs/eval.md`); 2.0 disables the gate.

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
