-- Hardening of tenant isolation (ADR 0001) and project-membership row-level security (ADR 0002
-- "Optional hardening").
--
-- 1. Tenant registry. `tenants` gets RLS (enabled, not forced: the owner role keeps managing the
--    registry with `python -m backend.tenants`, and the SECURITY DEFINER functions below run as
--    the owner): the runtime role reads only the row of `app_current_tenant()`.
--    `tenant_identities` gets RLS with no policy for the runtime role and loses every privilege
--    of it. The lookups the API really needs before a tenant is known go through SECURITY DEFINER
--    functions that answer one question each and cannot list the registry:
--      tenant_lookup_by_identity(issuer, external_ids[])  token (iss, tenant claim) -> tenants
--      tenant_lookup_by_ids(ids[])                         local-account token `tenants` claim
--      tenant_lookup_by_slug(slug)                         AUTH_DEV_TENANT, CLI, eval harness
--    and the invitation purge, which used to list every tenant, becomes
--      local_auth_purge_invitations(retention)
--
-- 2. Break-glass role `bi_ops` (created NOLOGIN NOBYPASSRLS by backend/db/roles.sql, never by a
--    migration: the owner role cannot create roles). Instead of BYPASSRLS, which leaves no trace
--    in the database, every tenant-owned table and the registry get a permissive policy
--    `ops_break_glass` that only holds while the session has an open break-glass window:
--      SELECT ops_break_glass_begin('INC-123: reason');   -- logged in ops_access_log, max 4 h
--      ... cross-tenant queries ...
--      SELECT ops_break_glass_end();
--    `ops_access_log` is append-only (trigger), not readable by the runtime role, and a window
--    opened in the current transaction does not count, so a rolled-back begin row cannot hide a
--    read. Runbook: docs/database.md "Break-glass access".
--
-- 3. Project membership (defence in depth behind the API checks). A RESTRICTIVE policy
--    `project_access` on `projects` and every table carrying `project_id` (memberships excepted)
--    is AND-ed with `tenant_isolation`: a row is visible only when
--      - the transaction declares it sees every project of the tenant: `app.all_projects_reason`
--        set by `tenant_tx` from `TenantContext.all_projects` (background jobs: ingestion,
--        relocation, eval; AUTH_ENFORCEMENT other than `enforce`). Never implicit: a unit of work
--        without user and without reason sees no project row;
--      - or the user (`app.user_id`) is an active tenant admin or auditor (tenant-wide roles,
--        backend.core.rbac.TENANT_WIDE_ROLES);
--      - or the user holds a role on that project (`project_memberships`, active membership);
--      - or a break-glass window is open.
--    New projects: the insert check also accepts `created_by = app_current_user()` (the creator
--    is added as project manager in the same transaction). `app_project_exists(id)` lets the API
--    tell "hidden" (audited 404) from "missing" without seeing the row.
--    `tenant_memberships` and `project_memberships` stay tenant-scoped only (they are the access
--    control lists the policies read).

-- --------------------------------------------------------------------------- break-glass log

CREATE TABLE ops_access_log (
    id            BIGSERIAL PRIMARY KEY,
    event         TEXT NOT NULL CHECK (event IN ('begin', 'end')),
    begin_id      BIGINT REFERENCES ops_access_log(id),
    session_role  TEXT NOT NULL DEFAULT session_user,    -- the person's login role
    acting_role   TEXT NOT NULL DEFAULT current_user,    -- bi_ops after SET ROLE
    backend_pid   INTEGER NOT NULL DEFAULT pg_backend_pid(),
    session_token UUID NOT NULL,                         -- also kept in the session setting app.break_glass_token
    client_addr   INET DEFAULT inet_client_addr(),
    xact_id       XID8 NOT NULL DEFAULT pg_current_xact_id(),
    reason        TEXT,
    expires_at    TIMESTAMPTZ,
    at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((event = 'begin') = (begin_id IS NULL)),
    CHECK (event = 'end' OR (char_length(reason) >= 10 AND expires_at IS NOT NULL))
);
CREATE INDEX idx_ops_access_log_session ON ops_access_log (session_token);

CREATE FUNCTION ops_access_log_append_only() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'ops_access_log is append-only (% refused)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;

CREATE TRIGGER ops_access_log_append_only
    BEFORE UPDATE OR DELETE ON ops_access_log
    FOR EACH ROW EXECUTE FUNCTION ops_access_log_append_only();
CREATE TRIGGER ops_access_log_no_truncate
    BEFORE TRUNCATE ON ops_access_log
    FOR EACH STATEMENT EXECUTE FUNCTION ops_access_log_append_only();

-- The current role can use the privileges of `bi_ops` (false when the role does not exist).
CREATE FUNCTION app_is_ops_role() RETURNS BOOLEAN
LANGUAGE sql STABLE
AS $$
    SELECT coalesce((SELECT pg_has_role(current_user, r.oid, 'USAGE') FROM pg_roles r WHERE r.rolname = 'bi_ops'), false)
$$;

-- The break-glass token of this session (set by ops_break_glass_begin), NULL when unset.
CREATE FUNCTION app_break_glass_token() RETURNS UUID
LANGUAGE sql STABLE
AS $$ SELECT NULLIF(current_setting('app.break_glass_token', true), '')::uuid $$;

-- True while this session has an open, unexpired break-glass window committed by an earlier
-- transaction (same backend, same login role, same session token). Never reads ops_access_log for other roles (they have no privilege on it).
CREATE FUNCTION app_break_glass_active() RETURNS BOOLEAN
LANGUAGE plpgsql STABLE
AS $$
BEGIN
    IF NOT app_is_ops_role() THEN
        RETURN false;
    END IF;
    RETURN EXISTS (
        SELECT 1 FROM ops_access_log b
        WHERE b.event = 'begin'
          AND b.session_token = app_break_glass_token()
          AND b.backend_pid = pg_backend_pid()
          AND b.session_role = session_user
          AND b.expires_at > now()
          AND b.xact_id IS DISTINCT FROM pg_current_xact_id_if_assigned()
          AND NOT EXISTS (SELECT 1 FROM ops_access_log e WHERE e.event = 'end' AND e.begin_id = b.id)
    );
END $$;

-- Open a break-glass window for this session (run it in its own transaction: autocommit).
CREATE FUNCTION ops_break_glass_begin(p_reason TEXT, p_duration INTERVAL DEFAULT interval '1 hour')
RETURNS BIGINT
LANGUAGE plpgsql
AS $$
DECLARE
    v_id    BIGINT;
    v_token UUID := coalesce(app_break_glass_token(), gen_random_uuid());
BEGIN
    IF NOT app_is_ops_role() THEN
        RAISE EXCEPTION 'break-glass access needs the bi_ops role (current role: %)', current_user
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF char_length(btrim(coalesce(p_reason, ''))) < 10 THEN
        RAISE EXCEPTION 'give a reason of at least 10 characters (incident or ticket reference)';
    END IF;
    IF p_duration IS NULL OR p_duration <= interval '0' OR p_duration > interval '4 hours' THEN
        RAISE EXCEPTION 'the break-glass window must last between 0 and 4 hours';
    END IF;
    INSERT INTO ops_access_log (event, session_token, reason, expires_at)
    VALUES ('begin', v_token, btrim(p_reason), now() + p_duration)
    RETURNING id INTO v_id;
    PERFORM set_config('app.break_glass_token', v_token::TEXT, false);
    RAISE LOG 'break-glass window % opened by % (as %) until %: %',
        v_id, session_user, current_user, now() + p_duration, btrim(p_reason);
    RAISE NOTICE 'break-glass window % open until % (usable from the next transaction)', v_id, now() + p_duration;
    RETURN v_id;
END $$;

-- Close every open break-glass window of this session; returns how many were closed.
CREATE FUNCTION ops_break_glass_end() RETURNS INTEGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_count INTEGER;
BEGIN
    IF NOT app_is_ops_role() THEN
        RAISE EXCEPTION 'break-glass access needs the bi_ops role (current role: %)', current_user
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    INSERT INTO ops_access_log (event, begin_id, session_token)
    SELECT 'end', b.id, b.session_token
    FROM ops_access_log b
    WHERE b.event = 'begin'
      AND b.session_token = app_break_glass_token()
      AND NOT EXISTS (SELECT 1 FROM ops_access_log e WHERE e.event = 'end' AND e.begin_id = b.id);
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RAISE LOG 'break-glass: % window(s) closed by % (as %)', v_count, session_user, current_user;
    RETURN v_count;
END $$;

-- --------------------------------------------------------------------------- project scope

CREATE FUNCTION app_all_projects_reason() RETURNS TEXT
LANGUAGE sql STABLE PARALLEL SAFE
AS $$ SELECT NULLIF(current_setting('app.all_projects_reason', true), '') $$;

-- Every project of the current tenant is visible: declared job / non-enforcing mode, tenant-wide
-- role of the current user (keep in sync with backend.core.rbac.TENANT_WIDE_ROLES), break-glass.
CREATE FUNCTION app_sees_all_projects() RETURNS BOOLEAN
LANGUAGE sql STABLE
AS $$
    SELECT app_all_projects_reason() IS NOT NULL
        OR app_break_glass_active()
        OR EXISTS (
            SELECT 1 FROM tenant_memberships m
            WHERE m.tenant_id = app_current_tenant()
              AND m.user_id = app_current_user()
              AND m.status = 'active'
              AND m.tenant_role IN ('tenant_admin', 'auditor')
        )
$$;

-- Projects of the current tenant where the current user holds a role (active membership).
CREATE FUNCTION app_member_project_ids() RETURNS BIGINT[]
LANGUAGE sql STABLE
AS $$
    SELECT coalesce(array_agg(pm.project_id), '{}')
    FROM project_memberships pm
    JOIN tenant_memberships m ON m.tenant_id = pm.tenant_id AND m.user_id = pm.user_id
    WHERE pm.tenant_id = app_current_tenant()
      AND pm.user_id = app_current_user()
      AND m.status = 'active'
$$;

-- Whether a project exists in the current tenant, visible or not (the API answers 404 either
-- way, but audits the denial for a hidden project). Returns a boolean only.
CREATE FUNCTION app_project_exists(p_project_id BIGINT) RETURNS BOOLEAN
LANGUAGE plpgsql
AS $$
DECLARE
    v_previous TEXT := current_setting('app.all_projects_reason', true);
    v_found    BOOLEAN;
BEGIN
    PERFORM set_config('app.all_projects_reason', 'project_exists_check', true);
    v_found := EXISTS (SELECT 1 FROM projects WHERE id = p_project_id);
    PERFORM set_config('app.all_projects_reason', coalesce(v_previous, ''), true);
    RETURN v_found;
END $$;

-- --------------------------------------------------------------------------- policies

DO $$
DECLARE
    t text;
BEGIN
    -- Break-glass on every tenant-owned table (OR-ed with tenant_isolation).
    FOR t IN
        SELECT c.relname FROM pg_class c
        WHERE c.relnamespace = to_regnamespace(current_schema())
          AND c.relkind IN ('r', 'p') AND c.relrowsecurity AND c.relforcerowsecurity
        ORDER BY c.relname
    LOOP
        EXECUTE format(
            'CREATE POLICY ops_break_glass ON %I '
            'USING ((SELECT app_break_glass_active())) '
            'WITH CHECK ((SELECT app_break_glass_active()))',
            t);
    END LOOP;

    -- Project membership (AND-ed with the permissive policies).
    EXECUTE 'CREATE POLICY project_access ON projects AS RESTRICTIVE '
            'USING ((SELECT app_sees_all_projects()) OR id = ANY ((SELECT app_member_project_ids())::BIGINT[])) '
            'WITH CHECK ((SELECT app_sees_all_projects()) OR id = ANY ((SELECT app_member_project_ids())::BIGINT[]) '
            'OR (created_by IS NOT NULL AND created_by = app_current_user()))';
    FOREACH t IN ARRAY ARRAY['files', 'chunks', 'chunk_embeddings', 'chat_messages', 'carbon_reports',
                             'pipeline_runs', 'project_corpora']
    LOOP
        EXECUTE format(
            'CREATE POLICY project_access ON %I AS RESTRICTIVE '
            'USING ((SELECT app_sees_all_projects()) OR project_id = ANY ((SELECT app_member_project_ids())::BIGINT[])) '
            'WITH CHECK ((SELECT app_sees_all_projects()) OR project_id = ANY ((SELECT app_member_project_ids())::BIGINT[]))',
            t);
    END LOOP;
END $$;

-- Tenant registry: the runtime role sees its own tenant only, never the identity mappings.
ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_self ON tenants FOR SELECT USING (id = app_current_tenant());
CREATE POLICY ops_break_glass ON tenants FOR SELECT USING ((SELECT app_break_glass_active()));
ALTER TABLE tenant_identities ENABLE ROW LEVEL SECURITY;
CREATE POLICY ops_break_glass ON tenant_identities FOR SELECT USING ((SELECT app_break_glass_active()));

-- --------------------------------------------------------------------------- registry lookups

CREATE FUNCTION tenant_lookup_by_identity(p_issuer TEXT, p_external_ids TEXT[])
RETURNS TABLE (id UUID, slug TEXT, name TEXT, status TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT DISTINCT t.id, t.slug, t.name, t.status
    FROM tenant_identities i
    JOIN tenants t ON t.id = i.tenant_id
    WHERE i.issuer = p_issuer AND i.external_id = ANY (p_external_ids[1:64])
    ORDER BY t.slug
$$;

CREATE FUNCTION tenant_lookup_by_ids(p_ids UUID[])
RETURNS TABLE (id UUID, slug TEXT, name TEXT, status TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT t.id, t.slug, t.name, t.status FROM tenants t WHERE t.id = ANY (p_ids[1:64]) ORDER BY t.slug
$$;

CREATE FUNCTION tenant_lookup_by_slug(p_slug TEXT)
RETURNS TABLE (id UUID, slug TEXT, name TEXT, status TEXT, created_at TIMESTAMPTZ)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT t.id, t.slug, t.name, t.status, t.created_at FROM tenants t WHERE t.slug = p_slug
$$;

-- Accepted, revoked or expired invitations older than the retention, in every tenant (purge job).
-- tenant_invitations is RLS-forced for the owner too: the tenant is set for each one.
CREATE FUNCTION local_auth_purge_invitations(p_retention INTERVAL)
RETURNS BIGINT
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_previous TEXT := current_setting('app.tenant_id', true);
    v_tenant   UUID;
    v_count    BIGINT;
    v_total    BIGINT := 0;
BEGIN
    FOR v_tenant IN SELECT t.id FROM tenants t ORDER BY t.slug LOOP
        PERFORM set_config('app.tenant_id', v_tenant::TEXT, true);
        DELETE FROM tenant_invitations
        WHERE accepted_at < now() - p_retention
           OR revoked_at < now() - p_retention
           OR expires_at < now() - p_retention;
        GET DIAGNOSTICS v_count = ROW_COUNT;
        v_total := v_total + v_count;
    END LOOP;
    PERFORM set_config('app.tenant_id', coalesce(v_previous, ''), true);
    RETURN v_total;
END $$;

-- --------------------------------------------------------------------------- privileges
-- Default privileges (backend/db/roles.sql) granted DML on ops_access_log to the runtime role,
-- and tenant_identities was readable: revoke everything from every grantee except the owner.
-- The lookup and purge functions are not executable by PUBLIC; the runtime role (every role
-- holding INSERT on `users`, owner excepted, as in 0008) gets EXECUTE. The break-glass functions
-- are for bi_ops only. backend/db/roles.sql does the same when re-run.
DO $$
DECLARE
    r RECORD;
    f RECORD;
    ops_exists BOOLEAN := to_regrole('bi_ops') IS NOT NULL;
BEGIN
    FOR r IN
        SELECT DISTINCT c.relname, a.grantee::regrole::text AS grantee
        FROM pg_class c
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.relnamespace = to_regnamespace(current_schema())
          AND c.relname IN ('ops_access_log', 'tenant_identities')
          AND a.grantee <> 0
          AND a.grantee <> c.relowner
    LOOP
        EXECUTE format('REVOKE ALL ON %I FROM %s', r.relname, r.grantee);
    END LOOP;

    FOR f IN
        SELECT p.oid::regprocedure::text AS signature
        FROM pg_proc p
        WHERE p.pronamespace = to_regnamespace(current_schema())
          AND (p.proname LIKE 'tenant\_lookup\_%' OR p.proname = 'local_auth_purge_invitations')
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f.signature);
        FOR r IN
            SELECT DISTINCT a.grantee::regrole::text AS grantee
            FROM pg_class c
            CROSS JOIN LATERAL aclexplode(c.relacl) a
            WHERE c.oid = to_regclass('users')
              AND a.grantee <> 0
              AND a.grantee <> c.relowner
              AND a.privilege_type = 'INSERT'
        LOOP
            EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %s', f.signature, r.grantee);
        END LOOP;
    END LOOP;

    REVOKE ALL ON FUNCTION ops_break_glass_begin(TEXT, INTERVAL) FROM PUBLIC;
    REVOKE ALL ON FUNCTION ops_break_glass_end() FROM PUBLIC;
    IF ops_exists THEN
        GRANT EXECUTE ON FUNCTION ops_break_glass_begin(TEXT, INTERVAL), ops_break_glass_end() TO bi_ops;
        GRANT SELECT, INSERT ON ops_access_log TO bi_ops;
        GRANT USAGE, SELECT ON SEQUENCE ops_access_log_id_seq TO bi_ops;
        GRANT SELECT ON tenants, tenant_identities TO bi_ops;
        FOR r IN
            SELECT c.relname FROM pg_class c
            WHERE c.relnamespace = to_regnamespace(current_schema())
              AND c.relkind IN ('r', 'p') AND c.relrowsecurity AND c.relforcerowsecurity
        LOOP
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO bi_ops', r.relname);
        END LOOP;
        REVOKE UPDATE, DELETE, TRUNCATE ON audit_events FROM bi_ops;
    END IF;
END $$;
