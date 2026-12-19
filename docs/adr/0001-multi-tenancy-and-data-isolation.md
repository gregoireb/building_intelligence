# ADR 0001: Multi-tenancy model and data isolation

- Status: Proposed
- Status note (2026-12-19): hardening implemented by migration `core/0015_rls_hardening`: RLS on
  `tenants` (the runtime role sees only its transaction's tenant), `tenant_identities` private,
  pre-tenant lookups through `SECURITY DEFINER` `tenant_lookup_*` functions; break-glass `bi_ops`
  role. Deviation: `bi_ops` is `NOLOGIN NOBYPASSRLS`, not `BYPASSRLS`; cross-tenant access comes
  from `ops_break_glass` policies that only hold inside a window opened with
  `ops_break_glass_begin(reason)` and logged in the append-only `ops_access_log` (BYPASSRLS would
  leave no trace in the database). See [database.md](../database.md#break-glass-access).
- Date: 2026-12-13
- Tickets: #2 (Multi-tenancy: organization model and data isolation), #85 (tenant-scoped licensed corpora)
- Related: [ADR 0002 RBAC](0002-role-based-access-control.md), [ADR 0003 Module registry](0003-module-registry.md)

## Context and problem statement

Building Intelligence will be operated for several organizations (inspection firms, asset managers).
Each organization (a **tenant**) uploads confidential inspection reports and BIM models, and some
will upload **licensed corpora** (client-specific norms documents, ticket #85) whose licence forbids
any disclosure outside that tenant. A leak between tenants is the most damaging failure the product
can have, so isolation must not depend on every developer remembering a `WHERE` clause.

### What the code does today

The application is single-tenant. Everything below is grounded in the current `public-main` code.

| Concern | Current behaviour | Location |
|---|---|---|
| Schema | 7 tables (`projects`, `files`, `chunks`, `chunk_embeddings`, `chat_messages`, `carbon_reports`, `pipeline_runs`), no owner/tenant column. `projects` is the root; every child has `project_id ... ON DELETE CASCADE`, except `chunk_embeddings` (keyed only by `chunk_id`). | `backend/db/database.py` `init_db()` lines 95-196 |
| Migrations | None. DDL is `CREATE TABLE IF NOT EXISTS` run at startup from the FastAPI lifespan. | `backend/db/database.py:95`, `backend/main.py:17-21` |
| Connections | `psycopg.connect(..., autocommit=True, row_factory=dict_row)`; one fresh connection per request (`get_db_connection`), no pool. | `backend/db/database.py:30-52` |
| DB role | Docker Compose `POSTGRES_USER` (`building`), which is a **superuser** (verified: `rolsuper = true, rolbypassrls = true`). Superusers ignore all RLS policies. | `docker-compose.yml`, `backend/core/config.py:25` |
| Project listing | `list_projects` returns **every** project. | `backend/db/database.py:243-253`, `backend/api/routes/projects.py:48-55` |
| Vector search | `ORDER BY e.embedding <=> q LIMIT k` on `chunk_embeddings JOIN chunks WHERE c.project_id = %s`; single global HNSW index (`vector_cosine_ops`). | `backend/db/database.py:357-374`, index at line 181 |
| Agent tools | `vector_search`, `sql_query`, `carbon_summary` accept an **optional `project_id` argument chosen by the LLM**, falling back to the request project. The system prompt tells the model to pass it and the user message embeds it. A prompt injection inside an uploaded PDF can make the model query another project. | `backend/rag/chain.py:245-377` (lines 251, 289, 351), `backend/rag/prompts.py:7`, `backend/rag/chain.py:29` |
| Background work | File ingestion (`BackgroundTasks` -> `ingest_file`) and Geoportail embedding open their own connections outside the request. | `backend/api/routes/files.py:36-41`, `backend/api/routes/projects.py:37-45`, `backend/pipeline/orchestrator.py:287` |
| Chat history | One shared thread per project; `DELETE` wipes the whole project history; no author column. | `backend/api/routes/chat.py:90-126` |
| File storage | `data/projects/{project_id}/files/{filename}`; absolute path stored in `files.file_path`. | `backend/core/storage.py:43-82`, `backend/core/paths.py:15` |
| Carbon | `carbon_reports` rows are written during IFC ingestion by the orchestrator. | `backend/pipeline/orchestrator.py:111-134` |

Constraints: PostgreSQL 17 + pgvector only (no SQLite), plain SQL with `%s` placeholders, `uv`,
settings only via `backend/core/config.py` (see `CLAUDE.md`). Authentication arrives through OIDC
JWTs (branch `feat/auth-oidc`: `CurrentUser` in `backend/core/auth.py` exposes `sub`, `email`,
`name`, `preferred_username`, `roles`, `groups`, `issuer` and `tenant_id`, the latter read from
`tid` / `tenant_id` / `tenant` / `org_id` / Keycloak `organization`, overridable with
`OIDC_TENANT_CLAIM`).

## Decision drivers

1. **No cross-tenant read or write, even with a buggy query** (defence in depth below the app).
2. Licensed corpora (#85) must be provably unreachable from other tenants, including through the LLM
   agent and through chat history.
3. Vector search must stay fast **and** keep recall when filtered by tenant/project.
4. Operational cost for a small team: one migration path, one backup, one connection string.
5. Keep the plain-SQL psycopg style; no ORM introduced for this.
6. Room for an enterprise tenant that contractually requires physical separation later.

## Considered options

### Option A: Shared schema, `tenant_id` column on every tenant-owned row, Postgres Row-Level Security

Every tenant-owned table gets `tenant_id UUID NOT NULL`. RLS policies compare it with a per
transaction setting `app.tenant_id`. The runtime DB role is `NOSUPERUSER NOBYPASSRLS`, tables use
`FORCE ROW LEVEL SECURITY`.

- Good: one schema, one migration run, one pool; cross-tenant analytics for operators stay possible
  through a dedicated BYPASSRLS role.
- Good: isolation is enforced by the database even when application code forgets a filter; missing
  tenant setting fails closed (zero rows), verified in the spike.
- Good: `tenant_id` equality is a leakproof operator, so the planner can push it into index
  conditions (spike: `Index Cond: (tenant_id = app_current_tenant()) AND (project_id = 2)`).
- Bad: one global HNSW graph. Post-filtering by RLS drops recall for small tenants unless pgvector
  iterative scans are used (spike 4.4 vs 4.5). Needs care, see "Vector search" below.
- Bad: noisy-neighbour risk (one huge tenant dominates index and vacuum).
- Bad: correctness depends on (1) never connecting as a superuser/BYPASSRLS role and (2) setting the
  tenant per transaction. Both are testable and are covered by startup guards and tests.

### Option B: Schema per tenant (`tenant_<id>.projects`, ..., selected by `search_path`)

- Good: per-tenant HNSW index, so ANN recall needs no filtering; easy per-tenant dump/restore and drop.
- Good: `init_db` already resolves the embedding column via `current_schema()`
  (`backend/db/database.py:81-92`), so the code is half-ready for it.
- Bad: migrations must run N times and can half-fail across tenants; catalog bloat
  (7+ tables x N, more with modules from ADR 0003).
- Bad: `search_path` is itself a session setting; a forgotten reset with pooling leaks just as
  badly as a missing `tenant_id` filter, and there is no fail-closed default (an unset
  `search_path` falls back to `public`).
- Bad: shared data (users, tenants, module catalogue) needs a separate shared schema and
  cross-schema joins.

### Option C: Database per tenant

- Good: strongest isolation (separate files, roles, backups, possible residency/region and
  encryption key per tenant), natural fit for "licensed corpus never leaks".
- Bad: one connection pool per tenant, routing layer, N migrations, N backups, N monitoring
  targets; expensive for a small team and for many small tenants.
- Bad: provisioning a tenant becomes an infrastructure operation.

### Trade-off summary

| Criterion | A: shared + RLS | B: schema/tenant | C: DB/tenant |
|---|---|---|---|
| Isolation strength | Strong (DB-enforced, fail-closed) | Medium (search_path) | Strongest |
| Fails closed when tenant unset | Yes | No | Yes (no connection) |
| ANN recall for small tenants | Needs iterative scan / B-tree path | Native | Native |
| Migrations | 1x | Nx | Nx |
| Ops cost (pools, backups) | Low | Medium | High |
| Tenant onboarding | INSERT row | CREATE SCHEMA + migrate | Provision DB + migrate |
| Per-tenant restore / export | Filtered dump | `pg_dump -n` | Native |
| Fit with plain psycopg code | Good | Good | Needs routing |

## Decision

**Option A: shared schema + `tenant_id` + Row-Level Security**, with these rules:

1. Every tenant-owned table has `tenant_id UUID NOT NULL`, RLS `ENABLE` + `FORCE`, and a
   `tenant_isolation` policy with both `USING` and `WITH CHECK`.
2. Child tables reference parents through **composite foreign keys** `(tenant_id, project_id)`
   so a row can never point at another tenant's parent, even via the owner role.
3. The tenant is set **per transaction** with `set_config('app.tenant_id', $1, true)` inside an
   explicit transaction; policies read it through `app_current_tenant()`, which returns `NULL` when
   unset (fail closed).
4. The API runs as a dedicated `bi_app` role (`NOSUPERUSER NOBYPASSRLS`), never as the Compose
   superuser. Migrations run as `bi_owner`. The backend refuses to start if its runtime role has
   `rolsuper` or `rolbypassrls`.
5. The tenant is derived only from the validated token: the pair (`CurrentUser.issuer`,
   external tenant value from the tenant claim) is looked up in `tenant_identities`. A request
   header may only **select** among tenants asserted by the token (multi-organization users,
   ADR 0002 "Tenant resolution"); it never grants access to a tenant by itself. Paths and bodies
   never carry the tenant.
6. Escape hatch for regulated customers: the same schema can be deployed in a dedicated database
   for one tenant (Option C as a "silo tier") by routing on `tenants.database_url`. Not built now;
   the design does not preclude it because all code paths already go through a tenant context.

Project-level access (membership, roles) is enforced in the application layer (ADR 0002); RLS is
the hard **tenant** boundary. Since `core/0015` a RESTRICTIVE project-membership policy backs the
API checks as defence in depth (ADR 0002 "Optional hardening").

## Details

### Schema changes (SQL sketch)

This is the target shape; the migration steps are in "Migration plan". `BIGSERIAL` ids are kept
to avoid a breaking API change; RLS makes foreign ids return 404.

```sql
-- Shared (non tenant-owned) -------------------------------------------------------
CREATE TABLE tenants (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug         TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Maps an IdP tenant identifier to an application tenant. (issuer, external_id) rather than
-- a single column so that several issuers (one Keycloak realm, several Entra tenants) can
-- coexist; see ADR 0002 "Tenant resolution".
CREATE TABLE tenant_identities (
    tenant_id    UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    issuer       TEXT NOT NULL,          -- exact "iss" value
    external_id  TEXT NOT NULL,          -- Entra "tid", Keycloak organization alias/id, ...
    PRIMARY KEY (issuer, external_id)
);
-- Not tenant-owned (it is read before the tenant is known): bi_app gets SELECT only, written by
-- the platform admin path.

CREATE TABLE users (                     -- JIT-provisioned from the token (ADR 0002)
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    issuer       TEXT NOT NULL,
    subject      TEXT NOT NULL,          -- OIDC "sub"
    email        TEXT,
    display_name TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (issuer, subject)
);

-- Fail-closed accessors ------------------------------------------------------------
CREATE FUNCTION app_current_tenant() RETURNS UUID
LANGUAGE sql STABLE PARALLEL SAFE
AS $$ SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid $$;

CREATE FUNCTION app_current_user() RETURNS UUID
LANGUAGE sql STABLE PARALLEL SAFE
AS $$ SELECT NULLIF(current_setting('app.user_id', true), '')::uuid $$;

-- Tenant-owned tables (existing ones get tenant_id) --------------------------------
ALTER TABLE projects ADD COLUMN tenant_id UUID NOT NULL REFERENCES tenants(id),
                     ADD COLUMN created_by UUID REFERENCES users(id),
                     ADD CONSTRAINT projects_tenant_id_id_key UNIQUE (tenant_id, id);

-- Licensed / tenant corpora (#85): documents usable across a tenant's projects.
CREATE TABLE corpora (
    id                 BIGSERIAL PRIMARY KEY,
    tenant_id          UUID NOT NULL REFERENCES tenants(id),
    name               TEXT NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN ('licensed_norms', 'internal')),
    license_ref        TEXT,
    license_expires_at TIMESTAMPTZ,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, id)
);

CREATE TABLE project_corpora (           -- which corpora a project's chat may retrieve from
    tenant_id  UUID   NOT NULL,
    project_id BIGINT NOT NULL,
    corpus_id  BIGINT NOT NULL,
    PRIMARY KEY (tenant_id, project_id, corpus_id),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, corpus_id)  REFERENCES corpora(tenant_id, id)  ON DELETE CASCADE
);

-- files: belong to a project OR to a corpus; storage_key replaces the absolute file_path.
ALTER TABLE files ADD COLUMN tenant_id UUID NOT NULL,
                  ADD COLUMN corpus_id BIGINT,
                  ADD COLUMN storage_key TEXT,       -- relative: tenants/<t>/projects/<p>/files/<id>_<name>
                  ADD COLUMN uploaded_by UUID REFERENCES users(id),
                  ALTER COLUMN project_id DROP NOT NULL,
                  ADD CONSTRAINT files_owner_chk CHECK ((project_id IS NULL) <> (corpus_id IS NULL)),
                  ADD CONSTRAINT files_tenant_id_id_key UNIQUE (tenant_id, id),
                  ADD FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id) ON DELETE CASCADE,
                  ADD FOREIGN KEY (tenant_id, corpus_id)  REFERENCES corpora(tenant_id, id)  ON DELETE CASCADE;

-- chunks: same owner rule as files.
ALTER TABLE chunks ADD COLUMN tenant_id UUID NOT NULL,
                   ADD COLUMN corpus_id BIGINT,
                   ALTER COLUMN project_id DROP NOT NULL,
                   ADD CONSTRAINT chunks_owner_chk CHECK ((project_id IS NULL) <> (corpus_id IS NULL)),
                   ADD CONSTRAINT chunks_tenant_id_id_key UNIQUE (tenant_id, id),
                   ADD FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id) ON DELETE CASCADE,
                   ADD FOREIGN KEY (tenant_id, corpus_id)  REFERENCES corpora(tenant_id, id)  ON DELETE CASCADE;

-- chunk_embeddings: denormalize the filter columns so vector search needs no join to filter
-- and the RLS policy is a plain equality on the scanned table.
ALTER TABLE chunk_embeddings ADD COLUMN tenant_id UUID NOT NULL,
                             ADD COLUMN project_id BIGINT,
                             ADD COLUMN corpus_id BIGINT,
                             DROP CONSTRAINT chunk_embeddings_chunk_id_fkey,
                             ADD FOREIGN KEY (tenant_id, chunk_id) REFERENCES chunks(tenant_id, id) ON DELETE CASCADE;
CREATE INDEX idx_chunk_embeddings_tenant_project ON chunk_embeddings (tenant_id, project_id);
CREATE INDEX idx_chunk_embeddings_tenant_corpus  ON chunk_embeddings (tenant_id, corpus_id);
-- existing idx_chunk_embeddings_hnsw (embedding vector_cosine_ops) is kept.

ALTER TABLE chat_messages  ADD COLUMN tenant_id UUID NOT NULL,
                           ADD COLUMN user_id UUID REFERENCES users(id),   -- per-user threads (ADR 0002)
                           ADD FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id) ON DELETE CASCADE;
ALTER TABLE carbon_reports ADD COLUMN tenant_id UUID NOT NULL,
                           ADD FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id) ON DELETE CASCADE;
ALTER TABLE pipeline_runs  ADD COLUMN tenant_id UUID NOT NULL,
                           ADD FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id) ON DELETE CASCADE;
-- (the old single-column project_id FKs are dropped once the composite ones exist)

CREATE INDEX ON projects (tenant_id);
CREATE INDEX ON files (tenant_id, project_id);
CREATE INDEX ON chunks (tenant_id, project_id);
CREATE INDEX ON chunks (tenant_id, corpus_id);
CREATE INDEX ON chat_messages (tenant_id, project_id, user_id);
CREATE INDEX ON carbon_reports (tenant_id, project_id);
CREATE INDEX ON pipeline_runs (tenant_id, project_id);
```

### RLS policies and roles (SQL sketch)

```sql
-- Roles (created by the deployment, not by the app) -------------------------------
CREATE ROLE bi_owner LOGIN;                                   -- owns tables, runs migrations
CREATE ROLE bi_app   LOGIN NOSUPERUSER NOBYPASSRLS;           -- API + workers
CREATE ROLE bi_ops   NOLOGIN BYPASSRLS;                       -- break-glass / cross-tenant jobs, audited
GRANT USAGE ON SCHEMA public TO bi_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO bi_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO bi_app;
REVOKE INSERT, UPDATE, DELETE ON tenants FROM bi_app;         -- tenants managed by ops/admin API path

-- One generic policy per tenant-owned table ----------------------------------------
DO $$
DECLARE t TEXT;
BEGIN
  FOREACH t IN ARRAY ARRAY['projects','files','chunks','chunk_embeddings','chat_messages',
                           'carbon_reports','pipeline_runs','corpora','project_corpora',
                           'tenant_memberships','project_memberships','tenant_modules','audit_events']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
                       USING (tenant_id = app_current_tenant())
                       WITH CHECK (tenant_id = app_current_tenant())$p$, t);
  END LOOP;
END $$;

-- tenants: a session may read only its own tenant row.
ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenants FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_self ON tenants USING (id = app_current_tenant());

-- Optional: default tenant_id from the session so INSERTs cannot forget it
-- (WITH CHECK still rejects any explicit foreign value).
ALTER TABLE projects ALTER COLUMN tenant_id SET DEFAULT app_current_tenant();
-- ... same for every tenant-owned table.
```

Notes:

- `FORCE ROW LEVEL SECURITY` makes the table owner subject to policies too. It does **not** apply
  to superusers or `BYPASSRLS` roles (confirmed in the spike: the superuser data loader saw all rows
  despite `FORCE`), hence the separate `bi_app` role and the startup guard:
  `SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user` must be false.
- A global shared corpus (e.g. public norms usable by every tenant) is deliberately **not** modelled
  with an `OR tenant_id IS NULL` policy: OR-policies defeat the index condition shown in the spike
  and make "is this row shared?" a per-row decision. If needed later, shared content goes into a
  separate read-only table (`shared_chunks`, granted `SELECT` only) and retrieval unions both.
  Licensed corpora are always tenant-owned and never shared.

### Setting the tenant on the psycopg autocommit connection

`get_connection()` opens connections with `autocommit=True` (`backend/db/database.py:43-47`) so that
long-lived connections never sit idle in a transaction. Consequences, verified in the spike (4.8):

- `set_config('app.tenant_id', x, true)` / `SET LOCAL` **only lasts until the end of the current
  transaction**. In autocommit mode every statement is its own transaction, so a bare
  `set_config(..., true)` is gone before the next query.
- `SET LOCAL app.tenant_id = %s` cannot be parameterized (psycopg 3 binds server-side, and `SET`
  does not accept parameters). Use `SELECT set_config('app.tenant_id', %s, true)` instead.
- Session-level `set_config(..., false)` would work today (one connection per request) but leaks
  across requests as soon as a pool (psycopg_pool, PgBouncer transaction mode) is introduced.

Decision: keep `autocommit=True` and open **short explicit transactions** that carry the tenant:

```python
# backend/db/tenancy.py (new)
@dataclass(frozen=True, slots=True)
class TenantContext:
    tenant_id: UUID
    user_id: UUID | None  # None for system jobs acting on behalf of a tenant

@contextmanager
def tenant_tx(conn: Connection, ctx: TenantContext) -> Iterator[Connection]:
    """Run statements in one transaction scoped to a tenant (RLS)."""
    with conn.transaction():
        conn.execute(
            "SELECT set_config('app.tenant_id', %s, true), set_config('app.user_id', %s, true)",
            (str(ctx.tenant_id), str(ctx.user_id or "")),
        )
        yield conn
```

- Route handlers: a FastAPI dependency yields a connection plus `TenantContext` built from the
  authenticated user (ADR 0002); handlers wrap their DB work in `tenant_tx`. The chat handler keeps
  two short transactions (persist question; persist answer) around the LLM call, as today
  (`backend/api/routes/chat.py:60-87`), so no transaction stays open during inference.
- Agent tools (`backend/rag/chain.py` `_build_tools`): the tool closure captures `TenantContext` and
  the project id; each tool call runs in its own `tenant_tx`. The `project_id` parameter is **removed
  from the tool signatures** and from `AGENT_SYSTEM_PROMPT`; the LLM can no longer choose the scope.
- Background jobs (`_run_ingestion_task`, `_embed_project_address_chunks`, `ingest_file`): receive a
  `TenantContext` argument explicitly (captured at enqueue time) and use `tenant_tx` per write phase,
  never across the connector run (`asyncio.to_thread(connector.run)` can take up to
  `PIPELINE_TIMEOUT_SECONDS`).
- `init_db()` / migrations connect with the owner URL (`DATABASE_MIGRATION_URL`, new setting) and are
  removed from the API lifespan path once the migration runner (ADR 0003) exists.

### Vector search under RLS (HNSW / IVFFlat)

How RLS interacts with ANN indexes (verified in `docs/adr/spikes/0001-rls-pgvector-spike.sql`):

- RLS quals are added as ordinary filters. With an ANN index scan, pgvector produces candidates in
  distance order and Postgres filters them **after** the index (`Index Scan using ..._hnsw ... Filter:
  (tenant_id = ...)`). Without iterative scans the HNSW scan returns only `hnsw.ef_search` (default
  40) candidates, so a tenant owning 1 % of the vectors gets almost nothing back: **0 of 10 rows** in
  the spike. This is silent recall loss, not an error. IVFFlat has the same problem (only `probes`
  lists are scanned).
- pgvector >= 0.8 iterative index scans fix it: `SET LOCAL hnsw.iterative_scan = relaxed_order`
  keeps scanning until `LIMIT` is satisfied (**10 of 10 rows** in the spike), bounded by
  `hnsw.max_scan_tuples`. With `relaxed_order` results may be slightly out of order, so the query
  re-sorts the outer result. (`ivfflat.iterative_scan` is the IVFFlat equivalent.)
- When the filter is selective (a project, a small tenant), the planner prefers the
  `(tenant_id, project_id)` B-tree with an exact sort over the candidates
  (`Index Cond: ((tenant_id = app_current_tenant()) AND (project_id = 2))`), which is exact (100 %
  recall) and cheap for the few thousand chunks a project typically has. For a large tenant with no
  project filter the planner uses HNSW + filter. Because `app_current_tenant()` is `STABLE` and UUID
  equality is leakproof, the RLS predicate is usable as an index condition.

New `search_similar_chunks` shape (always filtered by project and/or the project's enabled corpora):

```sql
-- inside tenant_tx; SET LOCAL values are configurable via settings (VECTOR_EF_SEARCH, ...)
SET LOCAL hnsw.iterative_scan = relaxed_order;
SET LOCAL hnsw.ef_search = 100;

WITH candidates AS MATERIALIZED (
    SELECT e.chunk_id, e.embedding <=> %(q)s::vector AS distance
    FROM chunk_embeddings e
    WHERE e.project_id = %(project_id)s
       OR e.corpus_id = ANY (%(corpus_ids)s)          -- corpora enabled for this project (#85)
    ORDER BY distance
    LIMIT %(k)s
)
SELECT c.id, c.text, c.metadata, c.project_id, c.corpus_id, cand.distance
FROM candidates cand
JOIN chunks c ON c.id = cand.chunk_id
ORDER BY cand.distance;                                -- re-sort after relaxed_order
```

`corpus_ids` is computed server-side from `project_corpora` (never from the LLM). If the
`OR` hurts plan quality, run the two branches as a `UNION ALL` of two `LIMIT k` subqueries and merge.
Scale path if one tenant grows very large: partition `chunk_embeddings` by `LIST (tenant_id)` for
big tenants (each partition with its own HNSW) or add per-tenant partial HNSW indexes; both are
transparent to the RLS policy and the query.

### Per-tenant file storage

- Layout: `data/tenants/{tenant_id}/projects/{project_id}/files/{file_id}_{filename}` and
  `data/tenants/{tenant_id}/corpora/{corpus_id}/files/{file_id}_{filename}`. The `file_id` prefix also
  fixes today's silent overwrite of same-name uploads (`save_file` writes `output_dir / safe_filename`).
- Store a **relative** `storage_key` in `files` instead of the absolute `file_path`; resolve it under
  a configured root (`STORAGE_ROOT` setting) in `backend/core/storage.py`, and assert the resolved path
  is inside `STORAGE_ROOT / "tenants" / str(tenant_id)` (defence against traversal and mix-ups).
- All `backend/core/storage.py` functions take `tenant_id` as their first argument; `delete_project`
  removes only `tenants/{tenant_id}/projects/{project_id}`.
- Object storage later (the module comment at `backend/core/storage.py:11-12` anticipates it): one
  prefix per tenant with a prefix-scoped IAM policy; licensed corpora may get a per-tenant bucket and
  KMS key.

### Licensed corpora (#85): leak paths beyond the database

RLS covers rows. The other leak paths and their mitigations:

| Path | Mitigation |
|---|---|
| Agent tool scope chosen by the LLM | Remove `project_id` from tool signatures (`backend/rag/chain.py:249,287,349`); scope from server context only. |
| Chat history stores excerpts (`sources` JSONB in `chat_messages`) | Same tenant only (RLS). On licence expiry/corpus deletion, purge excerpts referencing the corpus (store `corpus_id` in each source item). |
| LLM provider | Excerpts are sent to Mistral/Anthropic. Document it; allow a per-tenant provider override (e.g. self-hosted) for licensed content. |
| Logs | Never log chunk text; log ids only (today `store_embeddings` logs ids only; keep it that way). |
| Caches (embeddings, answers) | Any cache key must include `tenant_id`. Query embeddings are not cached today. |
| Exports / eval harness | Exports run in `tenant_tx`; eval datasets never include licensed corpora. |
| Storage | Per-tenant prefix + path assertion above. |

### Automated isolation tests

Built on the existing per-test throw-away database fixture (`tests/conftest.py`, `database_url`).
The fixture additionally creates a unique `NOBYPASSRLS` role per session (roles are cluster-global,
so it is dropped at teardown) and runs the app with it.

1. **Catalog test**: every table in `public` except an explicit allowlist (`tenants`, `tenant_identities`, `users`,
   `schema_migrations`, module catalogue) has a `tenant_id` column, `relrowsecurity` and
   `relforcerowsecurity` true, and a policy with both `qual` and `with_check` (`pg_class`,
   `pg_policies`). A new module table without RLS fails CI.
2. **Fail-closed test**: with no `app.tenant_id`, `SELECT count(*)` is 0 on every tenant table.
3. **WITH CHECK test**: inserting/updating a row with another tenant's id raises
   `InsufficientPrivilege` ("new row violates row-level security policy") for every table.
4. **Runtime role guard test**: the app refuses to start when connected as a superuser/BYPASSRLS role.
5. **API cross-tenant test**: seed tenants A and B; for every route in `app.routes` (enumerated, so
   new routes are covered automatically) call it as a user of A with B's ids: expect 404 and no
   B data in the body. Implemented by `tests/integration/test_tenant_isolation_routes.py`
   (#178, every `/api/v1` route declares a case, `X-Tenant` spoofing included) and
   `tests/integration/test_tenant_isolation_api.py`; a dedicated CI step runs them.
6. **Agent/retrieval test**: call each agent tool and `search_similar_chunks` in A's context; assert
   no B chunk ids. Includes a small-tenant recall test (k results returned when the project has >= k
   chunks) to catch the HNSW post-filter regression.
7. **Licensed-corpus canary**: B uploads a corpus containing a unique canary token; run A's chat,
   search, history, carbon, cadastre and file listing; assert the token never appears. Also assert
   B's project without the corpus enabled does not retrieve it.
8. **Storage test**: storage helpers reject keys outside the tenant root.

## Spike results

`docs/adr/spikes/0001-rls-pgvector-spike.sql` was run on PostgreSQL 17.12 / pgvector 1.0.0 in a
throw-away database (created and dropped; the cluster-wide test role was dropped too).
Data: tenant A 50 000 vectors, tenant B 500 vectors (1 %), 64 dims, one global HNSW index.

| Check | Result |
|---|---|
| 4.1 No tenant set, runtime role | `chunks = 0`, `chunk_embeddings = 0` (fails closed) |
| 4.2 Tenant B set | 500 chunks, 500 embeddings, 1 project |
| 4.3 Insert row for tenant A while B is set | `ERROR: new row violates row-level security policy for table "projects"` |
| 4.4 HNSW forced, `iterative_scan = off`, LIMIT 10 for tenant B | **0 rows** (silent recall loss) |
| 4.5 HNSW, `iterative_scan = relaxed_order` | **10 rows** |
| 4.6 Default planner, tenant B + project filter | B-tree `Index Cond: (tenant_id = app_current_tenant()) AND (project_id = 2)` + exact sort |
| 4.7 Large tenant A, no project filter | `Index Scan using idx_chunk_embeddings_hnsw`, `Filter: (tenant_id = ...)` |
| 4.8 `set_config(..., true)` in explicit tx, then after `COMMIT` | 500 rows inside, 0 rows after |
| Loader (superuser) with `FORCE ROW LEVEL SECURITY` | still sees all tenants (superuser bypass) |

## Consequences

Positive:

- Tenant isolation is enforced by Postgres and fails closed; application bugs degrade to "empty
  result" rather than "other tenant's data".
- One schema and one migration path; module tables (ADR 0003) follow one rule checked in CI.
- Licensed corpora become a first-class, tenant-owned object with explicit project enablement.

Negative / costs:

- Every DB access must go through `tenant_tx`; all helpers in `backend/db/database.py`, all routes,
  the orchestrator and the agent tools are touched.
- Two DB roles and two connection strings (`DATABASE_URL` for `bi_app`, `DATABASE_MIGRATION_URL`
  for `bi_owner`); `docker-compose.yml` needs an init script creating `bi_app`.
- ANN search needs pgvector >= 0.8 and iterative-scan settings; recall must be tested.
- Global `BIGSERIAL` ids reveal approximate global volumes; acceptable now, UUIDv7 can come later.
- Cross-tenant operator queries require the audited `bi_ops` role (implemented in `core/0015`:
  `NOLOGIN NOBYPASSRLS`, explicit break-glass policies and window log).

## Migration plan (existing single-tenant data)

1. Introduce the migration runner (ADR 0003) and capture the current `init_db` DDL as baseline
   migration `core/0001`.
2. Create `tenants`, `tenant_identities`, `users`; insert one `default` tenant and its identity
   row (issuer + external tenant value configured by the operator).
3. Add nullable `tenant_id` columns; backfill all rows with the default tenant
   (`chunk_embeddings` via join on `chunks`); add `project_id`/`corpus_id` to `chunk_embeddings`.
4. Set `NOT NULL`, add `UNIQUE (tenant_id, id)` and composite FKs, drop old single-column FKs,
   create the new indexes (`CREATE INDEX CONCURRENTLY` outside a transaction for big tables).
5. Ship the `tenant_tx` refactor with RLS still disabled, behind the auth context; run the suite.
6. Create `bi_app`, switch `DATABASE_URL`, enable + force RLS and create policies; add the startup
   role guard.
7. Move files from `data/projects/<p>/files/<name>` to `data/tenants/<default>/projects/<p>/files/<id>_<name>`
   with a one-off script that also fills `storage_key`; keep `file_path` read-only for one release,
   then drop it.
8. Rollback: steps 2-4 are additive; step 6 is reversible by `DISABLE ROW LEVEL SECURITY` and
   switching the URL back.
