-- Local-account follow-ups. See docs/authentication.md.
--
-- 1. "New sign-in" notice: `local_auth_session_client_seen` tells whether a user's other
--    sessions (open or ended, until purged) already came from the same client (User-Agent and
--    truncated IP prefix), so the API emails a security notice for unknown clients only.
--
-- SECURITY DEFINER functions follow core/0008: owned by the schema owner, executable by the
-- runtime role only, never by PUBLIC.

-- 'first' (the user has no other session), 'known' (another session had the same client) or
-- 'new'. NULL values compare equal (a client without User-Agent is one client).
CREATE FUNCTION local_auth_session_client_seen(
    p_user_id UUID, p_family_id UUID, p_user_agent TEXT, p_ip_prefix TEXT)
RETURNS TEXT
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM refresh_token_families f
            WHERE f.user_id = p_user_id AND f.id IS DISTINCT FROM p_family_id) THEN 'first'
        WHEN EXISTS (
            SELECT 1 FROM refresh_token_families f
            WHERE f.user_id = p_user_id AND f.id IS DISTINCT FROM p_family_id
              AND f.user_agent IS NOT DISTINCT FROM left(nullif(btrim(p_user_agent), ''), 256)
              AND f.ip_prefix IS NOT DISTINCT FROM left(nullif(btrim(p_ip_prefix), ''), 64)) THEN 'known'
        ELSE 'new'
    END
$$;

-- Privileges: as in core/0008, only the runtime role (every role holding INSERT on `users`,
-- the owner excepted) may execute the local_auth_* functions.
DO $$
DECLARE
    r RECORD;
    f RECORD;
BEGIN
    FOR f IN
        SELECT p.oid::regprocedure::text AS signature
        FROM pg_proc p
        WHERE p.pronamespace = to_regnamespace(current_schema()) AND p.proname LIKE 'local\_auth\_%'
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
END $$;
