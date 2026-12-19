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
-- 3. WebAuthn / passkeys: `local_webauthn_credentials` holds the public key credentials of local
--    accounts, an additional second factor next to TOTP (see docs/authentication.md#passkeys).
--    Global and function-only like the other credential tables (`local_auth_webauthn_*`).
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

-- WebAuthn credentials ------------------------------------------------------------------

CREATE TABLE local_webauthn_credentials (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id       UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_id BYTEA NOT NULL UNIQUE CHECK (octet_length(credential_id) BETWEEN 16 AND 1023),
    public_key    BYTEA NOT NULL CHECK (octet_length(public_key) <= 2048),  -- COSE_Key
    sign_count    BIGINT NOT NULL DEFAULT 0 CHECK (sign_count >= 0),
    transports    TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    name          TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
    backed_up     BOOLEAN NOT NULL DEFAULT false,  -- synced passkey (amr swk) vs device-bound (hwk)
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at  TIMESTAMPTZ
);
CREATE INDEX idx_local_webauthn_credentials_user ON local_webauthn_credentials (user_id);

-- Register a credential; NULL when the credential id is already registered.
CREATE FUNCTION local_auth_webauthn_add(
    p_user_id UUID, p_credential_id BYTEA, p_public_key BYTEA, p_sign_count BIGINT,
    p_transports TEXT[], p_name TEXT, p_backed_up BOOLEAN)
RETURNS UUID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    INSERT INTO local_webauthn_credentials
        (user_id, credential_id, public_key, sign_count, transports, name, backed_up)
    VALUES (p_user_id, p_credential_id, p_public_key, p_sign_count, coalesce(p_transports, ARRAY[]::TEXT[]),
            p_name, p_backed_up)
    ON CONFLICT (credential_id) DO NOTHING
    RETURNING id
$$;

-- A user's credentials (no public key).
CREATE FUNCTION local_auth_webauthn_list(p_user_id UUID)
RETURNS TABLE (id UUID, credential_id BYTEA, transports TEXT[], name TEXT, backed_up BOOLEAN,
               created_at TIMESTAMPTZ, last_used_at TIMESTAMPTZ)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT c.id, c.credential_id, c.transports, c.name, c.backed_up, c.created_at, c.last_used_at
    FROM local_webauthn_credentials c WHERE c.user_id = p_user_id
    ORDER BY c.created_at, c.id
$$;

-- One credential of a user, by credential id (verification of an assertion).
CREATE FUNCTION local_auth_webauthn_get(p_user_id UUID, p_credential_id BYTEA)
RETURNS TABLE (id UUID, public_key BYTEA, sign_count BIGINT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT c.id, c.public_key, c.sign_count FROM local_webauthn_credentials c
    WHERE c.user_id = p_user_id AND c.credential_id = p_credential_id
$$;

-- Record a successful assertion: the new signature counter, only if it did not go backwards
-- (FALSE then: a cloned authenticator is suspected).
CREATE FUNCTION local_auth_webauthn_use(p_id UUID, p_sign_count BIGINT, p_backed_up BOOLEAN)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    UPDATE local_webauthn_credentials
    SET sign_count = greatest(sign_count, p_sign_count), backed_up = p_backed_up, last_used_at = now()
    WHERE id = p_id AND (p_sign_count = 0 AND sign_count = 0 OR p_sign_count > sign_count);
    RETURN FOUND;
END $$;

-- Remove one credential of a user (FALSE when unknown or someone else's).
CREATE FUNCTION local_auth_webauthn_delete(p_user_id UUID, p_id UUID)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    DELETE FROM local_webauthn_credentials WHERE id = p_id AND user_id = p_user_id;
    RETURN FOUND;
END $$;

-- Remove every credential of a user (MFA disabled or reset). Returns the count.
CREATE FUNCTION local_auth_webauthn_delete_all(p_user_id UUID)
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_deleted INTEGER;
BEGIN
    DELETE FROM local_webauthn_credentials WHERE user_id = p_user_id;
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END $$;

DO $$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT DISTINCT a.grantee::regrole::text AS grantee
        FROM pg_class c
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.oid = to_regclass('local_webauthn_credentials') AND a.grantee <> 0 AND a.grantee <> c.relowner
    LOOP
        EXECUTE format('REVOKE ALL ON local_webauthn_credentials FROM %s', r.grantee);
    END LOOP;
    REVOKE ALL ON local_webauthn_credentials FROM PUBLIC;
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
