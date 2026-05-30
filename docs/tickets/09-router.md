# TICKET 09 — Semantic Router

## Objectif

Router chaque question utilisateur vers le bon outil de retrieval (vector search, SQL query, carbon summary) via similarité cosine — sans lib externe, sans utterances hardcodées.

## Fichiers à créer

- `backend/rag/router.py`

## Principe

```
Question utilisateur
        ↓
embed_text(question)
        ↓
cosine_similarity(question_vec, utterances_vecs par route)
        ↓
route avec score max → "vector_search" | "sql_query" | "carbon_summary"
```

## Génération des utterances

Les utterances sont générées automatiquement à l'ingestion selon les sources disponibles dans le projet :

- **vector_search** — générées depuis les chunks PDF/IFC (mots-clés fréquents, types de défauts détectés)
- **sql_query** — générées depuis les colonnes numériques détectées (surface, volume, année...)
- **carbon_summary** — générée seulement si un fichier IFC a été ingéré avec des données carbone

```python
def build_router(conn, project_id: str) -> SemanticRouter:
    # lit le contenu ingéré du projet
    # génère les utterances par route
    # embed les utterances
    # retourne un router prêt à l'emploi

def route(router: SemanticRouter, question: str) -> str:
    # retourne le nom de la route gagnante
    # fallback sur "vector_search" si score < threshold
```

## Classe `SemanticRouter`

```python
@dataclass
class Route:
    name: str
    utterances: list[str]
    embeddings: list[list[float]]  # pré-calculés

@dataclass
class SemanticRouter:
    routes: list[Route]
    threshold: float = 0.4

    def route(self, question: str) -> str: ...
```

## Documentation

- Docstring expliquant pourquoi on génère les utterances dynamiquement
- Commentaire sur le threshold et comment le tuner
- Commentaire sur le fallback strategy

## Test

`tests/unit/test_router.py` — vérifie que des questions typiques sont bien routées vers la bonne destination.

## Commit

```
feat: semantic router with dynamic utterance generation
```
