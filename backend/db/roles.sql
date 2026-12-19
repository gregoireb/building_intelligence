-- Database roles for Building Intelligence (ADR 0001): run as a SUPERUSER, connected to the
-- application database. Idempotent: safe to re-run (it also rotates the passwords).
--
--   owner role (bi_owner): owns the schema, runs migrations (DATABASE_MIGRATION_URL).
--   app role   (bi_app):   API and workers (DATABASE_URL). NOSUPERUSER NOBYPASSRLS, DML only,
--                          so row-level security applies to it.
--   bi_ops:                 break-glass role (migration core/0015), fixed name, cluster-wide.
--                          NOLOGIN NOBYPASSRLS: operators log in with their own role, are granted
--                          bi_ops, `SET ROLE bi_ops` and open an audited window with
--                          ops_break_glass_begin(reason) (docs/database.md "Break-glass access").
--
-- Parameters are read from session settings so the same file serves every entry point:
--   bi.owner_role, bi.owner_password, bi.app_role, bi.app_password
-- Entry points:
--   - docker/db/initdb.d/10-bi-roles.sh   (first initialization of the Compose volume)
--   - python -m backend.db.roles          (existing databases, see docs/database.md)
--   - tests/conftest.py                   (throw-away test databases and roles)
--
-- On a database created by the former `init_db()` (objects owned by the superuser) it also
-- transfers ownership of existing relations and functions in schema `public` to the owner
-- role, extension members excepted, and grants DML on them to the app role.

-- Not a trusted extension: only a superuser can create it; migrations then find it present.
CREATE EXTENSION IF NOT EXISTS vector;

DO $roles$
DECLARE
    owner_role     text := current_setting('bi.owner_role');
    owner_password text := current_setting('bi.owner_password');
    app_role       text := current_setting('bi.app_role');
    app_password   text := current_setting('bi.app_password');
    role_name      text;
    read_only_tbl  text;
    obj            record;
    ops_role       constant text := 'bi_ops';
BEGIN
    IF coalesce(owner_role, '') = '' OR coalesce(app_role, '') = '' THEN
        RAISE EXCEPTION 'bi.owner_role and bi.app_role must be set';
    END IF;
    IF owner_role = app_role THEN
        RAISE EXCEPTION 'owner and app roles must differ (got %)', owner_role;
    END IF;
    IF coalesce(owner_password, '') = '' OR coalesce(app_password, '') = '' THEN
        RAISE EXCEPTION 'bi.owner_password and bi.app_password must be set';
    END IF;

    FOREACH role_name IN ARRAY ARRAY[owner_role, app_role] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name AND (rolsuper OR rolbypassrls)) THEN
            RAISE EXCEPTION 'role % exists and is a superuser or has BYPASSRLS; refusing to use it', role_name;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('CREATE ROLE %I', role_name);
        END IF;
        EXECUTE format(
            'ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L',
            role_name,
            CASE WHEN role_name = owner_role THEN owner_password ELSE app_password END
        );
        EXECUTE format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO %I', current_database(), role_name);
    END LOOP;

    -- Break-glass role: created once per cluster (shared by every database of the server, so
    -- creation tolerates a concurrent run), altered only when its attributes drifted.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = ops_role) THEN
        BEGIN
            EXECUTE format('CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', ops_role);
        EXCEPTION WHEN duplicate_object OR unique_violation THEN
            NULL;  -- created concurrently
        END;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = ops_role
               AND (rolsuper OR rolbypassrls OR rolcanlogin OR rolcreaterole OR rolcreatedb OR rolreplication)) THEN
        EXECUTE format('ALTER ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', ops_role);
    END IF;
    FOREACH role_name IN ARRAY ARRAY[owner_role, app_role] LOOP
        IF pg_has_role(role_name, ops_role, 'MEMBER') THEN
            RAISE EXCEPTION 'role % is a member of %; the owner and app roles must not hold break-glass access',
                role_name, ops_role;
        END IF;
    END LOOP;

    EXECUTE format('GRANT USAGE, CREATE ON SCHEMA public TO %I', owner_role);
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', ops_role);
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', app_role);
    EXECUTE format('REVOKE CREATE ON SCHEMA public FROM %I', app_role);

    -- Adopt objects created before the role split (former init_db() run as the superuser).
    FOR obj IN
        SELECT c.relkind, c.relname
        FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
          AND c.relowner <> owner_role::regrole
          -- extension members (pgvector) stay with the extension owner
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend d
              WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
          -- serial / identity sequences follow their table
          AND NOT (c.relkind = 'S' AND EXISTS (
              SELECT 1 FROM pg_depend d
              WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
                AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')))
        ORDER BY c.relkind = 'S', c.relname
    LOOP
        EXECUTE format(
            'ALTER %s public.%I OWNER TO %I',
            CASE obj.relkind
                WHEN 'S' THEN 'SEQUENCE'
                WHEN 'v' THEN 'VIEW'
                WHEN 'm' THEN 'MATERIALIZED VIEW'
                WHEN 'f' THEN 'FOREIGN TABLE'
                ELSE 'TABLE'
            END,
            obj.relname,
            owner_role
        );
    END LOOP;

    FOR obj IN
        SELECT p.oid::regprocedure AS signature,
               CASE p.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END AS kind
        FROM pg_proc p
        WHERE p.pronamespace = 'public'::regnamespace
          AND p.prokind IN ('f', 'p')
          AND p.proowner <> owner_role::regrole
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend d
              WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e')
    LOOP
        EXECUTE format('ALTER %s %s OWNER TO %I', obj.kind, obj.signature, owner_role);
    END LOOP;

    -- Runtime role: DML on existing and future tables, sequences for BIGSERIAL ids.
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I', app_role);
    EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', app_role);
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
        owner_role, app_role);
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %I',
        owner_role, app_role);

    -- The migration history and the tenant registry (managed with `python -m backend.tenants`
    -- as the owner) are read-only for the runtime role.
    -- tenant_identities is private since migration 0015 (lookups through tenant_lookup_*).
    FOREACH read_only_tbl IN ARRAY ARRAY['schema_migrations', 'tenants'] LOOP
        IF to_regclass('public.' || read_only_tbl) IS NOT NULL THEN
            EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.%I FROM %I', read_only_tbl, app_role);
        END IF;
    END LOOP;

    -- The audit log is append-only for the runtime role (INSERT and SELECT only).
    IF to_regclass('public.audit_events') IS NOT NULL THEN
        EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON public.audit_events FROM %I', app_role);
    END IF;

    -- Local-account credential tables (migrations 0008, 0009, 0017): no direct privilege for the runtime
    -- role; it goes through the SECURITY DEFINER `local_auth_*` functions (not PUBLIC).
    -- Same for the identity mappings and the break-glass log (migration 0015).
    FOREACH read_only_tbl IN ARRAY ARRAY['local_credentials', 'refresh_token_families', 'refresh_tokens',
                                         'password_reset_tokens', 'local_mfa_totp', 'local_mfa_recovery_codes',
                                         'local_mfa_challenges', 'local_email_outbox',
                                         'local_webauthn_credentials', 'tenant_identities',
                                         'ops_access_log'] LOOP
        IF to_regclass('public.' || read_only_tbl) IS NOT NULL THEN
            EXECUTE format('REVOKE ALL ON public.%I FROM %I', read_only_tbl, app_role);
            EXECUTE format('REVOKE ALL ON public.%I FROM %I', read_only_tbl, ops_role);
        END IF;
    END LOOP;
    FOR obj IN
        SELECT p.oid::regprocedure AS signature
        FROM pg_proc p
        WHERE p.pronamespace = 'public'::regnamespace
          -- tenant_set_name (migration 0011): a tenant admin renames their own tenant only.
          -- audit_events_purge(_all) (migration 0016): retention purge of the transaction's tenant / of every tenant.
          -- tenant_lookup_* (migration 0015): registry lookups before the tenant is known.
          AND (p.proname LIKE 'local\_auth\_%' OR p.proname IN ('tenant_set_name', 'audit_events_purge', 'audit_events_purge_all')
               OR p.proname LIKE 'tenant\_lookup\_%')
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', obj.signature);
        EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I', obj.signature, app_role);
    END LOOP;

    -- Break-glass role (migration 0015): DML on the RLS-forced tenant tables (visible only inside
    -- an open window, see the ops_break_glass policies), read on the registry, append to the
    -- break-glass log, nothing on shared tables without RLS (users, credentials).
    FOR obj IN
        SELECT c.relname, c.relforcerowsecurity
        FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND c.relrowsecurity
    LOOP
        IF obj.relforcerowsecurity THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO %I', obj.relname, ops_role);
        ELSE
            EXECUTE format('GRANT SELECT ON public.%I TO %I', obj.relname, ops_role);
        END IF;
    END LOOP;
    IF to_regclass('public.audit_events') IS NOT NULL THEN
        EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON public.audit_events FROM %I', ops_role);
    END IF;
    IF to_regclass('public.ops_access_log') IS NOT NULL THEN
        EXECUTE format('GRANT SELECT, INSERT ON public.ops_access_log TO %I', ops_role);
    END IF;
    EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', ops_role);
    FOR obj IN
        SELECT p.oid::regprocedure AS signature
        FROM pg_proc p
        WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ('ops_break_glass_begin', 'ops_break_glass_end')
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', obj.signature);
        EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I', obj.signature, ops_role);
    END LOOP;
END
$roles$;
