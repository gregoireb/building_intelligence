-- Local-account sessions and housekeeping (ticket #211). See docs/authentication.md#sessions.
--
-- 1. Each refresh token family is a session. It now records the client of its last sign-in or
--    refresh: the User-Agent (truncated to 256 characters) and a truncated IP prefix (/24 for
--    IPv4, /48 for IPv6, computed by the API; the full address is never stored).
-- 2. New SECURITY DEFINER functions (same rules as core/0008: owner-owned, executable by the
--    runtime role only, never by PUBLIC):
--      local_auth_set_session_client   record the client of an open session
--      local_auth_list_sessions        a user's open sessions (no token material)
--      local_auth_revoke_user_session  revoke one session of a user (checks ownership)
--      local_auth_revoke_other_sessions revoke every open session of a user but one
--      local_auth_purge                delete expired/revoked sessions and used/expired reset
--                                      tokens older than a retention interval
--    Tenant invitations are tenant-owned (RLS forced): the API purges them per tenant.

ALTER TABLE refresh_token_families
    ADD COLUMN user_agent TEXT CHECK (char_length(user_agent) <= 256),
    ADD COLUMN ip_prefix  TEXT CHECK (char_length(ip_prefix) <= 64);

CREATE FUNCTION local_auth_set_session_client(p_family_id UUID, p_user_agent TEXT, p_ip_prefix TEXT)
RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE refresh_token_families
    SET user_agent = left(nullif(btrim(p_user_agent), ''), 256),
        ip_prefix = left(nullif(btrim(p_ip_prefix), ''), 64)
    WHERE id = p_family_id AND revoked_at IS NULL
$$;

-- Open sessions: not revoked, within their absolute lifetime and holding a current (unused,
-- unexpired) refresh token, i.e. not idle-expired.
CREATE FUNCTION local_auth_list_sessions(p_user_id UUID)
RETURNS TABLE (id UUID, created_at TIMESTAMPTZ, last_used_at TIMESTAMPTZ, expires_at TIMESTAMPTZ,
               user_agent TEXT, ip_prefix TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT f.id, f.created_at, f.last_used_at, f.expires_at, f.user_agent, f.ip_prefix
    FROM refresh_token_families f
    WHERE f.user_id = p_user_id AND f.revoked_at IS NULL AND f.expires_at > now()
      AND EXISTS (
          SELECT 1 FROM refresh_tokens t
          WHERE t.family_id = f.id AND t.used_at IS NULL AND t.expires_at > now())
    ORDER BY f.last_used_at DESC, f.id
$$;

-- Revoke one open session of a user. FALSE when unknown, another user's or already revoked.
CREATE FUNCTION local_auth_revoke_user_session(p_user_id UUID, p_family_id UUID, p_reason TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    UPDATE refresh_token_families SET revoked_at = now(), revoked_reason = p_reason
    WHERE id = p_family_id AND user_id = p_user_id AND revoked_at IS NULL;
    RETURN FOUND;
END $$;

-- Revoke every open session of a user except `p_keep` (NULL: all). Returns the number revoked.
CREATE FUNCTION local_auth_revoke_other_sessions(p_user_id UUID, p_keep UUID, p_reason TEXT)
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_revoked INTEGER;
BEGIN
    UPDATE refresh_token_families SET revoked_at = now(), revoked_reason = p_reason
    WHERE user_id = p_user_id AND revoked_at IS NULL AND id IS DISTINCT FROM p_keep;
    GET DIAGNOSTICS v_revoked = ROW_COUNT;
    RETURN v_revoked;
END $$;

-- Housekeeping: delete what has been dead for longer than `p_retention`.
--   sessions        revoked, past their absolute lifetime, or whose every token expired
--                   (their refresh tokens go with them, ON DELETE CASCADE)
--   refresh_tokens  rotated tokens of live sessions, once expired
--   reset_tokens    used or expired password reset tokens
CREATE FUNCTION local_auth_purge(p_retention INTERVAL)
RETURNS TABLE (purged_sessions INTEGER, purged_refresh_tokens INTEGER, purged_reset_tokens INTEGER)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_cutoff TIMESTAMPTZ := now() - greatest(p_retention, INTERVAL '0');
BEGIN
    DELETE FROM refresh_token_families f
    WHERE f.revoked_at < v_cutoff
       OR f.expires_at < v_cutoff
       OR NOT EXISTS (SELECT 1 FROM refresh_tokens t WHERE t.family_id = f.id AND t.expires_at >= v_cutoff);
    GET DIAGNOSTICS purged_sessions = ROW_COUNT;

    DELETE FROM refresh_tokens t WHERE t.used_at IS NOT NULL AND t.expires_at < v_cutoff;
    GET DIAGNOSTICS purged_refresh_tokens = ROW_COUNT;

    DELETE FROM password_reset_tokens r
    WHERE r.expires_at < v_cutoff OR r.used_at < v_cutoff;
    GET DIAGNOSTICS purged_reset_tokens = ROW_COUNT;
    RETURN NEXT;
END $$;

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
