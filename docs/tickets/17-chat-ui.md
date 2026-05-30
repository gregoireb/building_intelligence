# TICKET 17 — Chat UI

## Objectif

Interface de chat par projet — l'inspecteur pose ses questions en langage naturel, les réponses sont sourcées et la route utilisée est visible.

## Fichiers à créer

- `frontend/src/components/Chat/Chat.tsx` — composant principal
- `frontend/src/components/Chat/MessageBubble.tsx` — bulle de message
- `frontend/src/components/Chat/SourceList.tsx` — sources citées
- `frontend/src/components/Chat/SuggestedQuestions.tsx` — questions suggérées

## `Chat.tsx`

- Historique des messages scrollable
- Champ de saisie + bouton envoyer
- Loading state pendant la génération
- Bouton vider l'historique

## `MessageBubble.tsx`

- Bulle utilisateur (droite) vs assistant (gauche)
- Pour les réponses assistant : badge indiquant la route utilisée (`vector_search` / `sql_query` / `carbon_summary`)
- Affichage des sources en accordéon sous la réponse

## `SourceList.tsx`

Pour chaque source :
- Nom du fichier
- Page (PDF) ou étage (IFC) ou ligne (CSV)
- Extrait du chunk (50 premiers mots)
- Score de similarité

## `SuggestedQuestions.tsx`

3-4 questions suggérées affichées au démarrage du chat (avant le premier message) :
- Générées depuis l'API selon les fichiers ingérés du projet
- Click → remplit le champ de saisie

## Documentation

- Commentaire sur le badge route_used et sa valeur pédagogique (montre la transparence du système)

## Test

Pas de test — vérifié manuellement avec le projet de démo.

## Commit

```
feat: RAG chat interface with sourced responses
```
