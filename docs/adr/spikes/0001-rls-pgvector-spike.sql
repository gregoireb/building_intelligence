-- Spike for ADR 0001: Row-Level Security + pgvector HNSW filtering.
--
-- Run against an EMPTY throw-away database, connected as a superuser / owner, e.g.:
--   createdb -h localhost -p 5442 -U building bi_rls_spike
--   psql -h localhost -p 5442 -U building -d bi_rls_spike -f docs/adr/spikes/0001-rls-pgvector-spike.sql
--   dropdb -h localhost -p 5442 -U building bi_rls_spike
--   psql ... -d postgres -c 'DROP ROLE bi_spike_app'
-- Never run it against the application database.
--
-- The role `bi_spike_app` is cluster-wide (roles are not per database): drop it afterwards.
-- Observed results (PostgreSQL 17.12, pgvector 1.0.0) are recorded in the
-- "Spike results" section of docs/adr/0001-multi-tenancy-and-data-isolation.md.

-- ---------------------------------------------------------------------------
-- 1. Schema (as owner): tenant_id denormalized on every tenant-owned table,
--    including chunk_embeddings, so the policy is a plain equality (no join).
-- ---------------------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE tenants (
    id   UUID PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE
);

CREATE TABLE projects (
    id        BIGSERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id),
    name      TEXT NOT NULL,
    UNIQUE (tenant_id, id)
);

CREATE TABLE chunks (
    id         BIGSERIAL PRIMARY KEY,
    tenant_id  UUID NOT NULL REFERENCES tenants(id),
    project_id BIGINT NOT NULL,
    text       TEXT NOT NULL,
    UNIQUE (tenant_id, id),
    -- Composite FK: a chunk can never point at another tenant's project.
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE chunk_embeddings (
    chunk_id   BIGINT PRIMARY KEY,
    tenant_id  UUID NOT NULL,
    project_id BIGINT NOT NULL,
    embedding  vector(64) NOT NULL,
    FOREIGN KEY (tenant_id, chunk_id) REFERENCES chunks(tenant_id, id) ON DELETE CASCADE
);

CREATE INDEX idx_chunks_tenant_project ON chunks (tenant_id, project_id);
CREATE INDEX idx_chunk_embeddings_tenant_project ON chunk_embeddings (tenant_id, project_id);

-- Fail-closed tenant accessor: NULL when unset or empty -> equality is never true.
CREATE FUNCTION app_current_tenant() RETURNS UUID
LANGUAGE sql STABLE PARALLEL SAFE
AS $$ SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid $$;

-- ---------------------------------------------------------------------------
-- 2. RLS: ENABLE + FORCE (FORCE so that even the table owner is filtered).
-- ---------------------------------------------------------------------------
ALTER TABLE projects         ENABLE ROW LEVEL SECURITY;
ALTER TABLE projects         FORCE  ROW LEVEL SECURITY;
ALTER TABLE chunks           ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks           FORCE  ROW LEVEL SECURITY;
ALTER TABLE chunk_embeddings ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunk_embeddings FORCE  ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON projects
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY tenant_isolation ON chunks
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY tenant_isolation ON chunk_embeddings
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());

-- Runtime role: NOSUPERUSER + NOBYPASSRLS, DML only. Superusers and BYPASSRLS roles
-- ignore every policy, which is why the app must NOT connect as the docker-compose
-- POSTGRES_USER (a superuser).
CREATE ROLE bi_spike_app NOLOGIN NOSUPERUSER NOBYPASSRLS;
GRANT SELECT, INSERT, UPDATE, DELETE ON tenants, projects, chunks, chunk_embeddings TO bi_spike_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO bi_spike_app;

-- ---------------------------------------------------------------------------
-- 3. Data (as owner, with the tenant set per batch so WITH CHECK passes even
--    under FORCE RLS). Tenant A is large (50 000 vectors), tenant B is small
--    (500 vectors, 1 %) -- the worst case for post-filtered ANN search.
-- ---------------------------------------------------------------------------
INSERT INTO tenants VALUES
    ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'tenant-a'),
    ('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', 'tenant-b');

SELECT set_config('app.tenant_id', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', false);
INSERT INTO projects (tenant_id, name) VALUES (app_current_tenant(), 'A tower');
INSERT INTO chunks (tenant_id, project_id, text)
    SELECT app_current_tenant(), (SELECT id FROM projects WHERE name = 'A tower'), 'A chunk ' || g
    FROM generate_series(1, 50000) g;
INSERT INTO chunk_embeddings (chunk_id, tenant_id, project_id, embedding)
    SELECT c.id, c.tenant_id, c.project_id,
           (SELECT array_agg(random())::vector(64) FROM generate_series(1, 64) WHERE c.id > 0)
    FROM chunks c
    -- Explicit filter: the spike owner is a superuser, and superusers bypass RLS even
    -- with FORCE ROW LEVEL SECURITY.
    WHERE c.tenant_id = app_current_tenant();

SELECT set_config('app.tenant_id', 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', false);
INSERT INTO projects (tenant_id, name) VALUES (app_current_tenant(), 'B school');
INSERT INTO chunks (tenant_id, project_id, text)
    SELECT app_current_tenant(), (SELECT id FROM projects WHERE name = 'B school'), 'B licensed norm ' || g
    FROM generate_series(1, 500) g;
INSERT INTO chunk_embeddings (chunk_id, tenant_id, project_id, embedding)
    SELECT c.id, c.tenant_id, c.project_id,
           (SELECT array_agg(random())::vector(64) FROM generate_series(1, 64) WHERE c.id > 0)
    FROM chunks c
    -- Explicit filter: the spike owner is a superuser, and superusers bypass RLS even
    -- with FORCE ROW LEVEL SECURITY.
    WHERE c.tenant_id = app_current_tenant();

SELECT set_config('app.tenant_id', '', false);

CREATE INDEX idx_chunk_embeddings_hnsw ON chunk_embeddings USING hnsw (embedding vector_cosine_ops);
ANALYZE;

-- ---------------------------------------------------------------------------
-- 4. Checks (as the runtime role).
-- ---------------------------------------------------------------------------
SET ROLE bi_spike_app;

-- 4.1 No tenant set -> fail closed: 0 rows everywhere.
SELECT 'no_tenant' AS check, (SELECT count(*) FROM chunks) AS chunks,
       (SELECT count(*) FROM chunk_embeddings) AS embeddings;

-- 4.2 Tenant B sees only its own rows.
SELECT set_config('app.tenant_id', 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', false);
SELECT 'tenant_b' AS check, (SELECT count(*) FROM chunks) AS chunks,
       (SELECT count(*) FROM chunk_embeddings) AS embeddings,
       (SELECT count(*) FROM projects) AS projects;

-- 4.3 Writing a row for another tenant is rejected by WITH CHECK (expect an error:
--     "new row violates row-level security policy").
INSERT INTO projects (tenant_id, name) VALUES ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'smuggled');

-- 4.4 kNN for small tenant B with the HNSW index forced and iterative scan OFF:
--     the index returns ef_search (40) global neighbours, RLS then filters them,
--     so tenant B gets far fewer than 10 rows (often 0). Silent recall loss.
SET enable_seqscan = off;
SET enable_indexscan = on;
SET enable_bitmapscan = off;
SET hnsw.iterative_scan = off;
SELECT 'hnsw_post_filter_no_iter' AS check, count(*) AS returned_rows FROM (
    SELECT e.chunk_id
    FROM chunk_embeddings e
    ORDER BY e.embedding <=> (SELECT array_agg(random())::vector(64) FROM generate_series(1, 64))
    LIMIT 10
) t;

-- 4.5 Same query with pgvector iterative index scans (>= 0.8): the scan keeps
--     pulling candidates until LIMIT is satisfied -> 10 rows.
SET hnsw.iterative_scan = relaxed_order;
SELECT 'hnsw_post_filter_iterative' AS check, count(*) AS returned_rows FROM (
    SELECT e.chunk_id
    FROM chunk_embeddings e
    ORDER BY e.embedding <=> (SELECT array_agg(random())::vector(64) FROM generate_series(1, 64))
    LIMIT 10
) t;
EXPLAIN (COSTS OFF)
    SELECT e.chunk_id
    FROM chunk_embeddings e
    WHERE e.project_id = 2
    ORDER BY e.embedding <=> '[1,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]'::vector(64)
    LIMIT 10;

-- 4.6 Default planner choices (no enable_* overrides): for a small tenant the
--     planner prefers the (tenant_id, project_id) B-tree + exact sort, which is
--     correct (100 % recall) and cheap for a few thousand rows.
RESET enable_seqscan;
RESET enable_indexscan;
RESET enable_bitmapscan;
EXPLAIN (COSTS OFF)
    SELECT e.chunk_id
    FROM chunk_embeddings e
    WHERE e.project_id = 2
    ORDER BY e.embedding <=> '[1,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]'::vector(64)
    LIMIT 10;

-- 4.7 Large tenant A: the planner uses the HNSW index; RLS is a cheap filter on top.
SELECT set_config('app.tenant_id', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', false);
EXPLAIN (COSTS OFF)
    SELECT e.chunk_id
    FROM chunk_embeddings e
    ORDER BY e.embedding <=> '[1,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]'::vector(64)
    LIMIT 10;

-- 4.8 Transaction-scoped tenant (is_local = true) disappears after COMMIT. On the
--     current autocommit connection every statement is its own transaction, so a
--     bare set_config(..., true) would be lost before the next query.
SELECT set_config('app.tenant_id', '', false);
BEGIN;
SELECT set_config('app.tenant_id', 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', true);
SELECT 'inside_tx' AS check, count(*) AS chunks FROM chunks;
COMMIT;
SELECT 'after_commit' AS check, count(*) AS chunks FROM chunks;

RESET ROLE;
