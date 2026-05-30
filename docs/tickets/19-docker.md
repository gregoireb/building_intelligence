# TICKET 19 — Docker + README final

## Objectif

Permettre de lancer tout le projet en une commande. Finaliser la documentation pour la soumission.

## Fichiers à créer / modifier

- `docker-compose.yml`
- `backend/Dockerfile`
- `frontend/Dockerfile`
- `README.md` — mise à jour finale avec screenshots

## `docker-compose.yml`

```yaml
services:
  backend:
    build: ./backend
    ports: ["8000:8000"]
    volumes:
      - ./data:/app/data      # persistence fichiers et DB
    env_file: .env

  frontend:
    build: ./frontend
    ports: ["5173:80"]
    depends_on: [backend]
```

## `backend/Dockerfile`

```dockerfile
FROM python:3.12-slim
# installer tesseract-ocr
# copier pyproject.toml + uv.lock
# uv sync --frozen
# CMD uvicorn main:app
```

## `frontend/Dockerfile`

```dockerfile
FROM node:20-alpine AS build
# npm install + npm run build

FROM nginx:alpine
# servir le dist/
```

## README final

Ajouter :
- Screenshot de l'interface chat
- Screenshot du dashboard carbone
- GIF de démo ou lien vidéo (2-3 min)
- Badge "runs with docker-compose"

## Documentation

- Section "Docker" dans le README avec `docker-compose up --build`
- Note sur la persistence des données (volume `./data`)

## Test

Vérifié manuellement que `docker-compose up --build` démarre les deux services sans erreur.

## Commit

```
chore: docker-compose setup and final README
```
