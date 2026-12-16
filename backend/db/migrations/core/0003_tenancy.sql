-- Multi-tenancy schema (ADR 0001, implementation plan step 4).
--
-- 1. Shared tables, read before the tenant is known (no tenant_id, no RLS):
--      tenants            application tenants (organizations)
--      tenant_identities  (issuer, external tenant id from the token) -> tenant
--      users              people, JIT-provisioned from tokens
--      user_identities    (issuer, subject) -> user. Local password accounts (later ticket) will
--                         be one more identity per user, under the application's own issuer.
--    `tenants` and `tenant_identities` are read-only for the runtime role (tenant onboarding
--    runs as the owner: `python -m backend.tenants`).
-- 2. A `default` tenant owns every pre-existing row (backfill).
-- 3. Every tenant-owned table gets `tenant_id UUID NOT NULL DEFAULT app_current_tenant()`,
--    `UNIQUE (tenant_id, id)` and composite foreign keys, so a row can never reference another
--    tenant's parent. `chunk_embeddings` gets `tenant_id` and `project_id` denormalized (vector
--    search filters and RLS need no join).
-- Row-level security itself is enabled by 0004.

-- Fail-closed accessors: NULL when unset or empty, so `tenant_id = app_current_tenant()` is
-- never true without a tenant and inserts relying on the default violate NOT NULL.
CREATE FUNCTION app_current_tenant() RETURNS UUID
LANGUAGE sql STABLE PARALLEL SAFE
AS $$ SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid $$;

CREATE FUNCTION app_current_user() RETURNS UUID
LANGUAGE sql STABLE PARALLEL SAFE
AS $$ SELECT NULLIF(current_setting('app.user_id', true), '')::uuid $$;

-- Shared tables ---------------------------------------------------------------------------

CREATE TABLE tenants (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug       TEXT NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'),
    name       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE tenant_identities (
    tenant_id   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    issuer      TEXT NOT NULL CHECK (issuer <> ''),       -- exact token "iss"
    external_id TEXT NOT NULL CHECK (external_id <> ''),  -- Entra "tid", Keycloak organization, ...
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (issuer, external_id)
);
CREATE INDEX idx_tenant_identities_tenant_id ON tenant_identities (tenant_id);

CREATE TABLE users (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email        TEXT,
    display_name TEXT,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE user_identities (
    issuer     TEXT NOT NULL CHECK (issuer <> ''),
    subject    TEXT NOT NULL CHECK (subject <> ''),       -- OIDC "sub"
    user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (issuer, subject)
);
CREATE INDEX idx_user_identities_user_id ON user_identities (user_id);

-- Default tenant: owns existing data, and is the development tenant (AUTH_DEV_TENANT).
INSERT INTO tenants (slug, name) VALUES ('default', 'Default tenant');

-- tenant_id columns + backfill ------------------------------------------------------------

ALTER TABLE projects       ADD COLUMN tenant_id UUID;
ALTER TABLE files          ADD COLUMN tenant_id UUID;
ALTER TABLE chunks         ADD COLUMN tenant_id UUID;
ALTER TABLE chunk_embeddings ADD COLUMN tenant_id UUID, ADD COLUMN project_id BIGINT;
ALTER TABLE chat_messages  ADD COLUMN tenant_id UUID;
ALTER TABLE carbon_reports ADD COLUMN tenant_id UUID;
ALTER TABLE pipeline_runs  ADD COLUMN tenant_id UUID;

UPDATE projects       SET tenant_id = (SELECT id FROM tenants WHERE slug = 'default');
UPDATE files          SET tenant_id = (SELECT id FROM tenants WHERE slug = 'default');
UPDATE chunks         SET tenant_id = (SELECT id FROM tenants WHERE slug = 'default');
UPDATE chat_messages  SET tenant_id = (SELECT id FROM tenants WHERE slug = 'default');
UPDATE carbon_reports SET tenant_id = (SELECT id FROM tenants WHERE slug = 'default');
UPDATE pipeline_runs  SET tenant_id = (SELECT id FROM tenants WHERE slug = 'default');
UPDATE chunk_embeddings e
SET tenant_id = c.tenant_id, project_id = c.project_id
FROM chunks c
WHERE c.id = e.chunk_id;

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['projects', 'files', 'chunks', 'chunk_embeddings', 'chat_messages',
                             'carbon_reports', 'pipeline_runs']
    LOOP
        EXECUTE format('ALTER TABLE %I ALTER COLUMN tenant_id SET NOT NULL', t);
        -- Inserts inherit the transaction's tenant; RLS WITH CHECK (0004) rejects any other value.
        EXECUTE format('ALTER TABLE %I ALTER COLUMN tenant_id SET DEFAULT app_current_tenant()', t);
        EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I FOREIGN KEY (tenant_id) REFERENCES tenants(id)',
                       t, t || '_tenant_id_fkey');
    END LOOP;
END $$;
ALTER TABLE chunk_embeddings ALTER COLUMN project_id SET NOT NULL;

-- Authorship (who created / uploaded / asked). Defaults to the transaction's user.
ALTER TABLE projects
    ADD COLUMN created_by UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE files
    ADD COLUMN uploaded_by UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE chat_messages
    ADD COLUMN user_id UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL;

-- Composite keys and tenant-aware foreign keys ---------------------------------------------

ALTER TABLE projects ADD CONSTRAINT projects_tenant_id_id_key UNIQUE (tenant_id, id);
ALTER TABLE files    ADD CONSTRAINT files_tenant_id_id_key UNIQUE (tenant_id, id);
ALTER TABLE chunks   ADD CONSTRAINT chunks_tenant_id_project_id_id_key UNIQUE (tenant_id, project_id, id);

-- Old single-column foreign keys (names as created by 0001 / the former init_db()).
ALTER TABLE files            DROP CONSTRAINT IF EXISTS files_project_id_fkey;
ALTER TABLE chunks           DROP CONSTRAINT IF EXISTS chunks_project_id_fkey;
ALTER TABLE chunks           DROP CONSTRAINT IF EXISTS chunks_file_id_fkey;
ALTER TABLE chunk_embeddings DROP CONSTRAINT IF EXISTS chunk_embeddings_chunk_id_fkey;
ALTER TABLE chat_messages    DROP CONSTRAINT IF EXISTS chat_messages_project_id_fkey;
ALTER TABLE carbon_reports   DROP CONSTRAINT IF EXISTS carbon_reports_project_id_fkey;
ALTER TABLE carbon_reports   DROP CONSTRAINT IF EXISTS carbon_reports_file_id_fkey;
ALTER TABLE pipeline_runs    DROP CONSTRAINT IF EXISTS pipeline_runs_project_id_fkey;
ALTER TABLE pipeline_runs    DROP CONSTRAINT IF EXISTS pipeline_runs_file_id_fkey;

ALTER TABLE files ADD CONSTRAINT files_project_fkey
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, id) ON DELETE CASCADE;

ALTER TABLE chunks ADD CONSTRAINT chunks_project_fkey
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, id) ON DELETE CASCADE;
-- SET NULL (file_id) only: tenant_id is part of the key and must stay.
ALTER TABLE chunks ADD CONSTRAINT chunks_file_fkey
    FOREIGN KEY (tenant_id, file_id) REFERENCES files (tenant_id, id) ON DELETE SET NULL (file_id);

-- The embedding's denormalized (tenant_id, project_id) must match its chunk.
ALTER TABLE chunk_embeddings ADD CONSTRAINT chunk_embeddings_chunk_fkey
    FOREIGN KEY (tenant_id, project_id, chunk_id) REFERENCES chunks (tenant_id, project_id, id)
    ON DELETE CASCADE;

ALTER TABLE chat_messages ADD CONSTRAINT chat_messages_project_fkey
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, id) ON DELETE CASCADE;

ALTER TABLE carbon_reports ADD CONSTRAINT carbon_reports_project_fkey
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, id) ON DELETE CASCADE;
ALTER TABLE carbon_reports ADD CONSTRAINT carbon_reports_file_fkey
    FOREIGN KEY (tenant_id, file_id) REFERENCES files (tenant_id, id) ON DELETE SET NULL (file_id);

ALTER TABLE pipeline_runs ADD CONSTRAINT pipeline_runs_project_fkey
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, id) ON DELETE CASCADE;
ALTER TABLE pipeline_runs ADD CONSTRAINT pipeline_runs_file_fkey
    FOREIGN KEY (tenant_id, file_id) REFERENCES files (tenant_id, id) ON DELETE SET NULL (file_id);

-- Indexes: tenant_id leads, matching the RLS predicate (index condition, see the ADR spike) --

DROP INDEX IF EXISTS idx_files_project_id;
DROP INDEX IF EXISTS idx_chunks_project_id;
DROP INDEX IF EXISTS idx_chunks_file_id;
DROP INDEX IF EXISTS idx_chat_messages_project_id;
DROP INDEX IF EXISTS idx_carbon_reports_project_id;
DROP INDEX IF EXISTS idx_pipeline_runs_project_id;

CREATE INDEX idx_projects_tenant_id ON projects (tenant_id);
CREATE INDEX idx_files_tenant_project ON files (tenant_id, project_id);
-- chunks (tenant_id, project_id) is covered by chunks_tenant_id_project_id_id_key.
CREATE INDEX idx_chunks_tenant_file ON chunks (tenant_id, file_id);
CREATE INDEX idx_chunk_embeddings_tenant_project ON chunk_embeddings (tenant_id, project_id);
CREATE INDEX idx_chat_messages_tenant_project ON chat_messages (tenant_id, project_id, user_id);
CREATE INDEX idx_carbon_reports_tenant_project ON carbon_reports (tenant_id, project_id);
CREATE INDEX idx_carbon_reports_tenant_file ON carbon_reports (tenant_id, file_id);
CREATE INDEX idx_pipeline_runs_tenant_project ON pipeline_runs (tenant_id, project_id);
CREATE INDEX idx_pipeline_runs_tenant_file ON pipeline_runs (tenant_id, file_id);
CREATE INDEX idx_projects_created_by ON projects (created_by);
CREATE INDEX idx_files_uploaded_by ON files (uploaded_by);
CREATE INDEX idx_chat_messages_user_id ON chat_messages (user_id);
-- idx_chunk_embeddings_hnsw (global HNSW, vector_cosine_ops) is kept; see 0004 and
-- search_similar_chunks for the iterative-scan settings that keep recall under RLS.

-- Runtime-role privileges ------------------------------------------------------------------
-- Default privileges (backend/db/roles.sql) granted DML on the new tables to the app role.
-- Tenants and their IdP mappings are managed by the owner (tenant CLI) only: revoke writes from
-- every grantee except the owner. backend/db/roles.sql does the same when re-run.
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT DISTINCT c.relname, a.grantee::regrole::text AS grantee
        FROM pg_class c
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.relnamespace = to_regnamespace(current_schema())
          AND c.relname IN ('tenants', 'tenant_identities')
          AND a.grantee <> 0
          AND a.grantee <> c.relowner
          AND a.privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')
    LOOP
        EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON %I FROM %s', r.relname, r.grantee);
    END LOOP;
END $$;
