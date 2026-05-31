# TICKET 13 — API Routes

## Objectif

Exposer toute la logique backend via REST. Le frontend ne fait qu'appeler ces endpoints — aucune logique métier côté client.

## Fichiers à créer

- `backend/api/routes/projects.py`
- `backend/api/routes/files.py`
- `backend/api/routes/chat.py`
- `backend/api/routes/carbon.py`
- `backend/main.py`

## Endpoints

### Projects
```
GET    /api/v1/projects              liste tous les projets
POST   /api/v1/projects              crée un projet
GET    /api/v1/projects/{id}         détail d'un projet
DELETE /api/v1/projects/{id}         supprime projet + fichiers + chunks
```

### Files
```
POST   /api/v1/projects/{id}/files   upload un fichier → déclenche pipeline
GET    /api/v1/projects/{id}/files   liste les fichiers du projet
GET    /api/v1/projects/{id}/files/{file_id}/status   statut pipeline
DELETE /api/v1/projects/{id}/files/{file_id}          supprime un fichier
```

### Chat
```
POST   /api/v1/projects/{id}/chat    pose une question → réponse RAG
GET    /api/v1/projects/{id}/chat    historique des messages
DELETE /api/v1/projects/{id}/chat    vide l'historique
```

### Carbon
```
GET    /api/v1/projects/{id}/carbon  résumé CSRD / empreinte carbone
```

### Main
```python
# backend/main.py
app = FastAPI(title="Building Intelligence API")
# CORS depuis config
# lifespan : init_db(), load_model() au démarrage
# include_router pour chaque module
# GET /health → {"status": "ok"}
```

## Documentation

- Docstring sur chaque endpoint avec description, paramètres, réponse
- Tags OpenAPI par domaine (projects, files, chat, carbon)
- `/docs` Swagger auto-généré par FastAPI

## Test

`tests/integration/test_api.py` — avec `httpx.AsyncClient`, teste les endpoints CRUD projets et l'upload d'un fichier simple.

## Commit

```
feat: FastAPI routes (projects, files, chat, carbon)
```
