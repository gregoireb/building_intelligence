-- MFA for local accounts (ticket #209): TOTP (RFC 6238), recovery codes, two-step login
-- challenges, the authentication methods of a session and a per-tenant "MFA required" policy.
-- See docs/authentication.md#mfa-for-local-accounts.
--
-- 1. Shared credential tables, like those of 0008 (the login path runs before a tenant is
--    known). The runtime role has NO privilege on them; every access goes through the
--    SECURITY DEFINER functions `local_auth_mfa_*` below, which read or write one user's rows:
--      local_mfa_totp            the TOTP secret, AES-256-GCM encrypted by the application
--                                (the database never sees it in clear), pending until confirmed
--      local_mfa_recovery_codes  SHA-256 of single-use recovery codes (~78-bit random)
--      local_mfa_challenges      SHA-256 of the short-lived token between the password step and
--                                the second factor (attempt counter, single use)
-- 2. `refresh_token_families.amr`: the methods a session was opened with (`pwd`, `otp`). Local
--    access tokens carry it as the `amr` claim; refreshing keeps it.
-- 3. `tenant_security_policies` is tenant-owned (forced `tenant_isolation` policy); the login
--    path reads the policies of a user's tenants through `local_auth_member_tenant_policies`.

CREATE TABLE local_mfa_totp (
    user_id           UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    secret_ciphertext TEXT NOT NULL CHECK (secret_ciphertext LIKE 'v1.%'),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    confirmed_at      TIMESTAMPTZ,  -- NULL: enrolment started, not active yet
    last_used_step    BIGINT        -- last accepted RFC 6238 time step (replay protection)
);

CREATE TABLE local_mfa_recovery_codes (
    code_hash  BYTEA PRIMARY KEY CHECK (octet_length(code_hash) = 32),  -- SHA-256
    user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    used_at    TIMESTAMPTZ
);
CREATE INDEX idx_local_mfa_recovery_codes_user ON local_mfa_recovery_codes (user_id);

CREATE TABLE local_mfa_challenges (
    token_hash  BYTEA PRIMARY KEY CHECK (octet_length(token_hash) = 32),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    consumed_at TIMESTAMPTZ
);
CREATE INDEX idx_local_mfa_challenges_user ON local_mfa_challenges (user_id);

ALTER TABLE refresh_token_families
    ADD COLUMN amr TEXT[] NOT NULL DEFAULT ARRAY['pwd']::TEXT[];
ALTER TABLE refresh_token_families DROP CONSTRAINT refresh_token_families_revoked_reason_check;
ALTER TABLE refresh_token_families ADD CONSTRAINT refresh_token_families_revoked_reason_check
    CHECK (revoked_reason IN (
        'logout', 'reuse_detected', 'password_changed', 'password_reset', 'user_disabled', 'admin',
        'mfa_changed'));

-- Tenant security policy (tenant-owned, RLS forced) --------------------------------------

CREATE TABLE tenant_security_policies (
    tenant_id    UUID PRIMARY KEY DEFAULT app_current_tenant() REFERENCES tenants(id),
    mfa_required BOOLEAN NOT NULL DEFAULT false,
    updated_by   UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE tenant_security_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_security_policies FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenant_security_policies
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());

-- MFA functions (SECURITY DEFINER, owner) --------------------------------------------------

-- State of a user's TOTP factor (no row: never enrolled).
CREATE FUNCTION local_auth_mfa_state(p_user_id UUID)
RETURNS TABLE (secret_ciphertext TEXT, confirmed_at TIMESTAMPTZ, last_used_step BIGINT,
               recovery_codes_remaining INTEGER)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT t.secret_ciphertext, t.confirmed_at, t.last_used_step,
           (SELECT count(*)::INTEGER FROM local_mfa_recovery_codes r
            WHERE r.user_id = t.user_id AND r.used_at IS NULL)
    FROM local_mfa_totp t
    WHERE t.user_id = p_user_id
$$;

-- Start (or restart) an enrolment with a new encrypted secret. False when MFA is already active.
CREATE FUNCTION local_auth_mfa_begin(p_user_id UUID, p_ciphertext TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM local_credentials WHERE user_id = p_user_id) THEN
        RAISE EXCEPTION 'no local credential for this user' USING ERRCODE = 'no_data_found';
    END IF;
    INSERT INTO local_mfa_totp (user_id, secret_ciphertext)
    VALUES (p_user_id, p_ciphertext)
    ON CONFLICT (user_id) DO UPDATE
        SET secret_ciphertext = EXCLUDED.secret_ciphertext, created_at = now(), last_used_step = NULL
        WHERE local_mfa_totp.confirmed_at IS NULL;
    RETURN FOUND;
END $$;

-- Activate a pending enrolment after a valid code (`p_step`) and store its recovery codes.
CREATE FUNCTION local_auth_mfa_confirm(p_user_id UUID, p_step BIGINT, p_code_hashes BYTEA[])
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    UPDATE local_mfa_totp SET confirmed_at = now(), last_used_step = p_step
    WHERE user_id = p_user_id AND confirmed_at IS NULL;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    DELETE FROM local_mfa_recovery_codes WHERE user_id = p_user_id;
    INSERT INTO local_mfa_recovery_codes (code_hash, user_id)
    SELECT h, p_user_id FROM unnest(p_code_hashes) AS h;
    RETURN true;
END $$;

-- Accept a TOTP time step once: true only when it is newer than the last accepted one (a code
-- cannot be replayed, even within its validity window). Optionally stores a re-encrypted secret
-- (encryption key rotation).
CREATE FUNCTION local_auth_mfa_use_step(p_user_id UUID, p_step BIGINT, p_new_ciphertext TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    UPDATE local_mfa_totp
    SET last_used_step = p_step, secret_ciphertext = COALESCE(p_new_ciphertext, secret_ciphertext)
    WHERE user_id = p_user_id AND confirmed_at IS NOT NULL
      AND (last_used_step IS NULL OR last_used_step < p_step);
    RETURN FOUND;
END $$;

-- Single use: true when the code was unused (it is now used).
CREATE FUNCTION local_auth_mfa_use_recovery_code(p_user_id UUID, p_code_hash BYTEA)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    UPDATE local_mfa_recovery_codes SET used_at = now()
    WHERE user_id = p_user_id AND code_hash = p_code_hash AND used_at IS NULL
      AND EXISTS (SELECT 1 FROM local_mfa_totp t WHERE t.user_id = p_user_id AND t.confirmed_at IS NOT NULL);
    RETURN FOUND;
END $$;

-- New set of recovery codes (the previous ones stop working). False when MFA is not active.
CREATE FUNCTION local_auth_mfa_replace_recovery_codes(p_user_id UUID, p_code_hashes BYTEA[])
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM local_mfa_totp WHERE user_id = p_user_id AND confirmed_at IS NOT NULL) THEN
        RETURN false;
    END IF;
    DELETE FROM local_mfa_recovery_codes WHERE user_id = p_user_id;
    INSERT INTO local_mfa_recovery_codes (code_hash, user_id)
    SELECT h, p_user_id FROM unnest(p_code_hashes) AS h;
    RETURN true;
END $$;

-- Remove the factor, its recovery codes and open challenges (disable or admin reset). Returns
-- whether a factor existed.
CREATE FUNCTION local_auth_mfa_delete(p_user_id UUID)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_found BOOLEAN;
BEGIN
    DELETE FROM local_mfa_totp WHERE user_id = p_user_id;
    v_found := FOUND;
    DELETE FROM local_mfa_recovery_codes WHERE user_id = p_user_id;
    DELETE FROM local_mfa_challenges WHERE user_id = p_user_id;
    RETURN v_found;
END $$;

-- A login challenge after a correct password. Drops the user's finished or expired challenges.
CREATE FUNCTION local_auth_mfa_create_challenge(p_user_id UUID, p_token_hash BYTEA, p_ttl INTERVAL)
RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    DELETE FROM local_mfa_challenges
    WHERE user_id = p_user_id AND (consumed_at IS NOT NULL OR expires_at <= now());
    INSERT INTO local_mfa_challenges (token_hash, user_id, expires_at) VALUES (p_token_hash, p_user_id, now() + p_ttl);
END $$;

-- Count one attempt on a challenge; returns its user while it is open, unexpired and below
-- `p_max_attempts` attempts (the attempt that reaches the limit is still checked), else NULL.
CREATE FUNCTION local_auth_mfa_challenge_attempt(p_token_hash BYTEA, p_max_attempts INTEGER)
RETURNS UUID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE local_mfa_challenges SET attempts = attempts + 1
    WHERE token_hash = p_token_hash AND consumed_at IS NULL AND expires_at > now() AND attempts < p_max_attempts
    RETURNING user_id
$$;

-- Single use: true for the first caller only.
CREATE FUNCTION local_auth_mfa_challenge_consume(p_token_hash BYTEA)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    UPDATE local_mfa_challenges SET consumed_at = now() WHERE token_hash = p_token_hash AND consumed_at IS NULL;
    RETURN FOUND;
END $$;

-- Authentication methods of a session (family): set when it opens, read at every refresh.
CREATE FUNCTION local_auth_set_session_amr(p_family_id UUID, p_user_id UUID, p_amr TEXT[])
RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE refresh_token_families SET amr = p_amr WHERE id = p_family_id AND user_id = p_user_id
$$;

CREATE FUNCTION local_auth_session_amr(p_family_id UUID)
RETURNS TEXT[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT amr FROM refresh_token_families WHERE id = p_family_id
$$;

-- Like local_auth_member_tenants (0008), with each tenant's MFA policy.
CREATE FUNCTION local_auth_member_tenant_policies(p_user_id UUID)
RETURNS TABLE (tenant_id UUID, slug TEXT, mfa_required BOOLEAN)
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
            mfa_required := coalesce(
                (SELECT p.mfa_required FROM tenant_security_policies p WHERE p.tenant_id = v_tenant.id), false);
            RETURN NEXT;
        END IF;
    END LOOP;
    PERFORM set_config('app.tenant_id', coalesce(v_previous, ''), true);
END $$;

-- Privileges --------------------------------------------------------------------------------
-- Same as 0008: no privilege for anyone but the owner on the credential tables, EXECUTE on the
-- new functions for the runtime role only (backend/db/roles.sql does the same when re-run).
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
          AND c.relname IN ('local_mfa_totp', 'local_mfa_recovery_codes', 'local_mfa_challenges')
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
