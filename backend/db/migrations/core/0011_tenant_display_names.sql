-- Tenant display names (ticket #213).
--
-- `tenants.name` (0003) becomes the tenant's display name, shown in the tenant switcher and
-- returned by /api/v1/me as `available_tenants: [{slug, name}]`:
--
-- 1. Existing rows: a blank name falls back to the slug; names are trimmed and capped at
--    200 characters (CHECK below).
-- 2. New rows: a BEFORE INSERT/UPDATE trigger trims the name and defaults a missing or blank
--    one to the slug (a column DEFAULT cannot reference another column).
-- 3. `tenant_set_name(name)`: the runtime role stays read-only on `tenants` (tenant registry);
--    a tenant admin renames their tenant through this SECURITY DEFINER function, owned by the
--    schema owner. It only ever updates the row of the transaction's tenant
--    (`app_current_tenant()`, set by `tenant_tx`), so it cannot rename another tenant; the API
--    checks the `tenant.manage_settings` permission and audits the change.

UPDATE tenants SET name = slug WHERE name IS NULL OR btrim(name) = '';
UPDATE tenants SET name = left(btrim(name), 200) WHERE name <> left(btrim(name), 200);

ALTER TABLE tenants
    ADD CONSTRAINT tenants_name_check CHECK (name = btrim(name) AND char_length(name) BETWEEN 1 AND 200);

CREATE FUNCTION tenants_default_name() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp
AS $$
BEGIN
    NEW.name := coalesce(nullif(btrim(NEW.name), ''), NEW.slug);
    RETURN NEW;
END $$;

CREATE TRIGGER tenants_default_name
    BEFORE INSERT OR UPDATE OF name, slug ON tenants
    FOR EACH ROW EXECUTE FUNCTION tenants_default_name();

-- Rename the current tenant. Returns the updated row, or no row when no tenant is set.
CREATE FUNCTION tenant_set_name(p_name TEXT)
RETURNS TABLE (id UUID, slug TEXT, name TEXT)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE tenants t SET name = p_name
    WHERE t.id = app_current_tenant()
    RETURNING t.id, t.slug, t.name
$$;

-- Privileges: not executable by PUBLIC; the runtime role (every role holding INSERT on `users`,
-- owner excepted, as in 0008) gets EXECUTE. backend/db/roles.sql does the same when re-run.
DO $$
DECLARE
    r RECORD;
BEGIN
    REVOKE ALL ON FUNCTION tenant_set_name(TEXT) FROM PUBLIC;
    FOR r IN
        SELECT DISTINCT a.grantee::regrole::text AS grantee
        FROM pg_class c
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.oid = to_regclass('users')
          AND a.grantee <> 0
          AND a.grantee <> c.relowner
          AND a.privilege_type = 'INSERT'
    LOOP
        EXECUTE format('GRANT EXECUTE ON FUNCTION tenant_set_name(TEXT) TO %s', r.grantee);
    END LOOP;
END $$;
