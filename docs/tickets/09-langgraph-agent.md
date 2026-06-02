# TICKET 09 - Tool-Calling Agent

## Objectif

Remplacer le router/nodes custom par un agent tool-calling plus flexible pour les questions multi-intent.

## Implémentation

- `langchain.agents.create_agent` comme orchestrateur principal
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
- Le runtime d'agent repose toujours sur LangGraph sous le capot, mais le code de l'application n'utilise plus directement `langgraph.prebuilt.create_react_agent`.
- Permet des questions multi-intent (ex: defects + carbon)

## Commit

Historique initial: `feat: langgraph react tool-calling agent for rag chain`
