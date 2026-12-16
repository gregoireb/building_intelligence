# Database: migrations and roles

Implements steps 2 and 3 of the [ADR implementation plan](adr/README.md): a plain-SQL migration
runner ([ADR 0003](adr/0003-module-registry.md#migrations)) and split database roles
([ADR 0001](adr/0001-multi-tenancy-and-data-isolation.md)).

## Roles

| Role | Attributes | Used by | Setting |
|---|---|---|---|
| `POSTGRES_USER` (`building`) | superuser | administration, role provisioning, tests, eval harness | `TEST_DATABASE_URL`, `EVAL_DATABASE_URL` |
| `bi_owner` | `NOSUPERUSER NOBYPASSRLS`, owns every table | migrations | `DATABASE_MIGRATION_URL` |
| `bi_app` | `NOSUPERUSER NOBYPASSRLS`, `SELECT/INSERT/UPDATE/DELETE` on tables, `USAGE/SELECT` on sequences | API and background jobs | `DATABASE_URL` |

Row-level security (plan step 7) never applies to superusers or `BYPASSRLS` roles, and only
applies to a table owner with `FORCE ROW LEVEL SECURITY`. The API therefore refuses to start when
its `DATABASE_URL` role is a superuser, has `BYPASSRLS` (directly or through a role it is a member
of) or owns application tables (`backend/db/bootstrap.py`). `DB_ALLOW_PRIVILEGED_RUNTIME_ROLE=true`
disables the guard; do not use it outside throw-away setups (the test suite does not need it).

The roles and grants are defined once, in [`backend/db/roles.sql`](../backend/db/roles.sql)
(idempotent, run as a superuser connected to the application database). It:

- creates or updates both roles (`LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`) and sets
  their passwords, refusing to touch a role that is a superuser or has `BYPASSRLS`;
- creates the `vector` extension (not a trusted extension: only a superuser can create it);
- grants `USAGE, CREATE` on schema `public` to the owner and `USAGE` only to the app role;
- transfers ownership of existing relations and functions in `public` to the owner (extension
  members excepted): this adopts databases created by the former `init_db()`;
- grants DML on existing tables and sequences to the app role, plus `ALTER DEFAULT PRIVILEGES
  FOR ROLE bi_owner` so tables and sequences created by future migrations are granted
  automatically;
- keeps `schema_migrations` read-only for the app role.

A break-glass `bi_ops BYPASSRLS` role (ADR 0001) is not created yet.

## Migrations

```
backend/db/migrations/<module_key>/NNNN_<snake_case_name>.sql
```

- `backend/db/migrate.py` applies modules in `MIGRATION_SOURCES` order (`core` first), files in
  version order, each file in its own transaction together with its row in
  `schema_migrations(module_key, version, name, checksum, applied_at)`.
- A session advisory lock serializes concurrent runners (several replicas starting with
  `apply`, a CLI run during a deploy); state is re-read after the lock is taken.
- The SHA-256 checksum of each applied file is stored. Editing an applied migration makes both
  `upgrade` and the API startup fail: never edit, add a new migration.
- `{{EMBEDDING_DIM}}` is replaced by the dimension of `EMBEDDING_MODEL` at apply time (the
  checksum covers the file as written).
- Statements that cannot run in a transaction (`CREATE INDEX CONCURRENTLY`) are not supported yet.
- `core/0001_baseline` is the DDL formerly run by `init_db()`, `core/0002` the AI Act
  `chat_messages.provenance` column. Both use `IF NOT EXISTS`, so on a database built by
  `init_db()` they are no-ops that only get recorded.
- Module migrations (ADR 0003, plan step 14): add a `MigrationSource(key, directory)` to
  `MIGRATION_SOURCES` (the directory may live under `backend/modules/<key>/migrations`). Every
  new table must be tenant-owned with RLS once step 7 lands.

CLI, from the repository root (or `backend/` with `PYTHONPATH=..`):

```bash
uv run --project backend python -m backend.db.migrate status    # exit 1 unless up to date
uv run --project backend python -m backend.db.migrate upgrade   # as DATABASE_MIGRATION_URL
# --database-url URL overrides the connection string
```

### At startup

`DB_MIGRATE_ON_STARTUP`:

- `verify` (default, production): the API checks that every migration is applied unchanged and
  refuses to start otherwise. Run `python -m backend.db.migrate upgrade` as a deploy step.
- `apply` (local development; the Compose stack sets it): pending migrations are applied with
  `DATABASE_MIGRATION_URL` first, then verified.

Startup then checks the runtime-role guard, DML privileges of the app role on every
application table, and the stored embedding dimension.

## Fresh setup (Docker Compose)

On the first start of an empty `pgdata` volume, `docker/db/initdb.d/10-bi-roles.sh` runs
`roles.sql` with `BI_OWNER_USER`/`BI_OWNER_PASSWORD` and `BI_APP_USER`/`BI_APP_PASSWORD` from
`.env` (see `.env.example`). The backend container connects as `bi_app` and migrates as
`bi_owner`. Passwords must be URL-safe or percent-encoded in the URLs.

Init scripts only run on an empty volume; changing the `BI_*` values later requires running the
provisioning step below again.

## Existing setups (database created as `building` by `init_db()`)

Data is kept: the schema is adopted, not recreated. With the database container running:

1. Update `.env` from `.env.example`:

   ```bash
   BI_OWNER_PASSWORD=<owner password>
   BI_APP_PASSWORD=<app password>
   DATABASE_URL=postgresql://bi_app:<app password>@localhost:5442/building_intelligence
   DATABASE_MIGRATION_URL=postgresql://bi_owner:<owner password>@localhost:5442/building_intelligence
   DB_MIGRATE_ON_STARTUP=apply
   # Tests and eval need the superuser:
   TEST_DATABASE_URL=postgresql://building:building@localhost:5442/building_intelligence
   EVAL_DATABASE_URL=postgresql://building:building@localhost:5442/building_intelligence
   ```

2. Create the roles, transfer ownership and grant privileges (role names and passwords are read
   from `DATABASE_MIGRATION_URL` and `DATABASE_URL`):

   ```bash
   cd backend
   PYTHONPATH=.. uv run python -m backend.db.roles \
     --admin-url postgresql://building:building@localhost:5442/building_intelligence
   ```

   Without a host Python environment, run the Compose init script by hand. Recreating the `db`
   container (same volume, data kept) gives it the new mounts and the `BI_*` variables:

   ```bash
   docker compose up -d db
   docker compose exec db /docker-entrypoint-initdb.d/10-bi-roles.sh
   ```

3. Record the baseline (no-op DDL on this database) and check:

   ```bash
   PYTHONPATH=.. uv run python -m backend.db.migrate upgrade
   PYTHONPATH=.. uv run python -m backend.db.migrate status
   ```

   With `DB_MIGRATE_ON_STARTUP=apply` the API would also do this at startup, but step 2 must
   come first: `bi_owner` cannot alter tables still owned by `building`.

4. Start the backend: it now runs as `bi_app`. If it was started by Compose, recreate it
   (`docker compose up -d --build backend`): Compose builds its URLs from the `BI_*` values.

Step 2 is idempotent (re-run it to rotate passwords). To roll back, point `DATABASE_URL` at the
superuser again and set `DB_ALLOW_PRIVILEGED_RUNTIME_ROLE=true` temporarily.

## Tests and eval harness

- `tests/conftest.py` creates two roles per test session (`bi_test_<random>_owner` / `_app`,
  dropped at the end), a throw-away database per test provisioned with `roles.sql`, runs the
  migrations as the owner and points `settings.DATABASE_URL` to the app role, so the suite runs
  as a `NOSUPERUSER NOBYPASSRLS` role like production. `TEST_DATABASE_URL` (environment or
  `.env`, falling back to `DATABASE_URL`) must be a superuser. The `empty_database` fixture gives
  an unmigrated database with both URLs.
- The eval harness (`python -m backend.eval run`) creates its throw-away database on
  `--database-url`, `EVAL_DATABASE_URL`, `DATABASE_MIGRATION_URL` or `DATABASE_URL` (first set)
  and migrates it with that same role, which needs `CREATEDB` and the right to create the
  `vector` extension (the superuser locally).
