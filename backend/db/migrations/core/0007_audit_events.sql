-- Append-only audit log (ADR 0002, plan step 18).
--
-- One row per security-relevant write (project/file/member/role changes, chat clears, exports)
-- and per denied authorization decision. Tenant-owned with the forced RLS policy of 0004.
--
-- Append-only, twice over:
--   1. the runtime role keeps SELECT and INSERT only (UPDATE, DELETE, TRUNCATE revoked here and
--      by backend/db/roles.sql when roles are re-provisioned);
--   2. a trigger rejects UPDATE, DELETE and TRUNCATE for every role, the owner included.
-- A retention purge is an explicit owner operation: disable the trigger in the same
-- transaction (see docs/database.md).
-- No foreign key on user_id: audit rows outlive users and must never be rewritten (SET NULL).

CREATE TABLE audit_events (
    id         BIGSERIAL PRIMARY KEY,
    tenant_id  UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    user_id    UUID DEFAULT app_current_user(),
    action     TEXT NOT NULL CHECK (action <> ''),  -- permission string, e.g. 'files.delete'
    resource   TEXT NOT NULL,                       -- e.g. 'project:12/file:40'
    outcome    TEXT NOT NULL CHECK (outcome IN ('allowed', 'denied')),
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    request_id TEXT,
    details    JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX idx_audit_events_tenant_id ON audit_events (tenant_id, id DESC);
CREATE INDEX idx_audit_events_tenant_user ON audit_events (tenant_id, user_id, id DESC);

ALTER TABLE audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_events FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON audit_events
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());

CREATE FUNCTION audit_events_append_only() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only (% refused)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;

CREATE TRIGGER audit_events_append_only
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_append_only();
CREATE TRIGGER audit_events_no_truncate
    BEFORE TRUNCATE ON audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION audit_events_append_only();

-- Default privileges (backend/db/roles.sql) granted full DML to the app role: keep INSERT and
-- SELECT only, for every grantee except the owner.
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT DISTINCT a.grantee::regrole::text AS grantee
        FROM pg_class c
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.oid = 'audit_events'::regclass
          AND a.grantee <> 0
          AND a.grantee <> c.relowner
          AND a.privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE')
    LOOP
        EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON audit_events FROM %s', r.grantee);
    END LOOP;
END $$;
