-- Local password accounts (ticket #206): credentials, refresh token families, password reset
-- tokens and tenant invitations. See docs/authentication.md#local-accounts.
--
-- 1. Credential tables, shared (no tenant: the login path runs before a tenant is known):
--      local_credentials       user -> email, argon2id hash, lockout counters
--      refresh_token_families  one per sign-in session (absolute expiry, revocation)
--      refresh_tokens          SHA-256 of each opaque refresh token of a family (rotation)
--      password_reset_tokens   SHA-256 of single-use, expiring reset tokens
--    The runtime role has NO privilege on them (it cannot SELECT a single hash): every access
--    goes through the SECURITY DEFINER functions `local_auth_*` below, owned by the schema owner
--    and executable by the runtime role only. Each function reads or writes one user's row,
--    found by email, user id or token hash, so a compromised runtime role (SQL injection in
--    another query) still cannot dump password hashes in bulk.
-- 2. `tenant_invitations` is tenant-owned with the forced `tenant_isolation` policy: an
--    invitation token carries its tenant id (`<tenant uuid>.<secret>`), so accepting one runs
--    in an ordinary tenant transaction.
-- 3. `local_auth_member_tenants(user)` lists the active tenants where a user has an active
--    membership. `tenant_memberships` is RLS-forced for the owner too, so the function sets
--    `app.tenant_id` to each active tenant in turn (exactly what `tenant_tx` does) and restores
--    the caller's value at the end. It runs at login and refresh only, never per request.

CREATE TABLE local_credentials (
    user_id             UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    email               TEXT NOT NULL UNIQUE CHECK (email <> '' AND email = lower(email)),
    password_hash       TEXT NOT NULL CHECK (password_hash LIKE '$argon2id$%'),
    password_changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    failed_attempts     INTEGER NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
    last_failed_at      TIMESTAMPTZ,
    locked_until        TIMESTAMPTZ,
    last_login_at       TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE refresh_token_families (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at     TIMESTAMPTZ NOT NULL,  -- absolute session lifetime, never extended
    last_used_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at     TIMESTAMPTZ,
    revoked_reason TEXT CHECK (revoked_reason IN (
        'logout', 'reuse_detected', 'password_changed', 'password_reset', 'user_disabled', 'admin'))
);
CREATE INDEX idx_refresh_token_families_user ON refresh_token_families (user_id) WHERE revoked_at IS NULL;

CREATE TABLE refresh_tokens (
    token_hash BYTEA PRIMARY KEY CHECK (octet_length(token_hash) = 32),  -- SHA-256
    family_id  UUID NOT NULL REFERENCES refresh_token_families(id) ON DELETE CASCADE,
    issued_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at    TIMESTAMPTZ  -- set when rotated; presenting it again is reuse
);
CREATE INDEX idx_refresh_tokens_family ON refresh_tokens (family_id);

CREATE TABLE password_reset_tokens (
    token_hash BYTEA PRIMARY KEY CHECK (octet_length(token_hash) = 32),
    user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at    TIMESTAMPTZ
);
CREATE INDEX idx_password_reset_tokens_user ON password_reset_tokens (user_id);

-- Tenant invitations (tenant-owned, RLS forced) -------------------------------------------

CREATE TABLE tenant_invitations (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    email               TEXT NOT NULL CHECK (email <> '' AND email = lower(email)),
    tenant_role         TEXT NOT NULL CHECK (tenant_role IN ('tenant_admin', 'auditor', 'member')),
    can_create_projects BOOLEAN NOT NULL DEFAULT false,
    token_hash          BYTEA NOT NULL CHECK (octet_length(token_hash) = 32),
    invited_by          UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at          TIMESTAMPTZ NOT NULL,
    accepted_at         TIMESTAMPTZ,
    accepted_by         UUID REFERENCES users(id) ON DELETE SET NULL,
    revoked_at          TIMESTAMPTZ,
    UNIQUE (tenant_id, token_hash),
    UNIQUE (tenant_id, id)
);
-- At most one open invitation per email and tenant (re-inviting revokes the previous one).
CREATE UNIQUE INDEX idx_tenant_invitations_open ON tenant_invitations (tenant_id, email)
    WHERE accepted_at IS NULL AND revoked_at IS NULL;

ALTER TABLE tenant_invitations ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_invitations FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenant_invitations
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());

-- Credential access functions (SECURITY DEFINER, owner) -----------------------------------
-- `SET search_path = public, pg_temp`: a caller cannot shadow the tables with temp objects.

CREATE FUNCTION local_auth_credential_by_email(p_email TEXT)
RETURNS TABLE (user_id UUID, email TEXT, password_hash TEXT, failed_attempts INTEGER,
               locked_until TIMESTAMPTZ, user_status TEXT, display_name TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT c.user_id, c.email, c.password_hash, c.failed_attempts, c.locked_until, u.status, u.display_name
    FROM local_credentials c JOIN users u ON u.id = c.user_id
    WHERE c.email = lower(btrim(p_email))
$$;

CREATE FUNCTION local_auth_credential_by_user(p_user_id UUID)
RETURNS TABLE (user_id UUID, email TEXT, password_hash TEXT, failed_attempts INTEGER,
               locked_until TIMESTAMPTZ, user_status TEXT, display_name TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT c.user_id, c.email, c.password_hash, c.failed_attempts, c.locked_until, u.status, u.display_name
    FROM local_credentials c JOIN users u ON u.id = c.user_id
    WHERE c.user_id = p_user_id
$$;

CREATE FUNCTION local_auth_create_credential(p_user_id UUID, p_email TEXT, p_password_hash TEXT)
RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    INSERT INTO local_credentials (user_id, email, password_hash)
    VALUES (p_user_id, lower(btrim(p_email)), p_password_hash)
$$;

-- One failed attempt; every `p_max_attempts` consecutive failures lock the account for
-- `p_lockout`. Returns the lock end (NULL when not locked).
CREATE FUNCTION local_auth_register_failure(p_user_id UUID, p_max_attempts INTEGER, p_lockout INTERVAL)
RETURNS TIMESTAMPTZ
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_attempts INTEGER;
    v_locked   TIMESTAMPTZ;
BEGIN
    UPDATE local_credentials
    SET failed_attempts = failed_attempts + 1, last_failed_at = now()
    WHERE user_id = p_user_id
    RETURNING failed_attempts, locked_until INTO v_attempts, v_locked;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF p_max_attempts > 0 AND v_attempts >= p_max_attempts THEN
        UPDATE local_credentials SET failed_attempts = 0, locked_until = now() + p_lockout
        WHERE user_id = p_user_id
        RETURNING locked_until INTO v_locked;
    END IF;
    RETURN CASE WHEN v_locked > now() THEN v_locked END;
END $$;

-- Successful sign-in: clear the counters; optionally store a re-computed hash (new parameters).
CREATE FUNCTION local_auth_register_success(p_user_id UUID, p_new_hash TEXT)
RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE local_credentials
    SET failed_attempts = 0, locked_until = NULL, last_login_at = now(),
        password_hash = COALESCE(p_new_hash, password_hash)
    WHERE user_id = p_user_id
$$;

-- New password (change or reset): clears the lockout and revokes every open session.
-- Returns the number of sessions revoked.
CREATE FUNCTION local_auth_set_password(p_user_id UUID, p_password_hash TEXT, p_reason TEXT)
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_revoked INTEGER;
BEGIN
    UPDATE local_credentials
    SET password_hash = p_password_hash, password_changed_at = now(), failed_attempts = 0, locked_until = NULL
    WHERE user_id = p_user_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no local credential for this user' USING ERRCODE = 'no_data_found';
    END IF;
    UPDATE refresh_token_families SET revoked_at = now(), revoked_reason = p_reason
    WHERE user_id = p_user_id AND revoked_at IS NULL;
    GET DIAGNOSTICS v_revoked = ROW_COUNT;
    RETURN v_revoked;
END $$;

-- A new session: one family and its first refresh token. Returns the family id.
CREATE FUNCTION local_auth_open_session(
    p_user_id UUID, p_token_hash BYTEA, p_token_ttl INTERVAL, p_session_ttl INTERVAL)
RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_family UUID;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM local_credentials WHERE user_id = p_user_id) THEN
        RAISE EXCEPTION 'no local credential for this user' USING ERRCODE = 'no_data_found';
    END IF;
    INSERT INTO refresh_token_families (user_id, expires_at)
    VALUES (p_user_id, now() + p_session_ttl)
    RETURNING id INTO v_family;
    INSERT INTO refresh_tokens (token_hash, family_id, expires_at)
    VALUES (p_token_hash, v_family, LEAST(now() + p_token_ttl, now() + p_session_ttl));
    RETURN v_family;
END $$;

-- Rotation with reuse detection. Outcomes:
--   rotated   the token was current: it is now used, `p_new_hash` is the family's new token
--   reused    the token was already rotated: the family is revoked (stolen token replayed)
--   revoked   the family was revoked earlier, or the user is disabled / has no credential
--   expired   the token or the session is past its lifetime
--   unknown   no such token
CREATE FUNCTION local_auth_rotate_refresh(p_old_hash BYTEA, p_new_hash BYTEA, p_token_ttl INTERVAL)
RETURNS TABLE (outcome TEXT, user_id UUID, family_id UUID)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_token  refresh_tokens%ROWTYPE;
    v_family refresh_token_families%ROWTYPE;
    v_active BOOLEAN;
BEGIN
    SELECT * INTO v_token FROM refresh_tokens t WHERE t.token_hash = p_old_hash FOR UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'unknown'::TEXT, NULL::UUID, NULL::UUID;
        RETURN;
    END IF;
    SELECT * INTO v_family FROM refresh_token_families f WHERE f.id = v_token.family_id FOR UPDATE;
    IF v_family.revoked_at IS NOT NULL THEN
        RETURN QUERY SELECT 'revoked'::TEXT, v_family.user_id, v_family.id;
        RETURN;
    END IF;
    IF v_token.used_at IS NOT NULL THEN
        UPDATE refresh_token_families SET revoked_at = now(), revoked_reason = 'reuse_detected'
        WHERE id = v_family.id;
        RETURN QUERY SELECT 'reused'::TEXT, v_family.user_id, v_family.id;
        RETURN;
    END IF;
    IF v_token.expires_at <= now() OR v_family.expires_at <= now() THEN
        RETURN QUERY SELECT 'expired'::TEXT, v_family.user_id, v_family.id;
        RETURN;
    END IF;
    SELECT u.status = 'active' INTO v_active
    FROM users u JOIN local_credentials c ON c.user_id = u.id
    WHERE u.id = v_family.user_id;
    IF NOT coalesce(v_active, false) THEN
        UPDATE refresh_token_families SET revoked_at = now(), revoked_reason = 'user_disabled'
        WHERE id = v_family.id;
        RETURN QUERY SELECT 'revoked'::TEXT, v_family.user_id, v_family.id;
        RETURN;
    END IF;
    UPDATE refresh_tokens SET used_at = now() WHERE token_hash = p_old_hash;
    INSERT INTO refresh_tokens (token_hash, family_id, expires_at)
    VALUES (p_new_hash, v_family.id, LEAST(now() + p_token_ttl, v_family.expires_at));
    UPDATE refresh_token_families SET last_used_at = now() WHERE id = v_family.id;
    RETURN QUERY SELECT 'rotated'::TEXT, v_family.user_id, v_family.id;
END $$;

-- Revoke the family of any of its tokens (logout). Returns the family, if found.
CREATE FUNCTION local_auth_revoke_session(p_token_hash BYTEA, p_reason TEXT)
RETURNS TABLE (user_id UUID, family_id UUID)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE refresh_token_families f
    SET revoked_at = coalesce(f.revoked_at, now()), revoked_reason = coalesce(f.revoked_reason, p_reason)
    FROM refresh_tokens t
    WHERE t.token_hash = p_token_hash AND f.id = t.family_id
    RETURNING f.user_id, f.id
$$;

-- Revoke every open session of a user. Returns the number revoked.
CREATE FUNCTION local_auth_revoke_user_sessions(p_user_id UUID, p_reason TEXT)
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_revoked INTEGER;
BEGIN
    UPDATE refresh_token_families SET revoked_at = now(), revoked_reason = p_reason
    WHERE user_id = p_user_id AND revoked_at IS NULL;
    GET DIAGNOSTICS v_revoked = ROW_COUNT;
    RETURN v_revoked;
END $$;

-- Per-request check of a local access token's session (`sid` claim): open and not expired,
-- user active with a local credential.
CREATE FUNCTION local_auth_session_active(p_family_id UUID, p_user_id UUID)
RETURNS BOOLEAN
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM refresh_token_families f
        JOIN users u ON u.id = f.user_id
        JOIN local_credentials c ON c.user_id = f.user_id
        WHERE f.id = p_family_id AND f.user_id = p_user_id
          AND f.revoked_at IS NULL AND f.expires_at > now() AND u.status = 'active'
    )
$$;

-- Password reset tokens: creating one invalidates the user's previous unused ones.
CREATE FUNCTION local_auth_create_reset_token(p_user_id UUID, p_token_hash BYTEA, p_ttl INTERVAL)
RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    DELETE FROM password_reset_tokens WHERE user_id = p_user_id AND (used_at IS NULL OR expires_at <= now());
    INSERT INTO password_reset_tokens (token_hash, user_id, expires_at) VALUES (p_token_hash, p_user_id, now() + p_ttl);
END $$;

-- Single use: returns the user id and marks the token used, or NULL when unknown, used or expired.
CREATE FUNCTION local_auth_consume_reset_token(p_token_hash BYTEA)
RETURNS UUID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE password_reset_tokens SET used_at = now()
    WHERE token_hash = p_token_hash AND used_at IS NULL AND expires_at > now()
    RETURNING user_id
$$;

-- Active tenants where the user holds an active membership (login and refresh). See header.
CREATE FUNCTION local_auth_member_tenants(p_user_id UUID)
RETURNS TABLE (tenant_id UUID, slug TEXT)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_previous TEXT := current_setting('app.tenant_id', true);
    v_tenant   RECORD;
BEGIN
    FOR v_tenant IN SELECT t.id, t.slug FROM tenants t WHERE t.status = 'active' ORDER BY t.slug LOOP
        PERFORM set_config('app.tenant_id', v_tenant.id::TEXT, true);
        IF EXISTS (
            SELECT 1 FROM tenant_memberships m
            WHERE m.tenant_id = v_tenant.id AND m.user_id = p_user_id AND m.status = 'active'
        ) THEN
            tenant_id := v_tenant.id;
            slug := v_tenant.slug;
            RETURN NEXT;
        END IF;
    END LOOP;
    PERFORM set_config('app.tenant_id', coalesce(v_previous, ''), true);
END $$;

-- Privileges --------------------------------------------------------------------------------
-- Default privileges (backend/db/roles.sql) granted DML on the new credential tables to the
-- runtime role: revoke everything from every grantee except the owner. The functions are not
-- executable by PUBLIC; the runtime role (every role holding INSERT on `users`, owner excepted)
-- gets EXECUTE. backend/db/roles.sql does the same when re-run.
DO $$
DECLARE
    r RECORD;
    f RECORD;
BEGIN
    FOR r IN
        SELECT DISTINCT c.relname, a.grantee::regrole::text AS grantee
        FROM pg_class c
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.relnamespace = to_regnamespace(current_schema())
          AND c.relname IN ('local_credentials', 'refresh_token_families', 'refresh_tokens', 'password_reset_tokens')
          AND a.grantee <> 0
          AND a.grantee <> c.relowner
    LOOP
        EXECUTE format('REVOKE ALL ON %I FROM %s', r.relname, r.grantee);
    END LOOP;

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
