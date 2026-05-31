# Change Request — SQLite Persistence via Docker Volume

## Motivation
Without persistence, container restart/redeploy wipes DB and uploaded files. Demo requires durable data.

## Required Changes

1. `docker-compose.yml` volume mount  
Persist app data on host.

```yaml
services:
  backend:
    volumes:
      - ./data:/app/data
```

2. Path resolution in `backend/core/paths.py`  
Ensure DB and project files resolve under `DATA_DIR`, working both locally and in container.

```python
DB_PATH = DATA_DIR / "building_intelligence.sqlite3"
PROJECT_FILES_DIR = DATA_DIR / "projects"
```

3. `backend/Dockerfile` data directory  
Ensure data path exists in image:

```dockerfile
RUN mkdir -p /app/data/projects
```

4. DB initialization at startup (`backend/main.py`)  
Run `init_db()` in FastAPI lifespan before serving requests.

```python
from contextlib import asynccontextmanager
from backend.db.database import init_db

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield
```

5. `.gitignore` runtime data exclusions  
Ignore mutable runtime data while keeping sample assets.

```gitignore
data/projects/
data/*.sqlite3
!data/.gitkeep
!data/samples/
```

6. `data/.gitkeep`  
Commit an empty marker file so `data/` exists on fresh clone.

## Notes
- This CR intentionally owns DB startup initialization to avoid duplication with other CRs.

## Acceptance Criteria

- `docker-compose up` starts with no volume errors.
- SQLite file appears at `data/building_intelligence.sqlite3` after first request.
- Required tables exist after startup.
- Restarting containers keeps projects/files/chunks/chat data.
- Uploaded files persist in `data/projects/`.
- `data/projects/` and `data/*.sqlite3` are not committed.
- `data/samples/` remains committed.
- Local non-Docker run still resolves paths correctly.
