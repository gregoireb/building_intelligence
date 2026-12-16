-- Role-based access control: memberships and IdP role mappings (ADR 0002, plan step 10).
--
--   tenant_memberships    (tenant, user) -> tenant role (tenant_admin | auditor | member),
--                         can_create_projects, status. `managed_by = 'idp'` when the role was
--                         derived from token groups/roles through tenant_role_mappings at login.
--   project_memberships   (tenant, project, user) -> project role.
--   tenant_role_mappings  IdP group/role claim value -> tenant role, per tenant.
--
-- All three are tenant-owned: `tenant_id` defaulting to the transaction's tenant, composite
-- foreign keys so a membership can never reference another tenant's project or member, and the
-- forced row-level security policy of 0004. `users` stays shared across tenants: the API exposes
-- users only through queries joined to `tenant_memberships` (RLS-scoped).

CREATE TABLE tenant_memberships (
    tenant_id           UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    user_id             UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tenant_role         TEXT NOT NULL DEFAULT 'member'
                        CHECK (tenant_role IN ('tenant_admin', 'auditor', 'member')),
    can_create_projects BOOLEAN NOT NULL DEFAULT false,
    managed_by          TEXT NOT NULL DEFAULT 'app' CHECK (managed_by IN ('app', 'idp')),
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at        TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, user_id)
);
CREATE INDEX idx_tenant_memberships_user_id ON tenant_memberships (user_id);
CREATE INDEX idx_tenant_memberships_admins ON tenant_memberships (tenant_id)
    WHERE tenant_role = 'tenant_admin' AND status = 'active';

CREATE TABLE project_memberships (
    tenant_id    UUID   NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    project_id   BIGINT NOT NULL,
    user_id      UUID   NOT NULL,
    project_role TEXT   NOT NULL
                 CHECK (project_role IN ('project_manager', 'inspector', 'reviewer', 'viewer')),
    granted_by   UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    granted_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, project_id, user_id),
    CONSTRAINT project_memberships_project_fkey
        FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, id) ON DELETE CASCADE,
    CONSTRAINT project_memberships_member_fkey
        FOREIGN KEY (tenant_id, user_id) REFERENCES tenant_memberships (tenant_id, user_id) ON DELETE CASCADE
);
CREATE INDEX idx_project_memberships_tenant_user ON project_memberships (tenant_id, user_id);

CREATE TABLE tenant_role_mappings (
    tenant_id           UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    idp_value           TEXT NOT NULL CHECK (idp_value <> ''),  -- an entry of the groups or roles claim
    tenant_role         TEXT NOT NULL CHECK (tenant_role IN ('tenant_admin', 'auditor', 'member')),
    can_create_projects BOOLEAN NOT NULL DEFAULT false,
    created_by          UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, idp_value)
);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['tenant_memberships', 'project_memberships', 'tenant_role_mappings']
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

-- Backfill, one tenant at a time (RLS is forced, also for the owner running this migration):
-- users who already left a trace in a tenant become members; project creators become the
-- project's project_manager. Projects without a known creator get no member (tenant admins see
-- every project and assign managers).
DO $$
DECLARE tenant record;
BEGIN
    FOR tenant IN SELECT id FROM tenants LOOP
        PERFORM set_config('app.tenant_id', tenant.id::text, true);
        INSERT INTO tenant_memberships (tenant_id, user_id)
        SELECT tenant.id, author FROM (
            SELECT created_by AS author FROM projects WHERE created_by IS NOT NULL
            UNION SELECT uploaded_by FROM files WHERE uploaded_by IS NOT NULL
            UNION SELECT user_id FROM chat_messages WHERE user_id IS NOT NULL
        ) authors
        ON CONFLICT DO NOTHING;
        INSERT INTO project_memberships (tenant_id, project_id, user_id, project_role, granted_by)
        SELECT tenant.id, id, created_by, 'project_manager', NULL
        FROM projects WHERE created_by IS NOT NULL
        ON CONFLICT DO NOTHING;
    END LOOP;
    PERFORM set_config('app.tenant_id', '', true);
END $$;
