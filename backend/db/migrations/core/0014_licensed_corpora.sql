-- Tenant-scoped licensed corpora (ADR 0001 "Licensed corpora", ticket #85): "bring your own
-- norms" (DTU, Eurocodes, DIN, label referentials).
--
-- A corpus belongs to one tenant and is never shared. Its documents and chunks are linked to the
-- corpus, not to a project; a project's assistant retrieves from a corpus only when the corpus is
-- enabled for that project (`project_corpora`) and its licence has not expired.
--
--   corpora                   corpus + licence metadata (name, licensor, expiry, notes)
--   project_corpora           which corpora a project's assistant may retrieve from
--   corpus_files              uploaded documents (tenants/<t>/corpora/<c>/files/<id>_<name>)
--   corpus_chunks             extracted text units; ids come from the `chunks` sequence, so a
--                             chunk id is unique across project and corpus chunks (citations,
--                             provenance records)
--   corpus_chunk_embeddings   vectors, tenant_id / corpus_id denormalized (filter without a join)
--
-- Separate tables rather than nullable `project_id` on files/chunks: project code paths (file
-- listings, metrics, carbon, provenance) can never pick up corpus rows by accident, and every
-- composite foreign key stays fully enforced (no NULL key columns).
--
-- Every table is tenant-owned: `tenant_id DEFAULT app_current_tenant()`, composite foreign keys
-- through (tenant_id, ...), row-level security enabled + forced with the `tenant_isolation`
-- policy of 0004.

CREATE TABLE corpora (
    id                 BIGSERIAL PRIMARY KEY,
    tenant_id          UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    name               TEXT NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 200),
    description        TEXT CHECK (description IS NULL OR length(description) <= 2000),
    licence_name       TEXT NOT NULL CHECK (length(btrim(licence_name)) BETWEEN 1 AND 200),
    licensor           TEXT CHECK (licensor IS NULL OR length(licensor) <= 200),
    licence_expires_at TIMESTAMPTZ,  -- NULL: no expiry; expired corpora are never retrieved
    licence_notes      TEXT CHECK (licence_notes IS NULL OR length(licence_notes) <= 4000),
    created_by         UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT corpora_tenant_id_id_key UNIQUE (tenant_id, id)
);
CREATE UNIQUE INDEX idx_corpora_tenant_name ON corpora (tenant_id, lower(btrim(name)));

CREATE TABLE project_corpora (
    tenant_id  UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    project_id BIGINT NOT NULL,
    corpus_id  BIGINT NOT NULL,
    enabled_by UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    enabled_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, project_id, corpus_id),
    CONSTRAINT project_corpora_project_fkey
        FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, id) ON DELETE CASCADE,
    CONSTRAINT project_corpora_corpus_fkey
        FOREIGN KEY (tenant_id, corpus_id) REFERENCES corpora (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX idx_project_corpora_tenant_corpus ON project_corpora (tenant_id, corpus_id);

CREATE TABLE corpus_files (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    corpus_id    BIGINT NOT NULL,
    filename     TEXT NOT NULL,
    file_type    TEXT NOT NULL,
    storage_key  TEXT NOT NULL,
    sha256       TEXT CHECK (sha256 IS NULL OR sha256 ~ '^[0-9a-f]{64}$'),
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'processing', 'success', 'partial', 'failed')),
    chunk_count  INTEGER NOT NULL DEFAULT 0,
    error_msg    TEXT,
    uploaded_by  UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at TIMESTAMPTZ,
    CONSTRAINT corpus_files_tenant_corpus_id_key UNIQUE (tenant_id, corpus_id, id),
    CONSTRAINT corpus_files_corpus_fkey
        FOREIGN KEY (tenant_id, corpus_id) REFERENCES corpora (tenant_id, id) ON DELETE CASCADE,
    -- bound to the row's own tenant and corpus, no "." / ".." segments
    CONSTRAINT corpus_files_storage_key_chk CHECK (
        left(storage_key, length('tenants/' || tenant_id::text || '/corpora/' || corpus_id::text || '/files/'))
            = 'tenants/' || tenant_id::text || '/corpora/' || corpus_id::text || '/files/'
        AND storage_key !~ '(^|/)\.\.?(/|$)'
    )
);

CREATE TABLE corpus_chunks (
    id          BIGINT PRIMARY KEY DEFAULT nextval('chunks_id_seq'),
    tenant_id   UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    corpus_id   BIGINT NOT NULL,
    file_id     BIGINT NOT NULL,
    source_type TEXT NOT NULL,
    text        TEXT NOT NULL,
    metadata    JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT corpus_chunks_tenant_corpus_id_key UNIQUE (tenant_id, corpus_id, id),
    CONSTRAINT corpus_chunks_file_fkey
        FOREIGN KEY (tenant_id, corpus_id, file_id) REFERENCES corpus_files (tenant_id, corpus_id, id)
        ON DELETE CASCADE
);
CREATE INDEX idx_corpus_chunks_tenant_file ON corpus_chunks (tenant_id, file_id);

CREATE TABLE corpus_chunk_embeddings (
    chunk_id  BIGINT PRIMARY KEY,
    tenant_id UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    corpus_id BIGINT NOT NULL,
    embedding vector({{EMBEDDING_DIM}}) NOT NULL,
    -- the denormalized (tenant_id, corpus_id) must match the chunk's
    CONSTRAINT corpus_chunk_embeddings_chunk_fkey
        FOREIGN KEY (tenant_id, corpus_id, chunk_id) REFERENCES corpus_chunks (tenant_id, corpus_id, id)
        ON DELETE CASCADE
);
CREATE INDEX idx_corpus_chunk_embeddings_tenant_corpus ON corpus_chunk_embeddings (tenant_id, corpus_id);
CREATE INDEX idx_corpus_chunk_embeddings_hnsw
    ON corpus_chunk_embeddings USING hnsw (embedding vector_cosine_ops);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['corpora', 'project_corpora', 'corpus_files', 'corpus_chunks',
                             'corpus_chunk_embeddings']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I '
            'USING (tenant_id = app_current_tenant()) '
            'WITH CHECK (tenant_id = app_current_tenant())',
            t);
    END LOOP;
END $$;
