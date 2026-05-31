# TICKET 09 - LangGraph Tool-Calling Agent

## Objectif

Remplacer le router/nodes custom par un agent ReAct LangGraph base sur tool-calling.

## Implémentation

- `create_react_agent` comme orchestrateur principal
- Outils exposes au LLM:
  - `vector_search`
  - `sql_query`
  - `carbon_summary`
- Le LLM choisit un ou plusieurs outils selon la question
- Boucle raisonnement -> outil -> observation -> raisonnement -> reponse

## Fichier principal

- `backend/rag/chain.py`

## Notes

- Compatible Groq via `langchain-groq`
- Permet des questions multi-intent (ex: defects + carbon)

## Commit

`feat: langgraph react tool-calling agent for rag chain`
