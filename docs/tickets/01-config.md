# TICKET 01 — Backend Config

## Objectif

Centraliser toute la configuration dans `backend/core/config.py` via `pydantic-settings`. Aucun autre fichier ne hardcode une valeur — tout importe depuis ici.

## Fichiers à créer

- `backend/core/config.py`

## Ce que ça contient

- Chemins (DB, fichiers projets)
- Clés API (GROQ_API_KEY)
- Paramètres modèles (GROQ_MODEL, EMBEDDING_MODEL, EMBEDDING_DIM)
- Paramètres OCR (seuil qualité, DPI, langue)
- Paramètres chunking (CHUNK_SIZE, CHUNK_OVERLAP)
- ICE Database factors (dict matériau → kgCO2e/kg)
- Taxonomie défauts normalisée
- CORS origins, host, port

## Docstring attendue

Chaque variable doit avoir un commentaire inline expliquant son rôle et son impact.

## Test

Pas de test unitaire — vérification manuelle que `uv run python -c "from backend.core.config import settings; print(settings)"` fonctionne sans erreur.

## Commit

```
feat: backend config with pydantic-settings
```
