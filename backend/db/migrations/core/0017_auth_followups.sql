-- Local-account follow-ups. See docs/authentication.md.
--
-- 1. "New sign-in" notice: `local_auth_session_client_seen` tells whether a user's other
--    sessions (open or ended, until purged) already came from the same client (User-Agent and
--    truncated IP prefix), so the API emails a security notice for unknown clients only.
-- 2. Email retry queue: `local_email_outbox` keeps the emails whose delivery failed, to be
--    retried with backoff by the housekeeping. Global (no tenant: emails go to users), and like
--    the credential tables of core/0008 the runtime role has no privilege on it: every access
--    goes through the `local_auth_email_*` functions. The payload (recipient, link with its
--    one-time token, message) is AES-256-GCM encrypted by the API (row id as associated data);
--    a row never outlives its `expires_at` (the link's own expiry, or EMAIL_RETRY_MAX_AGE).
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

CREATE TABLE local_email_outbox (
    id              UUID PRIMARY KEY,
    kind            TEXT NOT NULL CHECK (kind ~ '^[a-z_]{1,40}$'),
    payload         TEXT NOT NULL CHECK (payload LIKE 'v1.%'),
    attempts        INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
    next_attempt_at TIMESTAMPTZ NOT NULL,
    expires_at      TIMESTAMPTZ NOT NULL,
    last_error      TEXT CHECK (char_length(last_error) <= 200),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_local_email_outbox_due ON local_email_outbox (next_attempt_at);

-- Queue a failed email (its first attempt already failed).
CREATE FUNCTION local_auth_email_enqueue(
    p_id UUID, p_kind TEXT, p_payload TEXT, p_retry_in INTERVAL, p_expires_at TIMESTAMPTZ, p_error TEXT)
RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    INSERT INTO local_email_outbox (id, kind, payload, next_attempt_at, expires_at, last_error)
    VALUES (p_id, p_kind, p_payload, now() + p_retry_in, p_expires_at, left(p_error, 200))
$$;

-- Emails due for a retry (oldest first), at most `p_limit`.
CREATE FUNCTION local_auth_email_due(p_limit INTEGER)
RETURNS TABLE (id UUID, kind TEXT, payload TEXT, attempts INTEGER)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT o.id, o.kind, o.payload, o.attempts FROM local_email_outbox o
    WHERE o.next_attempt_at <= now() AND o.expires_at > now()
    ORDER BY o.next_attempt_at, o.id
    LIMIT greatest(p_limit, 0)
$$;

-- Delivered (or given up): delete the row.
CREATE FUNCTION local_auth_email_done(p_id UUID)
RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    DELETE FROM local_email_outbox WHERE id = p_id
$$;

-- Another failed attempt: schedule the next one.
CREATE FUNCTION local_auth_email_retry_later(p_id UUID, p_retry_in INTERVAL, p_error TEXT)
RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE local_email_outbox
    SET attempts = attempts + 1, next_attempt_at = now() + p_retry_in, last_error = left(p_error, 200)
    WHERE id = p_id
$$;

-- Delete expired emails (no retention: their links are dead and must not linger). Returns the count.
CREATE FUNCTION local_auth_email_purge()
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_deleted INTEGER;
BEGIN
    DELETE FROM local_email_outbox WHERE expires_at <= now();
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END $$;

-- The runtime role reaches the outbox through the functions only (as core/0008 does for the
-- credential tables): revoke what default privileges may have granted.
DO $$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT DISTINCT a.grantee::regrole::text AS grantee
        FROM pg_class c
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.oid = to_regclass('local_email_outbox') AND a.grantee <> 0 AND a.grantee <> c.relowner
    LOOP
        EXECUTE format('REVOKE ALL ON local_email_outbox FROM %s', r.grantee);
    END LOOP;
    REVOKE ALL ON local_email_outbox FROM PUBLIC;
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
