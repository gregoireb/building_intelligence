# Architecture — Building Intelligence

## Vision

Un assistant de dossiers bâtiments pour inspecteurs SECO. L'utilisateur crée un projet, uploade ses fichiers (PDF, IFC, CSV), et interroge le dossier en langage naturel via un chatbot. Les réponses sont sourcées et traçables.

---

## Stack

| Couche | Technologie |
|--------|-------------|
| API | FastAPI + Pydantic v2 |
| Package manager | uv |
| Database | SQLite + sqlite-vec |
| Embeddings | sentence-transformers `all-MiniLM-L6-v2` |
| Routing | Semantic router maison (cosine similarity) |
| LLM | Groq `llama-3.1-8b-instant` (free tier) |
| BIM | IfcOpenShell |
| PDF | PyMuPDF + Tesseract (OCR fallback) |
| Frontend | React 18 + Vite + TypeScript + Tailwind |

---

## Structure du projet

```
building-intelligence/
├── backend/
│   ├── main.py                        ← FastAPI app entry point
│   ├── core/
│   │   └── config.py                  ← pydantic-settings, toutes les variables
│   ├── db/
│   │   └── database.py                ← SQLite, sqlite-vec, helpers
│   ├── pipeline/
│   │   ├── connectors/
│   │   │   ├── base.py                ← DataConnector abstrait
│   │   │   ├── pdf_connector.py
│   │   │   ├── ifc_connector.py
│   │   │   └── csv_connector.py
│   │   └── orchestrator.py            ← détecte type → connecteur → embed → store
│   ├── rag/
│   │   ├── embedder.py                ← sentence-transformers
│   │   ├── router.py                  ← semantic routing maison
│   │   └── chain.py                   ← retrieval + Groq
│   └── api/
│       ├── routes/
│       │   ├── projects.py            ← CRUD projets
│       │   ├── files.py               ← upload + statut pipeline
│       │   ├── chat.py                ← RAG query + historique
│       │   └── carbon.py              ← dashboard CSRD
│       └── schemas/
│           ├── project.py
│           ├── file.py
│           ├── chat.py
│           └── carbon.py
├── frontend/
│   └── src/
│       ├── services/api.ts            ← tous les appels HTTP
│       ├── pages/
│       │   ├── Projects.tsx           ← liste projets
│       │   ├── Project.tsx            ← détail + chat + dashboard
│       │   └── Upload.tsx             ← upload fichiers
│       └── components/
│           ├── Chat/
│           ├── FileList/
│           └── CarbonDashboard/
├── data/
│   └── projects/
│       └── {project_id}/
│           └── files/                 ← fichiers uploadés
├── docs/
│   ├── architecture.md                ← ce fichier
│   └── tickets/                       ← plan d'implémentation
└── tests/
```

---

## Flux principal

```
1. Utilisateur crée un projet
        ↓
2. Upload fichier (PDF / IFC / CSV)
        ↓
POST /api/v1/projects/{id}/files
        ↓
3. Fichier sauvegardé dans data/projects/{id}/files/
        ↓
4. Pipeline asynchrone déclenché
   orchestrator.py
   → détecte type
   → connecteur adapté (extract → validate → to_chunks)
   → embedder (all-MiniLM-L6-v2)
   → insert chunks + vectors dans SQLite
   → log pipeline_run
        ↓
5. Utilisateur pose une question dans le chat
        ↓
POST /api/v1/projects/{id}/chat
        ↓
6. Router sémantique
   → cosine similarity question vs utterances par route
   → choisit : vector_search | sql_query | carbon_summary
        ↓
7. Retrieval selon la route choisie
        ↓
8. Groq génère la réponse avec le contexte
        ↓
9. Réponse + sources retournées au frontend
        ↓
10. Historique chat sauvegardé en SQLite
```

---

## Schema SQLite

```
projects          — dossiers bâtiments
files             — fichiers uploadés par projet
chunks            — unités textuelles extraites (toutes sources)
chunk_embeddings  — virtual table sqlite-vec (vectors 384 dims)
chat_messages     — historique des conversations par projet
carbon_reports    — empreinte carbone par matériau (depuis IFC)
pipeline_runs     — lineage / audit log
```

---

## Routing sémantique

Le router est généré dynamiquement à partir du contenu ingéré :

- **vector_search** — questions sur observations, défauts, descriptions (→ chunks PDF/IFC)
- **sql_query** — questions sur métriques, surfaces, volumes, dates (→ SQLite direct)
- **carbon_summary** — questions sur empreinte carbone, CSRD, matériaux (→ carbon_reports)

Les utterances sont générées automatiquement à l'ingestion — pas de hardcoding.

---

## Séparation frontend / backend

Le frontend ne touche jamais à SQLite ni aux fichiers locaux.
Tout passe par l'API REST. Si on switche vers Streamlit, seul le frontend change.
