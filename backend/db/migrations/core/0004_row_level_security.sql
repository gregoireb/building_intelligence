-- Row-level security on every tenant-owned table (ADR 0001, implementation plan step 7).
--
-- ENABLE + FORCE: FORCE makes the table owner subject to the policies too. Superusers and
-- BYPASSRLS roles still bypass them, hence the runtime-role guard in backend/db/bootstrap.py.
-- USING filters reads, UPDATE and DELETE targets; WITH CHECK rejects inserting or moving a row
-- into another tenant ("new row violates row-level security policy").
-- Without `app.tenant_id` (set per transaction by backend/db/tenancy.py `tenant_tx`),
-- app_current_tenant() is NULL: zero rows are visible and every insert is rejected.
--
-- New tenant-owned tables (modules, ADR 0003) must get the same treatment; the catalog test
-- in tests/integration/test_row_level_security.py fails otherwise.

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['projects', 'files', 'chunks', 'chunk_embeddings', 'chat_messages',
                             'carbon_reports', 'pipeline_runs']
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
