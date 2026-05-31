# TICKET 12 — Pydantic Schemas

## Objectif

Définir tous les schémas de l'API avec Pydantic v2. Contrat clair entre frontend et backend — le frontend sait exactement ce qu'il reçoit.

## Fichiers à créer

- `backend/api/schemas/project.py`
- `backend/api/schemas/file.py`
- `backend/api/schemas/chat.py`
- `backend/api/schemas/carbon.py`

## Schemas par fichier

### `project.py`
```python
ProjectCreate    (name, description, address)
ProjectResponse  (id, name, description, address, created_at, file_count)
```

### `file.py`
```python
FileResponse     (id, project_id, filename, file_type, status, created_at)
PipelineStatus   (file_id, status, chunk_count, error_msg, run_at)
```

### `chat.py`
```python
ChatRequest      (question: str)
SourceChunk      (text, source_type, source_id, page, storey, score)
ChatResponse     (answer, sources: list[SourceChunk], route_used, created_at)
ChatMessage      (id, role, content, sources, created_at)
```

### `carbon.py`
```python
CarbonRow        (material, volume_m3, carbon_kgco2e, factor_source)
CarbonSummary    (project_id, total_kgco2e, rows: list[CarbonRow], disclaimer)
```

## Documentation

- Docstring sur chaque classe avec description du cas d'usage
- `Field(description=...)` sur les champs non évidents
- Le `disclaimer` dans `CarbonSummary` est une string fixe expliquant les limites

## Test

Pas de test unitaire — les schémas sont validés implicitement par les tests des routes (ticket 13).

## Commit

```
feat: pydantic v2 API schemas
```
