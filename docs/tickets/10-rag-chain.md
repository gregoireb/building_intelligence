# TICKET 10 — RAG Chain

## Objectif

Assembler le retrieval et la génération : récupérer les chunks pertinents selon la route, construire le prompt, appeler Groq, retourner une réponse sourcée.

## Fichiers à créer

- `backend/rag/chain.py`

## Flux

```python
async def ask(
    question: str,
    project_id: str,
    conn: sqlite3.Connection,
    router: SemanticRouter,
) -> ChatResponse:

    # 1. Router → choisit la stratégie
    route = router.route(question)

    # 2. Retrieval selon la route
    if route == "vector_search":
        chunks = vector_search(conn, embed_text(question), project_id, top_k=5)
    elif route == "sql_query":
        chunks = sql_retrieve(conn, question, project_id)
    elif route == "carbon_summary":
        chunks = carbon_retrieve(conn, project_id)

    # 3. Prompt assembly
    context = build_context(chunks)
    prompt = build_prompt(question, context)

    # 4. Groq completion
    response = groq_client.chat.completions.create(...)

    # 5. Retour avec sources
    return ChatResponse(
        answer=response,
        sources=chunks,
        route_used=route,
    )
```

## Prompt system

```
Tu es un assistant technique spécialisé dans l'inspection de bâtiments.
Réponds uniquement à partir du contexte fourni.
Cite tes sources (numéro de page, étage, fichier).
Si tu ne sais pas, dis-le clairement.
```

## Documentation

- Docstring sur `ask()` avec les paramètres et le retour
- Commentaire sur le prompt system et pourquoi on contraint les sources
- Commentaire sur les limites du RAG (hallucinations possibles hors contexte)

## Test

`tests/unit/test_chain.py` — mock Groq client, vérifie que la réponse contient bien les sources et que le bon retriever est appelé selon la route.

## Commit

```
feat: RAG chain with Groq and sourced responses
```
