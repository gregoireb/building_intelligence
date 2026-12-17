-- Per-tenant module enablement (ADR 0003, plan step 15).
--
-- One row per (tenant, module) whose state was set explicitly. A module without a row follows
-- its `default_enabled` flag in the registry (backend/modules/registry.py); core modules are
-- always enabled and never stored. `module_key` is validated against the registry by the
-- application at write time; rows for modules no longer shipped are ignored.
--
-- Tenant-owned with the forced row-level security policy of 0004. Disabling a module keeps its
-- data (rows stay, RLS still applies); re-enabling restores access.

CREATE TABLE tenant_modules (
    tenant_id  UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    module_key TEXT NOT NULL CHECK (module_key ~ '^[a-z][a-z0-9_]{0,62}$'),
    enabled    BOOLEAN NOT NULL,
    settings   JSONB NOT NULL DEFAULT '{}'::jsonb,  -- module-specific per-tenant settings (reserved)
    updated_by UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, module_key)
);

ALTER TABLE tenant_modules ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_modules FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenant_modules
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());

-- Existing tenants keep every module they use today (carbon, cadastre), recorded explicitly so
-- a later change of a module's default does not switch it off under them. One tenant at a time:
-- RLS is forced, also for the owner running this migration.
DO $$
DECLARE tenant record;
BEGIN
    FOR tenant IN SELECT id FROM tenants LOOP
        PERFORM set_config('app.tenant_id', tenant.id::text, true);
        INSERT INTO tenant_modules (tenant_id, module_key, enabled, updated_by)
        VALUES (tenant.id, 'carbon', true, NULL), (tenant.id, 'cadastre', true, NULL)
        ON CONFLICT DO NOTHING;
    END LOOP;
    PERFORM set_config('app.tenant_id', '', true);
END $$;
