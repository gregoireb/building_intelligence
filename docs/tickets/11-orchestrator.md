# TICKET 11 — Pipeline Orchestrator

## Objectif

Coordonner l'ingestion complète d'un fichier : détection type → connecteur → chunks → embeddings → stockage → log. Tourne en arrière-plan (asyncio), le frontend poll le statut.

## Fichiers à créer

- `backend/pipeline/orchestrator.py`

## Flux

```python
async def ingest_file(
    project_id: str,
    file_id: str,
    file_path: Path,
    conn: sqlite3.Connection,
) -> PipelineRun:

    # 1. Détecter le type de fichier
    source_type = detect_file_type(file_path)

    # 2. Choisir le connecteur
    connector = get_connector(source_type, file_path)

    # 3. Extraction
    result = connector.run()  # extract → validate → to_chunks

    # 4. Embedding batch
    chunks_with_embeddings = embed_chunks(result.chunks)

    # 5. Stockage SQLite
    insert_chunks(conn, chunks_with_embeddings, project_id, file_id)
    store_embeddings(conn, chunks_with_embeddings)

    # 6. Carbon report si IFC
    if source_type == SourceType.IFC:
        insert_carbon_report(conn, project_id, file_id, result.raw_data)

    # 7. Log pipeline_run
    log_pipeline_run(conn, result, project_id, file_id, duration_ms)

    # 8. Rebuild router pour le projet
    rebuild_router(conn, project_id)
```

## Gestion erreurs

- Si un connecteur échoue → status `FAILED`, log l'erreur, ne bloque pas les autres fichiers
- Si validation partielle → status `PARTIAL`, chunks valides quand même insérés
- Timeout configurable

## Documentation

- Docstring sur `ingest_file()` avec le flux complet
- Commentaire sur le pattern async et pourquoi (pipeline peut prendre 10-30s)
- Commentaire sur le rebuild router après ingestion

## Test

`tests/integration/test_orchestrator.py` — test end-to-end avec un PDF synthétique, vérifie que les chunks sont bien en DB après ingestion.

## Commit

```
feat: async pipeline orchestrator
```
