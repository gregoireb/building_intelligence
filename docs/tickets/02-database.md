# TICKET 02 — Database Schema

## Objectif

Définir et initialiser le schéma SQLite complet. Inclut la virtual table sqlite-vec pour la recherche vectorielle.

## Fichiers à créer

- `backend/db/database.py`

## Tables

```sql
projects          (id, name, description, address, created_at)
files             (id, project_id, filename, file_type, file_path, status, created_at)
chunks            (id, project_id, file_id, source_type, text, metadata JSON, created_at)
chunk_embeddings  (chunk_id, embedding float[384])  ← sqlite-vec virtual table
chat_messages     (id, project_id, role, content, sources JSON, created_at)
carbon_reports    (id, project_id, file_id, material, volume_m3, carbon_kgco2e, factor_source)
pipeline_runs     (id, project_id, file_id, status, chunk_count, error_msg, duration_ms, run_at)
```

## Fonctions à exposer

- `init_db()` — crée les tables si elles n'existent pas
- `get_connection()` — retourne une connexion avec sqlite-vec chargé
- Helpers insert/read pour chaque table principale

## Documentation

Docstring sur chaque fonction avec les paramètres, le retour et les effets de bord.

## Test

`tests/unit/test_database.py` — vérifie que `init_db()` crée bien toutes les tables et que les inserts/reads basiques fonctionnent.

## Commit

```
feat: sqlite schema with sqlite-vec virtual table
```
