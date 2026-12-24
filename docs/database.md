# Database: migrations, roles and tenancy

Implements steps 2-9 of the [ADR implementation plan](adr/README.md): a plain-SQL migration
runner ([ADR 0003](adr/0003-module-registry.md#migrations)), split database roles and
multi-tenancy with row-level security ([ADR 0001](adr/0001-multi-tenancy-and-data-isolation.md)).

## Roles

| Role | Attributes | Used by | Setting |
|---|---|---|---|
| `POSTGRES_USER` (`building`) | superuser | administration, role provisioning, tests, eval harness | `TEST_DATABASE_URL`, `EVAL_DATABASE_URL` |
| `bi_owner` | `NOSUPERUSER NOBYPASSRLS`, owns every table | migrations | `DATABASE_MIGRATION_URL` |
| `bi_app` | `NOSUPERUSER NOBYPASSRLS`, `SELECT/INSERT/UPDATE/DELETE` on tables, `USAGE/SELECT` on sequences | API and background jobs | `DATABASE_URL` |
| `bi_ops` | `NOLOGIN NOSUPERUSER NOBYPASSRLS`, fixed name, cluster-wide; DML on tenant tables, read on the registry, append to `ops_access_log` | break-glass operator access, granted to named login roles | - (see [Break-glass access](#break-glass-access)) |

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
- keeps `schema_migrations` and `tenants` read-only for the app role (the tenant registry is
  managed with the owner role, see [Tenancy](#tenancy)), `audit_events` append-only, and the
  local-account credential tables, `tenant_identities` and `ops_access_log` private (no
  privilege; `EXECUTE` on the `local_auth_*` and `tenant_lookup_*` functions instead);
- creates the break-glass role `bi_ops` if missing (`NOLOGIN NOBYPASSRLS`; concurrent runs on the
  same server tolerated, attributes reset only when they drifted), refuses to continue if the
  owner or app role is a member of it, and grants it DML on the RLS-forced tenant tables (except
  rewriting `audit_events`), `SELECT` on `tenants` / `tenant_identities`, `SELECT, INSERT` on
  `ops_access_log` and `EXECUTE` on `ops_break_glass_begin` / `_end`. It has no privilege on
  shared tables without RLS (`users`, credentials). Re-run it after migrations that add tenant
  tables so `bi_ops` can reach them (migration `0015` grants the tables existing at that time).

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
- `core/0003_tenancy` (tenant registry, users, `tenant_id` everywhere with backfill to the
  `default` tenant, composite foreign keys), `core/0004_row_level_security`,
  `core/0005_file_storage_key`: see [Tenancy](#tenancy). `core/0006`/`0007`: RBAC and the audit
  log; `core/0008_local_accounts`: local password accounts (private credential tables, functions,
  `tenant_invitations`); `core/0009_local_mfa`: MFA of local accounts (private TOTP, recovery-code
  and challenge tables, session `amr`, `tenant_security_policies`); `core/0010_auth_sessions_housekeeping`: session client metadata
  (User-Agent, truncated IP prefix) and the session listing/revocation and purge functions; `core/0011_tenant_display_names`: tenant display names (trigger
  defaulting `name` to the slug, `tenant_set_name()`); `core/0012_tenant_modules`: per-tenant module
  enablement ([modules.md](modules.md)). `core/0013_file_content_hash`: `files.sha256`, the
  SHA-256 of the stored bytes computed at upload (answer provenance bundles; NULL for older rows).
  `core/0014_licensed_corpora`: tenant-owned licensed corpora (`corpora`, `project_corpora`,
  `corpus_files`, `corpus_chunks`, `corpus_chunk_embeddings`, see [modules.md](modules.md#licensed-corpora)).
- `core/0015_rls_hardening`: tenant registry RLS and `tenant_lookup_*` functions, break-glass
  `bi_ops` policies and `ops_access_log`, project-membership policies; see
  [Tenant registry](#tenant-registry), [Project membership](#project-membership) and
  [Break-glass access](#break-glass-access).
- `core/0016_audit_retention`, `core/0017_auth_followups`: see [Audit log retention](#audit-log-retention)
  and [authentication.md](authentication.md).
- `core/0018_emission_factors`: tenant emission-factor library (`emission_factor_datasets`,
  `emission_factors`) and the quantity / provenance columns of `carbon_reports`
  ([modules.md](modules.md#emission-factor-library)). Carbon figures computed with the former
  built-in factors are cleared (rows back to `pending`, quantities kept) and removed from the
  text and metadata of IFC chunks (their embeddings are not recomputed).
- Module migrations (ADR 0003, plan step 14): add a `MigrationSource(key, directory)` to
  `MIGRATION_SOURCES` (the directory may live under `backend/modules/<key>/migrations`). Every
  new table must be tenant-owned: `tenant_id uuid NOT NULL DEFAULT app_current_tenant()`, RLS
  enabled + forced with the `tenant_isolation` and `ops_break_glass` policies (copy `core/0004`
  and `core/0015`), and listed in `TENANT_TABLE_NAMES`; a table carrying `project_id` also gets
  the RESTRICTIVE `project_access` policy and is listed in `PROJECT_SCOPED_TABLE_NAMES`.
  `tests/integration/test_row_level_security.py` fails otherwise. A migration that reads or
  writes project rows sets `app.all_projects_reason` (transaction-local) like `tenant_tx` does.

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

Startup then checks the runtime-role guard (no superuser, no `BYPASSRLS`, no membership in
`bi_ops`), DML privileges of the app role on every application table (and that it cannot write
the tenant registry nor touch the private tables), the stored embedding dimension,
and, in dev mode, that `AUTH_DEV_TENANT` exists (created with the owner role when
`DB_MIGRATE_ON_STARTUP=apply`).

## Tenancy

Shared schema, `tenant_id` on every tenant-owned row, PostgreSQL row-level security
([ADR 0001](adr/0001-multi-tenancy-and-data-isolation.md)).

### Tables

| Table | Scope | Notes |
|---|---|---|
| `tenants` | shared, read-only for `bi_app`, RLS (not forced): `bi_app` sees only the row of `app_current_tenant()` | `id uuid`, `slug` (`^[a-z0-9][a-z0-9-]{0,61}[a-z0-9]$`, used in `X-Tenant` and `AUTH_DEV_TENANT`), `name` (display name, 1-200 characters, defaults to the slug, migration `0011`), `status` `active`/`suspended`. Migration `0003` creates `default`. A tenant admin renames their own tenant through the `SECURITY DEFINER` function `tenant_set_name(name)`, which only updates the row of `app_current_tenant()` (not executable by `PUBLIC`). |
| `tenant_identities` | shared, **no privilege for `bi_app`** (`0015`) | `(issuer, external_id) -> tenant_id`: maps the token tenant claim of an issuer (Entra `tid`, Keycloak organization, ...) to a tenant. Read through `tenant_lookup_by_identity`. |
| `ops_access_log` | shared, **no privilege for `bi_app`**, append-only | Migration `0015`: break-glass windows of `bi_ops` (login role, acting role, backend pid, client address, reason, expiry, end). |
| `users`, `user_identities` | shared, no tenant data | JIT-provisioned on the first request: `(issuer, subject) -> user`. A local password account is one identity under `LOCAL_AUTH_ISSUER` (subject = user id) plus a credential. |
| `local_credentials`, `refresh_token_families`, `refresh_tokens`, `password_reset_tokens` | shared, **no privilege for `bi_app`** | Migration `0008` ([local accounts](authentication.md#local-accounts)): argon2id hash and lockout counters, refresh token families (SHA-256 of rotating tokens, revocation; `0010` adds `user_agent` and the truncated `ip_prefix`), reset tokens. Reached only through the `SECURITY DEFINER` functions `local_auth_*` (owner, not executable by `PUBLIC`); startup and `roles.sql` enforce the grants. |
| `local_mfa_totp`, `local_mfa_recovery_codes`, `local_mfa_challenges` | shared, **no privilege for `bi_app`** | Migration `0009` ([MFA](authentication.md#mfa-for-local-accounts)): TOTP secret (AES-256-GCM ciphertext, encrypted by the application, last accepted time step), SHA-256 of recovery codes, SHA-256 of login challenges (attempts, expiry). Same `local_auth_*` function-only access as `0008`. `refresh_token_families.amr` records the methods of each session. |
| `local_email_outbox` | shared, **no privilege for `bi_app`** | Migration `0017` ([email retry queue](authentication.md#email-retry-queue)): emails whose delivery failed, payload AES-256-GCM encrypted by the application, attempts, next attempt, expiry (never beyond the link's). `local_auth_email_*` function-only access. |
| `local_webauthn_credentials` | shared, **no privilege for `bi_app`** | Migration `0017` ([passkeys](authentication.md#passkeys-webauthn)): WebAuthn credential id, COSE public key, signature counter, transports, name, backed-up flag. `local_auth_webauthn_*` function-only access. |
| `projects`, `files`, `chunks`, `chunk_embeddings`, `chat_messages`, `carbon_reports`, `pipeline_runs` | tenant-owned, RLS forced, **project membership** (`0015`) | `tenant_id uuid NOT NULL DEFAULT app_current_tenant()`; `projects.created_by`, `files.uploaded_by`, `chat_messages.user_id` default to `app_current_user()`. See [Project membership](#project-membership). |
| `tenant_memberships`, `project_memberships`, `tenant_role_mappings` | tenant-owned, RLS forced | RBAC (ADR 0002, migration `0006`): `(tenant, user) -> tenant_role, can_create_projects, managed_by app/idp, status`; `(tenant, project, user) -> project_role` with composite FKs to `projects` and `tenant_memberships`; `(tenant, idp_value) -> tenant_role`. `0006` makes existing project creators project managers. See [authentication.md](authentication.md#roles-and-permissions). |
| `tenant_invitations` | tenant-owned, RLS forced | Migration `0008`: invitations of local accounts (email, tenant role, SHA-256 of the one-time token, expiry, accepted/revoked). |
| `tenant_modules` | tenant-owned, RLS forced | Migration `0012` ([modules.md](modules.md)): `(tenant, module_key) -> enabled, settings`. No row: the module's `default_enabled`; existing tenants get explicit `carbon` / `cadastre` rows. |
| `tenant_security_policies` | tenant-owned, RLS forced | Migration `0009`: one row per tenant (`tenant_id` primary key), `mfa_required` for local accounts, `updated_by`/`updated_at`. |
| `corpora`, `project_corpora`, `corpus_files`, `corpus_chunks`, `corpus_chunk_embeddings` | tenant-owned, RLS forced | Migration `0014` ([licensed corpora](modules.md#licensed-corpora)): corpus + licence metadata, per-project enablement, documents (`storage_key` bound to tenant and corpus), chunks (ids from the `chunks` sequence) and vectors (`tenant_id`, `corpus_id` denormalized, own HNSW index). |
| `emission_factor_datasets`, `emission_factors` | tenant-owned, RLS forced | Migration `0018` ([emission-factor library](modules.md#emission-factor-library)): datasets the tenant is licensed to use (publisher, version, licence, `commercial_use_allowed`, validity, status) and their factors (material key, aliases, declared unit, kgCO2e per unit, lifecycle modules, module D apart, data-quality tier, density, EPD reference). Factors cascade from their dataset; `carbon_reports.factor_id` / `dataset_id` are set to NULL when a factor or dataset is deleted (the name/version/licence snapshot stays on the row). No seed data. |
| `audit_events` | tenant-owned, RLS forced, **append-only** | Migration `0007`. `bi_app` has `INSERT`/`SELECT` only (startup check); a trigger refuses `UPDATE`/`DELETE`/`TRUNCATE` for every role, the owner included, except deletions by the retention function `audit_events_purge` (`0016`). |
| `tenant_audit_settings` | tenant-owned, RLS forced | Migration `0016`: the tenant's audit retention in days (no row: `AUDIT_RETENTION_DEFAULT_DAYS`). |

Children reference their project with composite foreign keys `(tenant_id, project_id) ->
projects(tenant_id, id)` (and `(tenant_id, file_id)`, `(tenant_id, project_id, chunk_id)` for
embeddings), so a row can never point at another tenant's parent even if RLS were off.
`chunk_embeddings` carries `tenant_id` and `project_id` (copied from its chunk) so vector search
filters without a join. Indexes lead with `tenant_id`.

### Row-level security and `tenant_tx`

Every tenant-owned table has `ENABLE` + `FORCE ROW LEVEL SECURITY` and one policy
`tenant_isolation ... USING (tenant_id = app_current_tenant()) WITH CHECK (same)`.
`app_current_tenant()` reads the transaction-local setting `app.tenant_id` and returns `NULL` when
unset: **no tenant, no rows** (and no writes). The owner role is subject to RLS too.

Application code runs tenant work in short transactions (`backend/db/tenancy.py`):

```python
with tenant_tx(conn, tenant):            # BEGIN; set_config('app.tenant_id', ..., true)
    project = get_project(conn, project_id)
# COMMIT: the setting is gone, a pooled connection cannot leak it
```

- `tenant` is a `TenantContext` (resolved per request by `get_tenant_context`, passed explicitly
  to background jobs); `tenant_tx` refuses nested use and anything that is not a `TenantContext`.
- No transaction is held during LLM calls, embedding computation or file parsing: routes and the
  ingestion orchestrator read in one transaction, compute outside, write in another.
- Agent tools use `tenant_tx(read_only=True, statement_timeout_ms=AGENT_TOOL_STATEMENT_TIMEOUT_MS)`.
- `tenant_tx` also sets `app.user_id` (from `TenantContext.user_id`) and
  `app.all_projects_reason` (from `TenantContext.all_projects`), read by the project-membership
  policies below.

Every tenant-owned table also has a permissive `ops_break_glass` policy that only holds inside an
open break-glass window of `bi_ops` ([Break-glass access](#break-glass-access)); for every other
role it is false.

### Tenant registry

Migration `0015` (ADR 0001 hardening). `tenants` has RLS enabled but not forced: the owner role
(tenant CLI, `SECURITY DEFINER` functions) manages the registry; `bi_app` sees only the row of
`app_current_tenant()` (`get_current_tenant()` inside `tenant_tx`) and cannot list the others.
`tenant_identities` is private. What the API needs before a tenant is set goes through `SECURITY
DEFINER` functions owned by the owner role, not executable by `PUBLIC`, each answering one
question for at most 64 values:

| Function | Caller |
|---|---|
| `tenant_lookup_by_identity(issuer, external_ids[])` | OIDC tenant resolution (`find_tenants_for_identity`) |
| `tenant_lookup_by_ids(ids[])` | local-account tokens and invitations (`find_tenants_by_ids`) |
| `tenant_lookup_by_slug(slug)` | `AUTH_DEV_TENANT`, CLI, eval harness (`get_tenant_by_slug`) |
| `local_auth_purge_invitations(retention)` | invitation purge across tenants (`auth_housekeeping.purge`) |

Cross-tenant maintenance that lists tenants (`python -m backend.db.relocate_files`) needs the owner
role.

### Project membership

Migration `0015` (ADR 0002 "Optional hardening"), defence in depth behind the API checks. A
RESTRICTIVE policy `project_access` on `projects` and on every table carrying `project_id`
(`PROJECT_SCOPED_TABLE_NAMES`; `project_memberships` excepted) is AND-ed with `tenant_isolation`:

```sql
USING ((SELECT app_sees_all_projects()) OR project_id = ANY ((SELECT app_member_project_ids())::BIGINT[]))
```

- `app_member_project_ids()`: the projects where `app_current_user()` holds a role, with an
  active tenant membership;
- `app_sees_all_projects()`: an active `tenant_admin` / `auditor` membership (admin views, same as
  `rbac.TENANT_WIDE_ROLES`), an open break-glass window, or a declared reason in
  `app.all_projects_reason`.

The reason is never implicit: a `TenantContext` without user and without `all_projects` sees no
project row. Who declares one:

| Unit of work | Reason |
|---|---|
| Ingestion orchestrator (`ingest_file`, `ingest_project_address`, `embed_project_chunks`) | `job:ingestion` (`tenant.for_job("ingestion")`), whatever the uploader's memberships when it runs |
| `python -m backend.db.relocate_files` | `job:relocate_files` |
| Eval harness | `job:eval` |
| Requests while `AUTH_ENFORCEMENT` is `log` / `off` (dev/test only) | `auth_enforcement:<mode>`, so denials stay "logged only" |
| `app_project_exists(id)` (API: hidden project → audited `404`) | `project_exists_check`, inside the function only; returns a boolean |
| Test seeding fixtures (`default_tenant`, `two_tenants`, `tenant_connection`) | `job:test_seed` |

Inserting a project also passes when `created_by = app_current_user()`: `create_project` reserves
the id with `nextval` and inserts without `RETURNING`, then the route adds the creator as project
manager in the same transaction. Per-user chat threads (`chat.read_own`) stay an API rule. The
`(SELECT ...)` wrappers make each function an init plan evaluated once per query, not per row.

### Break-glass access

`bi_ops` (ADR 0001) is the only way to read across tenants with the application's roles. It is
`NOLOGIN NOBYPASSRLS`: with `BYPASSRLS` a `SET ROLE` would leave no trace in the database. Instead
every tenant-owned table and the registry carry a permissive `ops_break_glass` policy that holds
only while the session has an open window, opened with a reason and recorded in
`ops_access_log` (append-only for every role, the owner included; `bi_app` cannot read it):

- the window belongs to one session (backend pid, login role, random token kept in the session
  setting `app.break_glass_token`), lasts at most 4 hours, and only counts from the transaction
  after the one that opened it (a rolled-back begin cannot hide a read);
- `ops_break_glass_begin` / `_end` also `RAISE LOG` to the server log.

Runbook:

1. Once, as a superuser: give a named operator login role membership, and log its statements
   (role settings apply at login, not on `SET ROLE`):

   ```sql
   CREATE ROLE alice LOGIN PASSWORD '...';          -- or an existing personal role
   GRANT bi_ops TO alice;
   ALTER ROLE alice SET log_statement = 'all';
   GRANT CONNECT ON DATABASE building_intelligence TO alice;
   ```

   Never `GRANT bi_ops TO bi_app` (startup refuses it) nor give `bi_ops` `LOGIN` / `BYPASSRLS`
   (`roles.sql` resets them).
2. During an incident, connected as `alice` in autocommit mode (`psql` default):

   ```sql
   SET ROLE bi_ops;
   SELECT ops_break_glass_begin('INC-123: corrupted chunks in tenant acme', interval '30 minutes');
   SELECT set_config('app.tenant_id', '<tenant uuid>', false);  -- optional: one tenant's view
   -- ... queries / repairs (audit_events stays append-only) ...
   SELECT ops_break_glass_end();
   RESET ROLE;
   ```
3. Review: `SELECT * FROM ops_access_log ORDER BY id DESC` (as `bi_ops` or the owner) and the
   server log; record the window id in the incident ticket. Revoke temporary grants
   (`REVOKE bi_ops FROM alice`).

Without an open window `bi_ops` sees no tenant row. Writing the registry stays an owner operation
(`python -m backend.tenants`).
### Vector search

One global HNSW index on `chunk_embeddings.embedding`; RLS and the project filter are applied
after the index scan. Without pgvector iterative scans a small tenant would get fewer than k rows
(the spike and `tests/integration/test_vector_search_recall.py`: 1.4 of 10 rows for a tenant
holding 1 % of 10 100 vectors). `search_similar_chunks` therefore sets, transaction-locally,
`hnsw.iterative_scan` (`VECTOR_HNSW_ITERATIVE_SCAN`, default `relaxed_order`),
`hnsw.ef_search` and `hnsw.max_scan_tuples`, selects candidates in a `MATERIALIZED` CTE and
re-sorts them by distance. It must run inside `tenant_tx`. Requires pgvector >= 0.8.

### Onboarding tenants

The registry is written with the owner role (`DATABASE_MIGRATION_URL` by default):

```bash
uv run --project backend python -m backend.tenants create acme --name "Acme Inspection" \
  --issuer https://login.microsoftonline.com/<tid>/v2.0 --external-id <tid>
uv run --project backend python -m backend.tenants add-identity acme --issuer <iss> --external-id <id>
uv run --project backend python -m backend.tenants rename acme --name "Acme Inspection SA"  # display name
uv run --project backend python -m backend.tenants list
uv run --project backend python -m backend.tenants suspend acme    # or: activate acme
# first tenant admin (RBAC): by token sub, or by email after a first sign-in
uv run --project backend python -m backend.tenants add-member acme --sub <sub> --role tenant_admin
uv run --project backend python -m backend.tenants map-role acme --idp-value <group> --role tenant_admin
# modules (ADR 0003): list, enable or disable a non-core module (audited)
uv run --project backend python -m backend.tenants modules acme
uv run --project backend python -m backend.tenants disable-module acme cadastre
# emission factors (carbon module): import a licensed dataset, recalculate (runtime role, audited)
uv run --project backend python -m backend.emission_factors import acme factors.csv \
  --name "<dataset>" --version <version> --licence "<licence>" --commercial-use --recalculate
uv run --project backend python -m backend.emission_factors recalculate acme
```

### Audit log retention

`audit_events` cannot be modified by the application. Retention (migration `core/0016`) goes
through the `SECURITY DEFINER` function `audit_events_purge(default_days)`, executable by
`bi_app` only: inside a tenant transaction it deletes that tenant's events older than its
`tenant_audit_settings.retention_days` (else `default_days`, never under 7 days) and appends an
`audit.purge` event. The append-only trigger lets a `DELETE` through only while the function's
transaction-local flag `app.audit_purge` is set. Run it for every tenant with

```bash
uv run --project backend python -m backend.audit_maintenance purge
```

or let the API do it every `AUDIT_PURGE_INTERVAL_SECONDS` (off by default; advisory lock, one replica at a
time). Tenant admins set the retention with `PUT /api/v1/admin/audit-retention`
(see [security.md](security.md)). An exceptional manual purge remains a deliberate owner
operation (the owner is subject to RLS too, so set the tenant):

```sql
BEGIN;
ALTER TABLE audit_events DISABLE TRIGGER audit_events_append_only;
SELECT set_config('app.tenant_id', '<tenant uuid>', true);
DELETE FROM audit_events WHERE at < now() - interval '<retention>';
ALTER TABLE audit_events ENABLE TRIGGER audit_events_append_only;
COMMIT;
```

### File storage

Files live at `<STORAGE_ROOT>/tenants/<tenant uuid>/projects/<project id>/files/<file id>_<name>`;
`files.storage_key` holds the path relative to `STORAGE_ROOT`. A `CHECK` constraint binds the key
to the row's tenant and project, and `backend/core/storage.py` resolves every key inside the
tenant's directory (see [security.md](security.md#tenant-isolation)). Rows created before
`0005` keep `file_path` and `storage_key IS NULL` until moved:

```bash
uv run --project backend python -m backend.db.relocate_files --dry-run
uv run --project backend python -m backend.db.relocate_files
```

It moves `data/projects/<p>/files/<name>` to the new layout, sets `storage_key`, is idempotent and
reports missing or invalid rows (exit code 1 if any row is invalid). It lists every tenant, so it
runs with the owner role (the default `DATABASE_MIGRATION_URL`; the app role is refused since
`0015`).

Uploads record `files.sha256` (hex SHA-256 of the bytes, computed while streaming). Answer
provenance bundles cite it; for rows uploaded before `0013` the bundle hashes the stored file on
export and reports `sha256_source: computed_at_export`.

### Upgrading an existing database to tenancy

1. Stop the backend; back up the database.
2. `python -m backend.db.migrate upgrade` (owner role) applies `0003`-`0005`: every existing row
   is assigned to the `default` tenant. With `DB_MIGRATE_ON_STARTUP=apply` startup does it.
3. Optional: `python -m backend.db.roles --admin-url <superuser url>` re-applies grants (makes the
   tenant registry read-only for `bi_app` on databases provisioned before this change; the
   migration already revokes it).
4. `python -m backend.db.relocate_files` moves existing uploads.
5. Dev mode (`AUTH_ENABLED=false`) uses `AUTH_DEV_TENANT=default`: nothing else to do. With
   authentication on, map your IdP tenant to it:
   `python -m backend.tenants add-identity default --issuer <OIDC_ISSUER_URL> --external-id <tenant claim>`.
6. RBAC (`0006`, `0007`): with authentication on, every user is a plain `member` until given a
   role. Grant the first tenant admin (`python -m backend.tenants add-member ... --role
   tenant_admin`) or map an IdP group (`map-role`); creators of existing projects already are
   their project managers. Re-running `python -m backend.db.roles` keeps `audit_events`
   append-only.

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
  an unmigrated database with both URLs. `default_tenant` / `tenant_connection` give the
  migration-created tenant; `two_tenants` creates `tenant-a` / `tenant-b` mapped to the test
  issuer. Those seeding contexts declare `all_projects` (`job:test_seed`); tests of
  project-membership rules build `TenantContext(tenant_id, slug, user_id)` instead. `roles.sql`
  creates the cluster-wide `bi_ops` once and the test session never drops it. `settings.STORAGE_ROOT` points to a per-test temporary directory.
- The eval harness (`python -m backend.eval run`) creates its throw-away database on
  `--database-url`, `EVAL_DATABASE_URL`, `DATABASE_MIGRATION_URL` or `DATABASE_URL` (first set)
  and migrates it with that same role, which needs `CREATEDB` and the right to create the
  `vector` extension (the superuser locally). It ingests and queries in the `default` tenant.
