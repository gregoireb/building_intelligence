-- Audit log retention (ADR 0002, audit log retention policy and export).
--
-- 1. `tenant_audit_settings`: one optional row per tenant holding its audit retention in days.
--    No row = the deployment default (AUDIT_RETENTION_DEFAULT_DAYS). Tenant-owned with the
--    forced RLS policy of 0004. The application enforces the configured bounds
--    (AUDIT_RETENTION_MIN_DAYS..AUDIT_RETENTION_MAX_DAYS); the CHECK below is the hard floor
--    and ceiling of the database (7 days .. 100 years).
-- 2. `audit_events_purge(p_default_days)`: the only way for the runtime role to delete audit
--    events. SECURITY DEFINER (owner), executable by the runtime role only, never by PUBLIC.
--    It deletes the events of the transaction's tenant (`app_current_tenant()`, set by
--    `tenant_tx`; RLS is forced for the owner too) older than the tenant's retention (or
--    `p_default_days` when the tenant has no setting), never younger than 7 days whatever the
--    arguments, and appends an `audit.purge` event recording what it removed. The caller
--    cannot choose the cutoff: a compromised runtime role can at worst apply the retention.
-- 3. The append-only trigger of 0007 is replaced: it still refuses UPDATE, TRUNCATE and any
--    DELETE, except a DELETE while the transaction-local flag `app.audit_purge` is 'on', which
--    only `audit_events_purge` sets (and clears). The runtime role still has no DELETE
--    privilege on the table, so it cannot use the flag directly; the owner can, as it could
--    already disable the trigger.

CREATE TABLE tenant_audit_settings (
    tenant_id      UUID PRIMARY KEY DEFAULT app_current_tenant() REFERENCES tenants(id),
    retention_days INTEGER NOT NULL CHECK (retention_days BETWEEN 7 AND 36500),
    updated_by     UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE tenant_audit_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_audit_settings FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenant_audit_settings
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());
-- Break-glass access for bi_ops (migration 0015), as on every tenant table.
CREATE POLICY ops_break_glass ON tenant_audit_settings
    USING ((SELECT app_break_glass_active()))
    WITH CHECK ((SELECT app_break_glass_active()));
DO $$
BEGIN
    IF to_regrole('bi_ops') IS NOT NULL THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON tenant_audit_settings TO bi_ops;
    END IF;
END $$;

-- Purge and date-range export scan by time.
CREATE INDEX idx_audit_events_tenant_at ON audit_events (tenant_id, at);

CREATE OR REPLACE FUNCTION audit_events_append_only() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('app.audit_purge', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'audit_events is append-only (% refused)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;

CREATE FUNCTION audit_events_purge(p_default_days INTEGER)
RETURNS TABLE (deleted BIGINT, retention_days INTEGER, cutoff TIMESTAMPTZ)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_tenant UUID := app_current_tenant();
BEGIN
    IF v_tenant IS NULL THEN
        RAISE EXCEPTION 'audit_events_purge needs a tenant (app.tenant_id)'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT s.retention_days INTO retention_days FROM tenant_audit_settings s WHERE s.tenant_id = v_tenant;
    retention_days := greatest(coalesce(retention_days, p_default_days, 36500), 7);
    cutoff := now() - make_interval(days => retention_days);

    PERFORM set_config('app.audit_purge', 'on', true);
    DELETE FROM audit_events e WHERE e.tenant_id = v_tenant AND e.at < cutoff;
    GET DIAGNOSTICS deleted = ROW_COUNT;
    PERFORM set_config('app.audit_purge', '', true);

    IF deleted > 0 THEN
        INSERT INTO audit_events (tenant_id, user_id, action, resource, outcome, details)
        VALUES (v_tenant, app_current_user(), 'audit.purge', 'audit_events', 'allowed',
                jsonb_build_object('deleted', deleted, 'retention_days', retention_days, 'cutoff', cutoff));
    END IF;
    RETURN NEXT;
END $$;

-- Every tenant in one call, for the purge job: the runtime role cannot list the tenant registry
-- (migration 0015), so the loop runs on the owner side (like local_auth_purge_invitations) and only
-- totals come back; each tenant's own `audit.purge` event carries its detail.
CREATE FUNCTION audit_events_purge_all(p_default_days INTEGER)
RETURNS TABLE (tenant_count INTEGER, deleted_count BIGINT)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_previous TEXT := current_setting('app.tenant_id', true);
    v_tenant   UUID;
    v_deleted  BIGINT;
BEGIN
    tenant_count := 0;
    deleted_count := 0;
    FOR v_tenant IN SELECT t.id FROM tenants t ORDER BY t.slug LOOP
        PERFORM set_config('app.tenant_id', v_tenant::TEXT, true);
        SELECT p.deleted INTO v_deleted FROM audit_events_purge(p_default_days) p;
        tenant_count := tenant_count + 1;
        deleted_count := deleted_count + v_deleted;
    END LOOP;
    PERFORM set_config('app.tenant_id', coalesce(v_previous, ''), true);
    RETURN NEXT;
END $$;

-- Privileges: as in 0008/0011, only the runtime role (every role holding INSERT on `users`,
-- owner excepted) may execute the function. backend/db/roles.sql does the same when re-run.
DO $$
DECLARE
    r RECORD;
BEGIN
    REVOKE ALL ON FUNCTION audit_events_purge(INTEGER) FROM PUBLIC;
    REVOKE ALL ON FUNCTION audit_events_purge_all(INTEGER) FROM PUBLIC;
    FOR r IN
        SELECT DISTINCT a.grantee::regrole::text AS grantee
        FROM pg_class c
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.oid = to_regclass('users')
          AND a.grantee <> 0
          AND a.grantee <> c.relowner
          AND a.privilege_type = 'INSERT'
    LOOP
        EXECUTE format('GRANT EXECUTE ON FUNCTION audit_events_purge(INTEGER) TO %s', r.grantee);
        EXECUTE format('GRANT EXECUTE ON FUNCTION audit_events_purge_all(INTEGER) TO %s', r.grantee);
    END LOOP;
END $$;
