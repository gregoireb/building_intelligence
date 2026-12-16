# Contributing to Building Intelligence

Thanks for your interest in the project! Bug reports, feature ideas and pull requests are all welcome.

## Getting started

1. Fork the repository and create a branch from `main`.
2. Follow the setup in the [README](README.md#getting-started) (backend with `uv`, frontend with `npm`).
3. Copy `.env.example` to `.env` and set `MISTRAL_API_KEY` (or switch `LLM_PROVIDER` to `anthropic`).
4. Start PostgreSQL: `docker compose up -d db`.

## Development guidelines

### Backend (Python 3.12, FastAPI)

- Manage dependencies with `uv` only: `uv add <package>`. Do not use `pip install`.
- All configuration lives in `backend/core/config.py` (`pydantic-settings`). Never hardcode values or secrets elsewhere.
- Business logic stays in the backend; the frontend only calls the REST API (`/api/v1/...`).

### Frontend (React 18, Vite, TypeScript, Tailwind)

- All HTTP calls go through `frontend/src/services/api.ts`.
- Components render; services fetch. No business logic in components.
- Run `npm run lint` and `npm run build` before opening a PR.

### Adding a data source

Implement a new connector extending `DataConnector` in `backend/pipeline/connectors/base.py`:

```python
class MyConnector(DataConnector):
    source_type = SourceType.XXX

    def extract(self) -> dict: ...
    def validate(self, raw) -> ValidationReport: ...
    def to_chunks(self, raw) -> list[Chunk]: ...
```

Nothing else in the pipeline needs to change.

## Tests

Tests need a running PostgreSQL + pgvector server (`docker compose up -d db`); each test creates and drops its own database.

```bash
cd backend
uv sync --extra dev
uv run pytest ../tests
```

Please add or update tests for any behaviour you change.

## Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/):

```
feat: short description
fix: short description
docs: short description
chore: short description
test: short description
refactor: short description
```

Keep one logical change per commit.

## Reporting issues

Open a GitHub issue with steps to reproduce, expected and actual behaviour, and your environment (OS, Python/Node versions, Docker or local). Never include API keys or real inspection data.

## License

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).
