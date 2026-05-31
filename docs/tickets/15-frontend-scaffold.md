# TICKET 15 — Frontend Scaffold

## Objectif

Initialiser le projet React avec Vite, TypeScript, Tailwind et React Query. Poser la structure de base et le client HTTP.

## Commandes

```bash
cd frontend
npm create vite@latest . -- --template react-ts
npm install
npm install -D tailwindcss postcss autoprefixer
npm install @tanstack/react-query react-router-dom axios
npx tailwindcss init -p
```

## Fichiers à créer / configurer

- `frontend/src/services/api.ts` — client axios + toutes les fonctions fetch
- `frontend/src/types/index.ts` — types TypeScript miroir des schemas Pydantic
- `frontend/src/App.tsx` — router React avec routes principales
- `frontend/src/main.tsx` — QueryClientProvider + RouterProvider
- `frontend/src/components/layout/Layout.tsx` — sidebar + main area

## `api.ts` — fonctions exposées

```typescript
// Projects
getProjects()
createProject(data)
getProject(id)
deleteProject(id)

// Files
uploadFile(projectId, file)
getFiles(projectId)
getFileStatus(projectId, fileId)

// Chat
sendMessage(projectId, question)
getChatHistory(projectId)
clearChat(projectId)

// Carbon
getCarbonSummary(projectId)
```

## Layout

```
┌─────────────┬──────────────────────────────┐
│   Sidebar   │        Main content           │
│             │                               │
│  Projets    │  (Projects / Chat / Carbon)   │
│  ─────────  │                               │
│  + Nouveau  │                               │
└─────────────┴──────────────────────────────┘
```

## Documentation

- Commentaire dans `api.ts` sur la base URL (depuis `.env` Vite : `VITE_API_URL`)
- Commentaire sur pourquoi tout passe par `api.ts` (un seul endroit à changer si l'URL change)

## Test

Pas de test frontend — vérifié manuellement que `npm run dev` démarre sans erreur et que le layout s'affiche.

## Commit

```
feat: React + Vite + Tailwind frontend scaffold
```
