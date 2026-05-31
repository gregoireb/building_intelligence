# TICKET 08 — Embedder

## Objectif

Transformer les chunks textuels en vecteurs 384 dimensions et les stocker dans sqlite-vec pour la recherche sémantique.

## Fichiers à créer

- `backend/rag/embedder.py`

## Fonctions

```python
def load_model() -> SentenceTransformer:
    # charge all-MiniLM-L6-v2, singleton (chargé une seule fois au démarrage)

def embed_text(text: str) -> list[float]:
    # embed une seule phrase (pour les queries)

def embed_chunks(chunks: list[Chunk]) -> list[Chunk]:
    # batch embedding, retourne les chunks avec .embedding rempli

def store_embeddings(conn, chunks: list[Chunk]) -> int:
    # insert dans chunk_embeddings via sqlite-vec, retourne nb insérés
```

## Détails

- Modèle chargé en singleton au démarrage FastAPI (lifespan)
- Batch size configurable depuis `config.py`
- Normalisation L2 des vecteurs avant stockage
- Gestion des erreurs si sqlite-vec non disponible (log warning, continue sans vectors)

## Documentation

- Docstring sur le choix du modèle `all-MiniLM-L6-v2` (taille/performance, 384 dims, multilingue)
- Commentaire sur le singleton pattern et pourquoi (coût de chargement ~500ms)
- Commentaire sur la normalisation L2

## Test

`tests/unit/test_embedder.py` — vérifie que `embed_text` retourne un vecteur de 384 dims et que deux phrases similaires ont une similarité cosine > 0.7.

## Commit

```
feat: embedder with sentence-transformers and sqlite-vec storage
```
