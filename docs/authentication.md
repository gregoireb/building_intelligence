# Authentication (OIDC / SSO and local accounts)

Building Intelligence delegates sign-in to any OpenID Connect provider. It is tested against
**Keycloak** and **Microsoft Entra ID**; other compliant providers (Auth0, Okta, Authentik,
Zitadel, ...) work with the same settings. Without an identity provider, tenants can use
[local password accounts](#local-accounts) (backend-issued tokens), alone or next to OIDC.

Authentication is **off by default** (`AUTH_ENABLED=false`): every request then runs as a fixed
development user, so local development and the test suite need no identity provider.
With `ENVIRONMENT=staging` or `prod` the backend refuses to start while authentication is off (see
[security.md](security.md)).

## How it works

```text
Browser (SPA)                         Identity provider                Backend (FastAPI)
  │  Authorization Code + PKCE  ───────────►│
  │◄──────────── access token (JWT) ────────│
  │  Authorization: Bearer <token>  ───────────────────────────────────►│ validate signature (JWKS),
  │                                                                      │ iss, aud, exp → CurrentUser
```

- **Frontend** (`frontend/src/services/auth.ts`, built on `oidc-client-ts`): Authorization Code
  flow with PKCE, tokens kept in `sessionStorage`, automatic silent renewal with the refresh
  token. `frontend/src/services/api.ts` adds the bearer token to every request; on `401` it renews
  the token once and replays the request, otherwise it restarts the login.
  It also sends `X-Tenant` with the tenant picked in the top bar (kept in `localStorage`; a
  picker opens on `400 tenant_selection_required`, a stale choice is dropped on `403`; both show
  tenant display names from `available_tenants`, and the switcher stays hidden for a user with a
  single tenant; a tenant admin renames the tenant under Admin > Tenant). The UI
  reads `GET /api/v1/me/access` through `can(permission, { projectId, ownerId })`
  (`services/permissions.ts`) and the `<Can>` component to hide actions the role cannot perform;
  switching tenant resets the React Query cache. The backend stays authoritative.
  With [local accounts](#spa-sign-in-local-accounts) the same module routes to the SPA's own
  sign-in page instead of the provider.
- **Backend** (`backend/core/auth.py`, `backend/api/dependencies.py`): the `get_current_user`
  dependency is applied to every `/api/v1` router. It validates the JWT signature (RS256 by
  default) with the issuer's public keys and checks `iss`, `aud`, `exp` and `sub`.
  - The JWKS URL is discovered from `<OIDC_ISSUER_URL>/.well-known/openid-configuration`
    (or set explicitly with `OIDC_JWKS_URL`) and cached for `OIDC_JWKS_CACHE_SECONDS`.
    A token signed with an unknown `kid` triggers one JWKS refresh, so key rotation is handled.
  - Missing or invalid token → `401` with a `WWW-Authenticate: Bearer` header.
    Provider unreachable → `503`.
  - `GET /health` stays open.
- `GET /api/v1/me` returns the current user (from the token) plus `available_tenants`:
  `[{"slug", "name"}]`, the active tenants the token lets the user select with `X-Tenant` (the
  tenant switcher's options). It is best effort: `[]` when the database is unreachable, when the
  token maps to no tenant, or when a local session has ended (the identity is still returned).
- Project routes then resolve the **tenant** of the request (see [Tenants](#tenants)).

### `CurrentUser`

| Field | Source claim(s) |
|-------|-----------------|
| `sub` | `sub` |
| `email` | `email`, falling back to `upn` (Entra ID) |
| `name`, `preferred_username` | `name`, `preferred_username` |
| `roles` | `OIDC_ROLES_CLAIM` if set; otherwise the union of `roles` (Entra ID app roles), `realm_access.roles` and `resource_access.<OIDC_CLIENT_ID>.roles` (Keycloak) |
| `groups` | `OIDC_GROUPS_CLAIM` (default `groups`) |
| `tenant_ids` | Every tenant asserted by `OIDC_TENANT_CLAIM` if set; otherwise by the first present of `tid`, `tenant_id`, `tenant`, `org_id`, `organization`. A string, a list, or a Keycloak organization map (its keys). |
| `tenant_id` | The single entry of `tenant_ids`, `null` when the token asserts zero or several tenants. |
| `issuer` | `iss` |
| `auth_method` | `oidc`, `local` ([local accounts](#local-accounts)) or `dev` (`AUTH_ENABLED=false`) |

The raw validated claims are also available server-side as `CurrentUser.claims` (never serialized
in API responses). Tenant isolation is enforced ([Tenants](#tenants)), and so is authorization
within a tenant ([Roles and permissions](#roles-and-permissions)).

Routes never take `CurrentUser` directly: they declare one RBAC requirement, which resolves the
user, the tenant and the role (`backend/api/authorization.py`):

```python
from typing import Annotated
from fastapi import Depends
from backend.api.authorization import ProjectAccess, require_project_permission

@router.get("/api/v1/projects/{project_id}/something")
def handler(access: Annotated[ProjectAccess, Depends(require_project_permission("files.read"))]) -> ...:
    ...  # access.tenant, access.user_id, access.project_role, access.permissions
```

## Tenants

`get_tenant_context` (`backend/api/dependencies.py`, `backend/core/tenant_resolution.py`) runs on
every project route:

1. The candidates are the **active** tenants mapped in `tenant_identities` to
   `(token iss, one of tenant_ids)`. The issuer is part of the key: the same organization id from
   another identity provider maps to nothing.
2. `X-Tenant: <slug>` (optional) selects one of the candidates. It can only narrow the choice
   the token already allows; naming any other tenant is `403`.
3. No candidate (unknown or unmapped organization, no tenant claim, suspended tenant) → `403`.
   Several candidates and no header → `400` with
   `{"error": "tenant_selection_required", "tenants": ["<slug>", ...], "available_tenants":
   [{"slug": "<slug>", "name": "<display name>"}, ...]}` (`tenants` is kept for older clients).
4. The user is provisioned just in time in `users` / `user_identities` (keyed by `iss` + `sub`;
   email and display name refreshed at most every 5 minutes) and its id recorded on the rows it
   creates.

The request's database work then runs in `tenant_tx`, where row-level security only shows the
tenant's rows ([database.md](database.md#tenancy)). An object of another tenant is therefore
`404`, exactly like a missing one.

Onboarding a customer: create the tenant and map the IdP tenant / organization id to it with
`python -m backend.tenants` ([database.md](database.md#onboarding-tenants)). For Entra ID the
external id is the directory `tid`; for Keycloak the organization alias (or id) emitted in the
`organization` claim.

**Development mode** (`AUTH_ENABLED=false`, only accepted with `ENVIRONMENT=dev` or `test`; the
API refuses requests with `503` otherwise): every request runs as the dev user in the tenant
`AUTH_DEV_TENANT` (default `default`, created by the migrations) with roles `AUTH_DEV_ROLES`
(below). `X-Tenant` may only repeat that slug. The frontend needs no change in this mode.

## Roles and permissions

[ADR 0002](adr/0002-role-based-access-control.md); the matrix is code in `backend/core/rbac.py`.

| Role | Scope | Rights |
|------|-------|--------|
| `tenant_admin` | tenant | Everything on every project of the tenant, user/role/mapping administration, audit log. Not verification sign-off. |
| `auditor` | tenant | Read-only on every project (files, all chat threads, carbon incl. export, cadastre), audit log. Cannot ask the assistant. |
| `member` | tenant | Nothing by itself (default for every signed-in user); `can_create_projects` allows creating projects. |
| `project_manager` | project | Edit/delete the project, manage its members, upload/delete any file, ask, read all threads, carbon export. |
| `inspector` | project | Upload files, delete **own** files, ask, read own thread. |
| `reviewer` | project | Read everything, ask, read all threads, carbon export, approve/reject verification (never own work). |
| `viewer` | project | Read project data, ask, read own thread. |

The project creator becomes its `project_manager`. Projects where the user has no role are
invisible (`404`) unless the user is `tenant_admin` or `auditor`; a visible project with a
missing permission answers `403`. Chat history is per user: `GET .../chat` returns the caller's
thread, `?scope=all` every thread (`chat.read_all`; messages stored before per-user threads have
no author and only appear there). `DELETE .../chat` clears the caller's thread only.

**Where tenant roles come from.** Each signed-in user gets a `tenant_memberships` row on their
first request (`member`). On every request the role is re-derived:

1. Development mode: the strongest tenant role named in `AUTH_DEV_ROLES` (default
   `tenant_admin`; anything else means `member`). The dev user may create projects unless auditor.
2. A `tenant_role_mappings` row whose `idp_value` equals one of the token's `roles` or `groups`
   entries sets the role (strongest wins) and the create flag: the IdP is authoritative
   (`managed_by = idp`). When the token stops carrying the value, the user falls back to `member`.
3. Otherwise the role set by a tenant admin (API or CLI, `managed_by = app`) is kept.

A disabled member (`status = disabled`) gets `403` on every request whatever the token says.

**Bootstrap the first tenant admin** (owner role, like the other tenant commands):

```bash
# before the person ever signed in: their token "sub" (and issuer, default OIDC_ISSUER_URL)
python -m backend.tenants add-member acme --sub 3f1c...e9 --role tenant_admin
# or after a first sign-in, by email
python -m backend.tenants add-member acme --email ada@example.com --role tenant_admin
# or let the IdP decide: map a group / app role to the tenant role
python -m backend.tenants map-role acme --idp-value bi-admins --role tenant_admin
python -m backend.tenants members acme
```

Then manage everything through the API (tenant admins):

| Endpoint | Permission |
|----------|------------|
| `GET /api/v1/me/access` | any member: tenant (`id`, `slug`, `name`), tenant role, tenant permissions, per-project permissions (for a frontend `can()` helper), `available_tenants`, enabled modules |
| `GET /api/v1/modules`, `PUT /api/v1/admin/modules/{module_key}` | any member (list) / `tenant.manage_modules` (enable or disable, audited); see [modules.md](modules.md) |
| `GET/POST /api/v1/projects/{id}/members`, `PATCH/DELETE .../members/{user_id}` | `projects.read` (list) / `projects.manage_members` (POST takes `user_id` or the member's `email`) |
| `GET /api/v1/admin/users[/{user_id}]`, `DELETE /api/v1/admin/users/{user_id}` | `tenant.manage_users` |
| `PATCH /api/v1/admin/users/{user_id}` (`tenant_role`, `can_create_projects`, `status`) | `tenant.manage_roles` |
| `GET/POST/DELETE /api/v1/admin/role-mappings` (`?idp_value=` on delete) | `tenant.manage_roles` |
| `GET /api/v1/admin/audit-events` | `audit.read` (tenant admins, auditors) |
| `GET/PATCH /api/v1/admin/tenant` (`{"name": ...}`, 1-200 characters; the slug never changes) | `tenant.manage_settings` (audited as `tenant.manage_settings`, resource `tenant:<slug>`, before/after names) |

The last active tenant admin cannot be demoted, disabled or removed (`409`). Users are shared
across tenants but only listed through the tenant's memberships. Removing a member who still
signs in with a token for the tenant brings them back as a plain `member`: disable them instead.

`AUTH_ENFORCEMENT` (default `enforce`): `log` computes every decision and logs/audits denials
but lets requests through (rollout aid), `off` skips permission checks (tenant isolation still
applies). Staging and prod refuse to start with anything but `enforce`.

## Settings

Local-account settings (`LOCAL_AUTH_*`) are listed in [Local accounts](#settings-1).

Backend (`backend/core/config.py`, set in `.env`):

| Variable | Default | Purpose |
|----------|---------|---------|
| `AUTH_ENABLED` | `false` | Require a valid token on `/api/v1` |
| `OIDC_ISSUER_URL` | — | Must equal the token `iss` claim exactly (required when enabled, unless only local accounts are used) |
| `OIDC_AUDIENCE` | — | Accepted `aud` values, comma-separated (required with `OIDC_ISSUER_URL`) |
| `OIDC_CLIENT_ID` | — | Client whose Keycloak client roles are read |
| `OIDC_JWKS_URL` | discovered | JWKS endpoint override |
| `OIDC_ALGORITHMS` | `RS256` | Accepted signing algorithms |
| `OIDC_JWKS_CACHE_SECONDS` | `3600` | JWKS cache lifetime |
| `OIDC_HTTP_TIMEOUT_SECONDS` | `5` | Timeout for discovery and JWKS requests |
| `OIDC_LEEWAY_SECONDS` | `30` | Clock skew tolerance for `exp` / `nbf` / `iat` |
| `OIDC_ROLES_CLAIM`, `OIDC_GROUPS_CLAIM`, `OIDC_TENANT_CLAIM` | see above | Dotted claim paths |
| `AUTH_DEV_USER_SUB`, `AUTH_DEV_USER_EMAIL`, `AUTH_DEV_USER_NAME` | `dev-user`, ... | Identity used when auth is disabled |
| `AUTH_DEV_TENANT` | `default` | Tenant slug used when auth is disabled |
| `AUTH_DEV_ROLES` | `tenant_admin` | Roles of the dev user (comma-separated): the strongest tenant role among them is its tenant role |
| `AUTH_ENFORCEMENT` | `enforce` | RBAC mode: `enforce`, `log` or `off` (`enforce` required in staging/prod) |

Frontend (Vite, build time; read from the repository-root `.env` or passed as Docker build args):

| Variable | Purpose |
|----------|---------|
| `VITE_AUTH_ENABLED` | `true` to enable login |
| `VITE_AUTH_MODE` | `oidc`, `local` (password accounts of the API) or `both` (password form and an SSO button). Default: `oidc` when `VITE_OIDC_AUTHORITY` is set, else `local` |
| `VITE_OIDC_AUTHORITY` | Issuer URL (usually the same as `OIDC_ISSUER_URL`) |
| `VITE_OIDC_CLIENT_ID` | Public (SPA) client ID |
| `VITE_OIDC_SCOPE` | Requested scopes, space-separated (default `openid profile email offline_access`) |

The SPA redirects back to `<origin>/auth/callback` after sign-in and to `<origin>/` after
sign-out: register both in the provider. Enable backend and frontend together; enabling only the
backend makes the UI receive `401`s.

## Keycloak

1. **Realm**: e.g. `building`. Issuer: `https://sso.example.com/realms/building`.
2. **Client** `building-intelligence` (OpenID Connect):
   - Client authentication **off** (public client), Standard flow **on**, Direct access grants off.
   - Advanced → *Proof Key for Code Exchange Code Challenge Method*: `S256`.
   - Valid redirect URIs: `http://localhost:5173/auth/callback`;
     Valid post logout redirect URIs: `http://localhost:5173/*`; Web origins: `http://localhost:5173`.
3. **Audience**: Keycloak access tokens carry `aud: account` by default. Add a mapper so the
   token targets the API: Client scopes → `building-intelligence-dedicated` → Add mapper →
   *Audience*, Included Client Audience `building-intelligence`, Add to access token **on**.
4. **Roles / groups** (optional): realm roles appear in `realm_access.roles`, client roles in
   `resource_access.building-intelligence.roles`. For groups add a *Group Membership* mapper with
   token claim name `groups` (Add to access token on).
5. **Tenant** (optional): with Keycloak Organizations, add the `organization` client scope; the
   organization alias becomes `tenant_id` when the user belongs to exactly one organization.

```dotenv
AUTH_ENABLED=true
OIDC_ISSUER_URL=https://sso.example.com/realms/building
OIDC_AUDIENCE=building-intelligence
OIDC_CLIENT_ID=building-intelligence

VITE_AUTH_ENABLED=true
VITE_OIDC_AUTHORITY=https://sso.example.com/realms/building
VITE_OIDC_CLIENT_ID=building-intelligence
VITE_OIDC_SCOPE=openid profile email offline_access
```

If Keycloak runs in Docker next to the backend, the browser and the backend must see the same
issuer URL (set `KC_HOSTNAME`), otherwise the `iss` check fails.

## Microsoft Entra ID

Entra ID only issues validatable access tokens for **your own API**, not for Microsoft Graph, so
two app registrations are used.

1. **API registration** `building-intelligence-api`:
   - Expose an API → Application ID URI `api://<api-client-id>` → add scope `access_as_user`.
   - Manifest: set `requestedAccessTokenVersion` (`accessTokenAcceptedVersion` in the legacy
     manifest) to `2`, so tokens use the v2 issuer below.
   - Optional: App roles (→ `roles` claim); Token configuration → *Add groups claim*
     (→ `groups` claim, object IDs; users in more than 200 groups get no `groups` claim).
2. **SPA registration** `building-intelligence-web`:
   - Authentication → Add a platform → *Single-page application*, redirect URI
     `http://localhost:5173/auth/callback`, front-channel logout URL `http://localhost:5173/`.
   - API permissions → My APIs → `building-intelligence-api` → `access_as_user`, then grant
     admin consent.

```dotenv
AUTH_ENABLED=true
OIDC_ISSUER_URL=https://login.microsoftonline.com/<tenant-id>/v2.0
# v2 tokens carry the API client ID as audience; the URI form is accepted too.
OIDC_AUDIENCE=<api-client-id>,api://<api-client-id>
OIDC_CLIENT_ID=<api-client-id>

VITE_AUTH_ENABLED=true
VITE_OIDC_AUTHORITY=https://login.microsoftonline.com/<tenant-id>/v2.0
VITE_OIDC_CLIENT_ID=<spa-client-id>
VITE_OIDC_SCOPE=openid profile email offline_access api://<api-client-id>/access_as_user
```

`tenant_id` is filled from the `tid` claim; `email` falls back to `upn` when the optional `email`
claim is not configured.

Multi-tenant Entra apps (`/common` or `/organizations` authority) are not supported yet: the
issuer differs per tenant and the backend checks one exact issuer.

## Docker

`docker compose up --build` forwards `VITE_AUTH_ENABLED`, `VITE_AUTH_MODE`, `VITE_OIDC_AUTHORITY`,
`VITE_OIDC_CLIENT_ID` and `VITE_OIDC_SCOPE` from `.env` as frontend build arguments; the backend
reads the `OIDC_*` settings from `.env` at runtime.

## Local accounts

Ticket #206. Multi-user tenants without an external identity provider: users sign in with an
email and a password, the backend issues its own short-lived access tokens (JWT) and an opaque,
rotating refresh token. Local accounts coexist with OIDC: same `CurrentUser`, same tenant
resolution with `X-Tenant`, same RBAC (`AuthContext`, tenant and project roles, audit log).
Off by default (`LOCAL_AUTH_ENABLED=false`; it needs `AUTH_ENABLED=true`, with or without OIDC).

### Design

| Concern | Choice |
|---------|--------|
| Password storage | argon2id (argon2-cffi, RFC 9106 low-memory profile by default), NFKC-normalized input, hashes upgraded at the next login when the parameters change |
| Access token | JWT, `typ: at+jwt`, EdDSA (Ed25519) or RS256, 10 minutes by default (at most 15 in staging/prod), `kid` = RFC 7638 thumbprint, public keys at `GET /.well-known/jwks.json` |
| Token validation | The unverified `iss` only selects a validator from an exact allow-list (`OIDC_ISSUER_URL`, `LOCAL_AUTH_ISSUER`); each validator has its own keys and algorithm allow-list and checks `iss`, `aud`, `exp`, `iat`, `sub`, `jti`, `sid` (local) exactly. A token signed by one issuer and claiming the other fails (unknown `kid`). |
| Refresh token | 256-bit opaque string, only its SHA-256 stored; one *family* per sign-in (session); rotation on every use; presenting a rotated token again revokes the whole family (reuse detection); idle lifetime `LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS` (14 days), absolute `LOCAL_AUTH_SESSION_MAX_SECONDS` (30 days) |
| Session revocation | Local access tokens carry the session id (`sid`); every tenant-scoped request checks the session is open and the user active (one indexed function call), so logout, reuse detection, password change/reset and disabling a user cut access immediately, not at token expiry |
| Tenants | Local users join a tenant only through an **invitation** (tenant admin, or the CLI). The token's `tenants` claim lists the active memberships at issuance (candidates for `X-Tenant`); the membership is re-checked on every request and never provisioned just in time |
| Identity | `users` + `user_identities` (`issuer` = `LOCAL_AUTH_ISSUER`, `subject` = the user id); the token `sub` is the user id. A local account is never merged with an OIDC user of the same email |

**Database and grants** (migration `core/0008`, [database.md](database.md#tenancy)). The login path
runs before a tenant is known, so credentials live in shared tables: `local_credentials`,
`refresh_token_families`, `refresh_tokens`, `password_reset_tokens`. The runtime role has **no
privilege at all** on them; it calls `SECURITY DEFINER` functions owned by the schema owner
(`local_auth_*`, `SET search_path = public, pg_temp`, `EXECUTE` revoked from `PUBLIC` and granted to
the runtime role only). Each function reads or writes one user's rows, found by email, user id or
token hash: SQL injection elsewhere in the application cannot dump password hashes in bulk. The
startup check refuses a runtime role with privileges on these tables or without `EXECUTE` on the
functions; `backend/db/roles.sql` keeps the grants when re-run.
`local_auth_member_tenants(user)` lists a user's active memberships across tenants at login and
refresh: `tenant_memberships` is RLS-forced for the owner too, so it sets `app.tenant_id` to each
active tenant in turn (exactly what `tenant_tx` does) and restores the caller's value.
`tenant_invitations` is tenant-owned with the usual forced `tenant_isolation` policy; an
invitation token is `<tenant uuid>.<secret>`, so accepting it runs in an ordinary tenant
transaction (a token re-targeted at another tenant finds nothing).

**Cookie, CORS and CSRF.** The refresh token is set as
`bi_refresh=<token>; HttpOnly; Secure; SameSite=Strict; Path=/api/v1/auth`. The SPA never reads
it; the browser sends it only to `/api/v1/auth/*`. Consequences:

- CORS allows credentials on `/api/v1/auth/*` only (`ScopedCORSMiddleware`), for the explicit
  `CORS_ORIGINS`; every other route keeps `CORS_ALLOW_CREDENTIALS` (default off: bearer header).
  A wildcard origin is refused when local accounts are on.
- `SameSite=Strict` means the SPA and the API must be **same-site** (same registrable domain:
  `app.example.com` + `api.example.com`, or `localhost:5173` + `localhost:8000`). On different
  sites the browser never sends the cookie: serve both under one domain (or proxy `/api` through
  the SPA host).
- CSRF: every `POST /api/v1/auth/*` requires the header `X-Requested-With` (any non-empty value;
  a custom header forces a CORS preflight cross-origin) and is refused (`403`) when `Origin` is
  present and not an allowed origin, or `Sec-Fetch-Site` is `cross-site`.
- Non-browser clients may receive and send the refresh token in the JSON body
  (`token_delivery: "body"`) when `LOCAL_AUTH_ALLOW_BODY_REFRESH_TOKEN=true`.

**Abuse protection.** Generic errors (`401 Invalid email or password.` for unknown emails, wrong
passwords, locked or disabled accounts; reset requests always `202`); one argon2 verification even
for unknown emails or locked accounts; lockout after `LOCAL_AUTH_LOCKOUT_THRESHOLD` (5) consecutive
failures for `LOCAL_AUTH_LOCKOUT_SECONDS` (15 min); rate limits per client IP on every auth
endpoint (`RATE_LIMIT_AUTH_PER_IP_PER_MINUTE`, 30) and per IP + email on login and reset requests
(`RATE_LIMIT_LOGIN_PER_MINUTE`, 5), per user on password changes. Password policy: 12 to 128
characters, not a common password or the email address, optionally not in a public breach
(`LOCAL_AUTH_BREACHED_PASSWORD_CHECK`, Have I Been Pwned range API with k-anonymity, fails open).

**Audit** (`audit_events` of every tenant where the user is an active member; never passwords,
tokens or hashes): `auth.login` (allowed / denied with `reason` = `password`, `locked_now`,
`locked`, `disabled`), `auth.refresh_reuse` (denied), `auth.logout`, `auth.password_change`,
`auth.password_reset_request`, `auth.password_reset`, `tenant.invitation_accept`, and
`tenant.manage_users` for invitation creation/revocation, `auth.session_revoke` (own sessions)
and `tenant.manage_users` with `change: revoke_sessions` (an admin revoking a member's sessions).
Details carry the client IP and the session id. Failures on unknown emails have no tenant: they are only logged (without the email).
Successful refreshes are not audited (one row per user every 10 minutes); reuse is.

### API contract

Base path `/api/v1/auth`. JSON bodies. Every `POST` needs `X-Requested-With: XMLHttpRequest`
(or any value) and, from a browser, `credentials: "include"` so the refresh cookie is sent and
stored. All routes except `GET /config` answer `404` while local accounts are off.

**Token response** (`TokenResponse`, login / refresh / password change / invitation accept):

```json
{
  "access_token": "eyJ...",
  "token_type": "Bearer",
  "expires_in": 600,
  "refresh_expires_in": 1209600,
  "refresh_token": null,
  "user": {"id": "3f1c...", "email": "ada@example.com", "display_name": "Ada"},
  "tenants": [{"id": "9a0e...", "slug": "acme"}]
}
```

`refresh_token` is non-null only with `token_delivery: "body"`; otherwise it is in the cookie.
Send `Authorization: Bearer <access_token>` (and `X-Tenant: <slug>` when `tenants` has several
entries) on every `/api/v1` call, exactly as with OIDC tokens.

| Method and path | Auth | Body | Success | Errors |
|---|---|---|---|---|
| `GET /config` | none | — | `200 {"auth_enabled", "oidc_enabled", "local_auth_enabled", "refresh_token_delivery": ["cookie"]}` | — |
| `POST /login` | none | `{"email", "password", "token_delivery"?: "cookie"\|"body"}` | `200` token response + cookie; for an account with MFA `200 {"mfa_required": true, "mfa_token", "expires_in", "methods"}` and no cookie ([MFA](#mfa-for-local-accounts)) | `401 {"detail": "Invalid email or password."}` (any failure), `400` body delivery not allowed, `429` + `Retry-After` |
| `POST /refresh` | refresh cookie (or body `{"refresh_token"}`) | none, or `{"refresh_token"}` | `200` token response + **new** cookie | `401` unknown/expired/revoked/reused (cookie cleared) |
| `POST /logout` | refresh cookie (or body) | none, or `{"refresh_token"}` | `204`, cookie cleared, session revoked (its access tokens stop working) | — (always `204`) |
| `POST /password/change` | `Authorization: Bearer` (local token) | `{"current_password", "new_password", "token_delivery"?}` | `200` token response: every other session is ended, a new one starts | `400` wrong current password / same password, `403` not a local account, `422 {"detail": "<policy message>"}`, `401` |
| `POST /password/reset-request` | none | `{"email"}` | `202 {"detail": "If a local account exists ..."}` (always) | `429` |
| `POST /password/reset` | none | `{"token", "new_password"}` | `204`; every session ended | `400` invalid/used/expired token, `422` policy |
| `POST /invitations/accept` | none | `{"token", "password", "display_name"?, "token_delivery"?}` | `200` token response + cookie (an existing account with MFA: the MFA challenge, membership already created) | `400` invalid/used/expired/revoked invitation, or wrong password for an existing account; `422` policy |

Tenant administration (bearer token of a `tenant_admin`, `tenant.manage_users`; `404` while local
accounts are off):

| Method and path | Body | Success |
|---|---|---|
| `GET /api/v1/admin/invitations` | — | `200 [Invitation]`, newest first |
| `POST /api/v1/admin/invitations` | `{"email", "tenant_role"?: "member"\|"auditor"\|"tenant_admin", "can_create_projects"?: false}` | `201 Invitation`; an open invitation for the same email is revoked; the link goes to the notifier, never into the response |
| `DELETE /api/v1/admin/invitations/{id}` | — | `204` (`404` unknown, accepted or already revoked) |

`Invitation`: `{"id", "email", "tenant_role", "can_create_projects", "status": "pending"|"accepted"|"revoked"|"expired", "invited_by", "created_at", "expires_at", "accepted_at", "accepted_by"}`.

Sessions (see [Sessions](#sessions)): bearer token, no cookie or CSRF header needed; `404` while
local accounts are off.

| Method and path | Auth | Body | Success | Errors |
|---|---|---|---|---|
| `GET /api/v1/auth/sessions` | local token | — | `200 [UserSession]`, newest first; `limit` + `cursor` pagination (X-Next-Cursor) | `403` not a local account, `401` session ended |
| `DELETE /api/v1/auth/sessions/{id}` | local token | — | `204`; the session ends at once (also the current one) | `404` unknown, someone else's or already ended |
| `POST /api/v1/auth/sessions/revoke-others` | local token | — | `200 {"revoked": n}`; every session but the current one ends | — |
| `GET /api/v1/admin/users/{user_id}/sessions` | `tenant.manage_users` | — | `200 [UserSession]` (`current` always false; empty for OIDC users) | `404` not a member of the admin's tenant |
| `POST /api/v1/admin/users/{user_id}/sessions/revoke` | `tenant.manage_users` | none (all sessions) or `{"session_id"}` | `200 {"revoked": n}`, audited in the tenant | `404` unknown member or session |

`UserSession`: `{"id", "created_at", "last_used_at", "expires_at", "user_agent", "ip_prefix", "current"}`.

**Links** sent by the notifier (SPA routes to implement), token in the URL *fragment* (never sent
to servers, absent from logs and `Referer`):

- `<LOCAL_AUTH_LINK_BASE_URL>/auth/accept-invitation#token=<token>` → form with password (and
  display name) → `POST /invitations/accept`. If the email already has a local account, the form
  asks for its current password instead of a new one (the API decides: a wrong password is `400`).
- `<LOCAL_AUTH_LINK_BASE_URL>/auth/reset-password#token=<token>` → form → `POST /password/reset`,
  then the login page.

### Sessions

Ticket #211. Each sign-in (login, invitation acceptance, password change) opens a session: a
refresh-token family with `created_at`, `last_used_at` (last refresh) and its absolute
`expires_at`. The API records the client of the sign-in and of every refresh on it:

- the `User-Agent` header, cleaned (printable characters) and truncated to 256 characters;
- a **truncated IP prefix** only: `/24` for IPv4 (`203.0.113.0/24`), `/48` for IPv6. The full
  address is never stored with the session (the audit log keeps the client IP of auth events, as
  before). Behind a reverse proxy, run uvicorn with `--proxy-headers --forwarded-allow-ips
  <proxy address>` so the address is the client's, not the proxy's.

Listed sessions are the open ones: not revoked, within their absolute lifetime and with a current
refresh token (not idle-expired). Revoking a session sets `revoked_at` on its family: the refresh
token is refused at once and its access tokens fail the per-request session check (`sid`), so
the device is signed out within one request, not at token expiry. Users manage their own sessions
in the SPA (user menu → **Sessions**, local accounts only: sign out one device, or "sign out
everywhere else"). Tenant admins can list and revoke a member's sessions; sessions belong to the
user, not to a tenant, so an admin revocation signs the user out of every tenant (the action is
audited in the admin's tenant). The runtime role still has no privilege on the session tables:
everything goes through `SECURITY DEFINER` functions (`local_auth_list_sessions`,
`local_auth_revoke_user_session`, `local_auth_revoke_other_sessions`,
`local_auth_set_session_client`; migration `core/0010`).

### Housekeeping

`python -m backend.auth_maintenance purge [--retention-days N]` deletes what has been dead for
longer than `AUTH_PURGE_RETENTION_DAYS` (7):

- sessions that were revoked, passed their absolute lifetime, or whose every refresh token expired
  (with their tokens), and rotated refresh tokens of live sessions once expired;
- used or expired password-reset tokens;
- accepted, revoked or expired invitations (every tenant, under row-level security; the audit log
  keeps their history);
- expired emails of the [retry queue](#email-retry-queue) (no retention).

It runs with the runtime role (`DATABASE_URL`; `--database-url` to override) and can be scheduled
(cron, Kubernetes CronJob). Alternatively `AUTH_PURGE_INTERVAL_SECONDS > 0` runs it inside the API
every N seconds (first run after a random delay of up to 5 minutes). A PostgreSQL advisory lock
lets only one purge run at a time, so several replicas and a CLI run can coexist: the others skip.
Within the retention window a replayed, already rotated refresh token is still detected as reuse;
after the purge it is simply unknown (`401`).

### Email delivery

Ticket #210. `LOCAL_AUTH_NOTIFIER` selects how invitation and password-reset links (and future
security notices) reach users:

| Value | Behaviour |
|---|---|
| `smtp` | Email through the `SMTP_*` relay (stdlib `smtplib`): `starttls` (port 587, default), `ssl` (implicit TLS, port 465) or `none` (plain, local relays in development only). The certificate is verified against the system trust store; `SMTP_USERNAME`/`SMTP_PASSWORD` enable `AUTH` when set. |
| `console` | Development default: the link is printed to the backend's stderr. Refused in staging/prod (and the link is withheld there anyway). |
| `none` | Explicitly disabled: nothing is delivered (bootstrap accounts with `python -m backend.tenants add-local-user`, which prints the link). |

Messages are plain text with an HTML alternative (`backend/core/email_templates.py`, English):
invitation, password reset, MFA reset and a generic security notice (`Notification.kind`
`mfa_reset` / `security_notice` with a `message`, ready for the MFA and "new sign-in" notices).
Sending happens in a background task after the response, so it never delays or fails the request
(a reset request answers `202` whatever happens). Failures are logged with the notification kind
and the exception class (plus the SMTP code), never the link, the token or the message; the
client is not told. `SMTP_TIMEOUT_SECONDS` (10) bounds each attempt; failed deliveries go to the
retry queue.

### Email retry queue

When the SMTP relay cannot take a message (connection error, timeout, `4xx`/`5xx`), the notifier
stores it in `local_email_outbox` (core/0017) and the housekeeping retries it with exponential
backoff: `EMAIL_RETRY_BASE_SECONDS` (60) after the first failure, doubling up to
`EMAIL_RETRY_MAX_DELAY_SECONDS` (3600), at most `EMAIL_RETRY_MAX_ATTEMPTS` (5) retries; then the
email is dropped (logged). `EMAIL_RETRY_MAX_ATTEMPTS=0` disables the queue.

- **Who retries**: the periodic housekeeping of the API (`AUTH_PURGE_INTERVAL_SECONDS > 0`) runs
  the retry every `EMAIL_RETRY_INTERVAL_SECONDS` (60) and the purge at its own interval; or
  schedule `python -m backend.auth_maintenance retry-emails`. A separate advisory lock runs one
  retry at a time across replicas. Only the `smtp` notifier is retried (`console`/`none` never
  queue anything).
- **Secrets**: the payload (recipient, link carrying the one-time token, message) is sealed with
  the MFA encryption key (`LOCAL_AUTH_MFA_ENCRYPTION_KEY*`, AES-256-GCM, the row id as associated
  data); only the kind, the attempt count, the schedule and the error class are in clear. A queued
  email expires with its link (`expires_at` of the invitation or reset) and at the latest
  `EMAIL_RETRY_MAX_AGE_SECONDS` (one day) after the failure: expired rows are never sent and the
  purge deletes them without retention. A row that no longer decrypts (ephemeral development key
  after a restart, retired key) is dropped.
- **Access**: like the credential tables, the runtime role has no privilege on the table; it uses
  the `local_auth_email_*` SECURITY DEFINER functions.

### "New sign-in" security email

When a local session opens after a sign-in (`POST /login` without MFA, `POST /login/mfa`), the API
may email the user a `security_notice` ("A new sign-in to your account was made on <date> UTC
with <User-Agent> from network <IP prefix>."), sent in a background task after the response like
every other email: a delivery failure never blocks or fails the sign-in.
`LOCAL_AUTH_SIGNIN_NOTICE` decides when:

| Value | Behaviour |
|---|---|
| `new_client` (default) | Only when none of the user's other sessions (open or ended, until the [purge](#sessions) deletes them) came from the same User-Agent and IP prefix (/24, /48). The very first session (accepting an invitation) sends nothing. |
| `always` | At every sign-in. |
| `off` | Never. |

Sessions opened by accepting an invitation, by a refresh, or re-issued after an MFA change send
nothing. The comparison runs in `local_auth_session_client_seen` (core/0017, SECURITY DEFINER:
the runtime role still cannot read the session table); a database error there skips the notice.

### Admin UI (local accounts)

Builds with password sign-in (`VITE_AUTH_MODE=local` or `both`) show an **Administration →
Security** section to users with `tenant.manage_users`
(`frontend/src/components/Admin/LocalAccountSecurity.tsx`, calls in `services/api.ts`): the tenant
MFA requirement (`PUT /admin/security-policy`), a member's second-factor reset after confirmation
(`DELETE /admin/users/{id}/mfa`, not offered for one's own account; the `409` for members of other
tenants is shown as is) and a member's open sessions with sign-out per session or everywhere
(`GET /admin/users/{id}/sessions`, `POST .../sessions/revoke`).

### SPA sign-in (local accounts)

Ticket #208. Build with `VITE_AUTH_ENABLED=true` and `VITE_AUTH_MODE=local` (or `both` next to
OIDC). Files: `frontend/src/services/session.ts` (in-memory session store),
`services/localAuth.ts` (flows), `services/auth.ts` (facade used by `api.ts` and the guard),
`services/api.ts` (every HTTP call, including `/api/v1/auth/*` with `withCredentials` and
`X-Requested-With`).

- **Tokens**: the access token lives in memory only (never `localStorage`/`sessionStorage`); the
  refresh token stays in the HttpOnly cookie. A reload restores the session with `POST /refresh`.
- **Refresh**: on page load (route guard), shortly before the access token expires, and on a
  `401` from the API (the request is replayed once). Refreshes are single-flight: one request per
  tab shared by every caller, serialized across tabs with the Web Locks API (`navigator.locks`),
  because two concurrent refreshes would present the same rotating token and the second would
  revoke the session as reuse. A refused refresh clears the session and opens `/login`.
- **Routes**: `/login` (email + password, then the second factor when the account has MFA;
  `?returnTo=` accepts same-origin paths only), `/auth/accept-invitation#token=...`,
  `/auth/forgot-password`, `/auth/reset-password#token=...`, and `/account` (change password,
  two-factor authentication) inside the app. Everything else is behind `RequireAuth`.
- **Logout**: `POST /logout` revokes the session server-side, the token is dropped, and other tabs
  are told through a `BroadcastChannel`.
- **MFA policy**: a `403 mfa_required` (or `mfa_enrollment_required` in the token response) shows
  the "two-factor authentication required" screen linking to `/account`, which works without a
  tenant.
- `both` mode remembers per tab that the user chose single sign-on; OIDC sessions keep the
  `oidc-client-ts` behaviour described above.

### Bootstrap

```bash
# 1. Signing key (staging/prod: mount it as a secret; never commit it)
openssl genpkey -algorithm ed25519 -out /run/secrets/local_auth.pem
# 2. .env
AUTH_ENABLED=true
LOCAL_AUTH_ENABLED=true
LOCAL_AUTH_ISSUER=https://api.example.com
LOCAL_AUTH_SIGNING_KEY_FILE=/run/secrets/local_auth.pem
LOCAL_AUTH_LINK_BASE_URL=https://app.example.com
CORS_ORIGINS=https://app.example.com
# 3. A tenant and its first admin (owner role, like the other tenant commands)
python -m backend.tenants create acme --name "Acme Inspections"
python -m backend.tenants add-local-user acme --email ada@example.com --role tenant_admin
#    -> prints a one-time link and its token; opening it sets the password and signs in
```

The admin then invites the other users from the API. In development, leave
`LOCAL_AUTH_SIGNING_KEY_FILE` empty (ephemeral key, sessions end at restart) and read the
invitation and reset links on the backend's stderr (`LOCAL_AUTH_NOTIFIER=console`); in staging and
production set `LOCAL_AUTH_NOTIFIER=smtp` (see [Email delivery](#email-delivery)) or `none`: the
console notifier is refused there. Other channels implement `backend.core.notifier.Notifier` and
are installed with `set_notifier(...)`.

**Key rotation.** Generate a new key, point `LOCAL_AUTH_SIGNING_KEY_FILE` at it and add the old
key file to `LOCAL_AUTH_VERIFICATION_KEY_FILES`; restart. Remove the old key after at least one
access-token lifetime. Sessions (refresh tokens) are not affected. Consumers caching the JWKS
should refetch on an unknown `kid`.

### Settings

| Variable | Default | Purpose |
|----------|---------|---------|
| `LOCAL_AUTH_ENABLED` | `false` | Turn local accounts on (needs `AUTH_ENABLED=true`) |
| `LOCAL_AUTH_ISSUER` | `http://localhost:8000` | `iss` of local tokens; https in staging/prod; must differ from `OIDC_ISSUER_URL` |
| `LOCAL_AUTH_AUDIENCE` | `building-intelligence-api` | `aud` of local tokens |
| `LOCAL_AUTH_SIGNING_KEY_FILE` / `LOCAL_AUTH_SIGNING_KEY` | — | Ed25519 or RSA (>= 2048 bits) private key, unencrypted PEM (file preferred). Required in staging/prod |
| `LOCAL_AUTH_VERIFICATION_KEY_FILES` | — | Previous keys (rotation), comma-separated paths |
| `LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS` | `600` | Access-token lifetime (at most 900 in staging/prod) |
| `LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS` | `1209600` | Refresh-token idle lifetime (14 days) |
| `LOCAL_AUTH_SESSION_MAX_SECONDS` | `2592000` | Absolute session lifetime (30 days) |
| `LOCAL_AUTH_REFRESH_COOKIE_SECURE` | `true` | `Secure` cookie flag (required in staging/prod) |
| `LOCAL_AUTH_ALLOW_BODY_REFRESH_TOKEN` | `false` | Allow refresh tokens in JSON bodies (non-browser clients) |
| `LOCAL_AUTH_PASSWORD_MIN_LENGTH` / `_MAX_LENGTH` | `12` / `128` | Password length bounds (min >= 12 in staging/prod) |
| `LOCAL_AUTH_BREACHED_PASSWORD_CHECK` | `false` | Reject passwords found in Have I Been Pwned (k-anonymity) |
| `LOCAL_AUTH_ARGON2_TIME_COST` / `_MEMORY_KIB` / `_PARALLELISM` | `3` / `65536` / `4` | argon2id cost |
| `LOCAL_AUTH_LOCKOUT_THRESHOLD` / `LOCAL_AUTH_LOCKOUT_SECONDS` | `5` / `900` | Lockout after consecutive failures (0 disables) |
| `LOCAL_AUTH_INVITATION_TTL_SECONDS` | `604800` | Invitation link lifetime (7 days) |
| `LOCAL_AUTH_RESET_TOKEN_TTL_SECONDS` | `1800` | Reset link lifetime (30 minutes) |
| `LOCAL_AUTH_NOTIFIER` | `console` | `smtp`, `console` (stderr, dev/test only) or `none` |
| `SMTP_HOST` / `SMTP_PORT` | — / `587` | SMTP relay (`SMTP_HOST` and `SMTP_FROM` required with `smtp`) |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | — | SMTP `AUTH` credentials (optional) |
| `SMTP_FROM` | — | Sender address, e.g. `Building Intelligence <no-reply@example.com>` |
| `SMTP_TLS` | `starttls` | `starttls`, `ssl` or `none` (`none` refused in staging/prod) |
| `SMTP_TIMEOUT_SECONDS` | `10` | Connection and command timeout |
| `AUTH_PURGE_RETENTION_DAYS` | `7` | Days dead sessions, used tokens and finished invitations are kept |
| `AUTH_PURGE_INTERVAL_SECONDS` | `0` | Periodic purge inside the API (`0`: off, use the CLI) |
| `LOCAL_AUTH_LINK_BASE_URL` | `http://localhost:5173` | SPA base URL in the links |
| `RATE_LIMIT_AUTH_PER_IP_PER_MINUTE` | `30` | Auth endpoints, per client IP |
| `RATE_LIMIT_LOGIN_PER_MINUTE` | `5` | Login and reset requests per IP + email; password changes per user |

## MFA for local accounts

Ticket #209. TOTP (RFC 6238: HMAC-SHA1, 6 digits, 30-second steps, the settings every
authenticator app supports; codes computed with `pyotp`, `backend/core/mfa.py`) with recovery
codes, and [passkeys](#passkeys-webauthn) (WebAuthn) as an additional, phishing-resistant
second factor. OIDC users are out of scope: their identity provider enforces MFA.

### Design

| Concern | Choice |
|---------|--------|
| Secret | 160-bit random, shown once at enrolment (QR code of the `otpauth://` URI + manual key) |
| Storage | `local_mfa_totp` (migration `core/0009`, no privilege for the runtime role, `local_auth_mfa_*` functions like `0008`). The secret is AES-256-GCM encrypted by the application: `v1.<key id>.<nonce+ciphertext>`, the user id as associated data (a ciphertext moved to another row does not decrypt). Key from `LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE` (required in staging/prod); previous keys in `LOCAL_AUTH_MFA_PREVIOUS_ENCRYPTION_KEYS` still decrypt, and a secret is re-encrypted with the current key at its next successful use |
| Enrolment | `POST /mfa/enroll` needs the current password (a stolen access token cannot bind another authenticator) and stores a *pending* secret; the factor becomes active only after `POST /mfa/enroll/confirm` with a valid code, which creates the recovery codes, ends every other session and returns a new MFA-verified one |
| Verification | ±`LOCAL_AUTH_MFA_TOTP_VALID_WINDOW` steps (1: about ±30 s of drift), constant-time comparison; **each time step is accepted once** (`last_used_step`: a code cannot be replayed, even inside its window) |
| Recovery codes | `LOCAL_AUTH_MFA_RECOVERY_CODE_COUNT` (10) codes `xxxx-xxxx-xxxx-xxxx` (~78 bits, no ambiguous characters), shown once, SHA-256 at rest, single use; regenerating needs a TOTP code (not a recovery code) |
| Two-step login | `POST /login` with a correct password answers a challenge (`mfa_token`: 256-bit opaque, SHA-256 at rest, `LOCAL_AUTH_MFA_CHALLENGE_TTL_SECONDS` = 5 min, single use, at most `LOCAL_AUTH_MFA_CHALLENGE_MAX_ATTEMPTS` = 5 codes) and **no access token or cookie**. `POST /login/mfa` with a TOTP or recovery code opens the session |
| Abuse limits | Per IP (all auth routes), per account on `/login/mfa` (`RATE_LIMIT_LOGIN_PER_MINUTE`), per challenge (attempts), and wrong codes count towards the account lockout. For MFA accounts the password step does not reset the failure counter (only a complete sign-in does), so alternating a known password with guesses cannot escape the lockout. Every failure is the same `401 Invalid verification code.` |
| Session methods | `refresh_token_families.amr`, copied into the `amr` claim of every access token of the session and kept by refreshes: `["pwd"]`, `["pwd", "otp", "mfa"]` (TOTP) or `["pwd", "mfa"]` (recovery code). A password change keeps the methods of the session that made it |
| Disable | Password + TOTP or recovery code; ends every session and opens a password-only one. A pending (unconfirmed) enrolment is dropped with the password alone |
| Admin reset | `DELETE /api/v1/admin/users/{user_id}/mfa` (`tenant.manage_users`, audited as `tenant.manage_users` / `reset_mfa`): removes the factor and ends every session; the user signs in with the password and enrols again. Refused (`409`) for the caller's own account and for a user who is an active member of **another tenant** (one tenant's admin must not weaken another tenant's protection): the operator runs `python -m backend.tenants reset-local-mfa --email ...` |
| Tenant policy | `tenant_security_policies.mfa_required` (tenant-owned, RLS). When on, every tenant route answers `403 {"detail": {"error": "mfa_required", "message"}}` to a local session without `mfa` in its `amr` (audited as a denied `tenant.access`); `/api/v1/me` and `/api/v1/auth/*` keep working so the user can enrol. Token responses carry `mfa_enrollment_required: true` and `GET /auth/mfa` lists `required_by_tenants` |

### API

Same conventions as above (`X-Requested-With` on every `POST`, `Authorization: Bearer` with a
**local** access token for the `/mfa` routes, `404` while local accounts are off, `403` for OIDC
users).

| Method and path | Body | Success | Errors |
|---|---|---|---|
| `POST /api/v1/auth/login/mfa` | `{"mfa_token", "code", "token_delivery"?}` | `200` token response + cookie | `401 Invalid verification code.` (wrong, replayed or used code; unknown, expired or spent challenge; locked account: restart at `/login`), `429` |
| `GET /api/v1/auth/mfa` | — | `200 {"enabled", "pending", "recovery_codes_remaining", "session_verified", "required_by_tenants", "passkeys"}` | `401` |
| `POST /api/v1/auth/mfa/enroll` | `{"password"}` | `200 {"secret", "otpauth_uri"}` (once) | `400` wrong password, `409` already enabled, `429` |
| `POST /api/v1/auth/mfa/enroll/confirm` | `{"code", "token_delivery"?}` | `200` token response + `"recovery_codes": [...]` (once), cookie; other sessions ended | `400` invalid code, `409` nothing pending |
| `POST /api/v1/auth/mfa/disable` | `{"password", "code", "token_delivery"?}` | `200` token response (password-only session), other sessions ended | `400` wrong password or code, `409` not enabled |
| `POST /api/v1/auth/mfa/recovery-codes` | `{"code"}` (TOTP) | `200 {"recovery_codes": [...]}` | `400` invalid code, `409` not enabled |
| `DELETE /api/v1/admin/users/{user_id}/mfa` | — | `204` | `404` not a member / not a local account, `409` own account or member of other tenants |
| `GET /api/v1/admin/security-policy` | — | `200 {"mfa_required", "updated_by", "updated_at"}` | `403` |
| `PUT /api/v1/admin/security-policy` | `{"mfa_required"}` | `200` policy (audited `tenant.security_policy`) | `403` |

`GET /api/v1/auth/config` adds `"mfa_methods": ["totp", "recovery_code", "webauthn"]` (no
`webauthn` when `LOCAL_AUTH_WEBAUTHN_ENABLED=false`). Audit (no secret, code
or challenge token ever): `auth.mfa_challenge`, `auth.mfa_verify` (denied, `reason` = `invalid`,
`replayed`, `challenge`, `locked`, ...), `auth.login` (with `amr`), `auth.mfa_enroll` (`started`,
`confirmed`, denied), `auth.mfa_disable`, `auth.mfa_recovery_codes`, `auth.mfa_reset` (CLI),
`tenant.manage_users` (`reset_mfa`), `tenant.security_policy`, `tenant.access` (denied,
`mfa_required`).

Operator commands (owner role):

```bash
openssl rand -base64 32 > /run/secrets/mfa.key   # LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE
python -m backend.tenants reset-local-mfa --email ada@example.com
python -m backend.tenants mfa-policy acme --required      # or --not-required
```

**Key rotation**: write a new key file, point `LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE` at it and put
the old key in `LOCAL_AUTH_MFA_PREVIOUS_ENCRYPTION_KEYS`; restart. Secrets move to the new key as
users sign in. Losing every key makes enrolled authenticators unusable (recovery codes still work,
then disable and re-enrol, or reset). In dev/test without a key, an ephemeral one is used (a
restart has the same effect): set one even locally if you keep enrolled accounts.

### Passkeys (WebAuthn)

Passkeys (platform authenticators, synced passkeys, security keys) are an **additional** second
factor of local accounts with TOTP enabled: the authenticator app and the recovery codes stay the
base factor and the recovery path. Ceremonies use [py_webauthn](https://github.com/duo-labs/py_webauthn)
(`backend/core/passkeys.py`); the SPA calls `navigator.credentials` (`frontend/src/services/webauthn.ts`,
Account security → Passkeys, and a "Use a passkey" button at the second login step).

| Concern | Choice |
|---------|--------|
| Relying party | `LOCAL_AUTH_WEBAUTHN_RP_ID` (default: host of `LOCAL_AUTH_LINK_BASE_URL`) and `LOCAL_AUTH_WEBAUTHN_ORIGINS` (default: origin of `LOCAL_AUTH_LINK_BASE_URL`). The origin is checked in every ceremony, so an assertion made on a look-alike domain is refused (phishing resistance). Changing the RP ID orphans every registered passkey |
| Registration | `POST /mfa/passkeys/register/options` needs the current password and TOTP enabled (`409` otherwise); it returns creation options (attestation `none`, resident key and user verification preferred, the user's credentials excluded) and a `registration_token`: the random challenge, sealed with the MFA encryption key with the user id as associated data and expiring after `LOCAL_AUTH_WEBAUTHN_TIMEOUT_SECONDS` (no server state). `POST /mfa/passkeys` verifies the attestation (challenge, origin, RP ID hash, user presence) and stores the credential |
| Storage | `local_webauthn_credentials` (core/0017, no privilege for the runtime role, `local_auth_webauthn_*` functions): credential id, COSE public key, signature counter, transports, name, backed-up flag. No secret is stored. The WebAuthn user handle is the user id (no email) |
| Login | When the account has passkeys, the `/login` challenge has `"methods": [..., "webauthn"]` and `webauthn_options` (request options listing the user's credentials). The assertion challenge is `SHA-256("bi-webauthn-login\0" + mfa_token)`: bound to the single-use, expiring, attempt-limited MFA challenge, so no extra state. `POST /login/webauthn` checks the signature, origin, RP ID and counter, with the same attempt, rate and lockout rules as `/login/mfa` and the same generic `401` |
| Counters | A signature counter that does not increase (when the authenticator keeps one) is refused (`replayed`): a cloned authenticator is suspected |
| Session methods | `["pwd", "hwk", "mfa"]` for a device-bound credential, `["pwd", "swk", "mfa"]` for a backed-up (synced) passkey (RFC 8176) |
| Removal | `DELETE /mfa/passkeys/{id}` with the current password. Disabling MFA and the admin MFA reset (API and CLI) remove every passkey too |

| Method and path | Body | Success | Errors |
|---|---|---|---|
| `POST /api/v1/auth/login/webauthn` | `{"mfa_token", "credential", "token_delivery"?}` (assertion as JSON, base64url) | `200` token response + cookie | `401 Invalid verification code.`, `429` |
| `GET /api/v1/auth/mfa/passkeys` | — | `200 [{"id", "name", "backed_up", "transports", "created_at", "last_used_at"}]` | `401` |
| `POST /api/v1/auth/mfa/passkeys/register/options` | `{"password"}` | `200 {"options", "registration_token"}` | `400` wrong password, `409` TOTP not enabled or passkeys disabled, `429` |
| `POST /api/v1/auth/mfa/passkeys` | `{"registration_token", "credential", "name"?}` | `201` passkey | `400` invalid attestation or expired registration, `409` already registered |
| `DELETE /api/v1/auth/mfa/passkeys/{id}` | `{"password"}` | `204` | `400` wrong password, `404` unknown |

Audit: `auth.passkey_register` (and denied), `auth.passkey_delete`; passkey sign-ins appear as
`auth.login` with their `amr` and failures as denied `auth.mfa_verify`.

### MFA settings

| Variable | Default | Purpose |
|----------|---------|---------|
| `LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE` / `LOCAL_AUTH_MFA_ENCRYPTION_KEY` | — | 32 random bytes, base64 (file preferred). Required in staging/prod when local accounts are on |
| `LOCAL_AUTH_MFA_PREVIOUS_ENCRYPTION_KEYS` | — | Previous keys (rotation), comma-separated base64 |
| `LOCAL_AUTH_MFA_ISSUER_NAME` | `Building Intelligence` | Name shown by authenticator apps |
| `LOCAL_AUTH_MFA_CHALLENGE_TTL_SECONDS` | `300` | Lifetime of the login challenge |
| `LOCAL_AUTH_MFA_CHALLENGE_MAX_ATTEMPTS` | `5` | Codes accepted per challenge |
| `LOCAL_AUTH_MFA_TOTP_VALID_WINDOW` | `1` | Accepted drift, in 30-second steps on each side |
| `LOCAL_AUTH_MFA_RECOVERY_CODE_COUNT` | `10` | Recovery codes per set |
| `LOCAL_AUTH_WEBAUTHN_ENABLED` | `true` | Passkeys as an additional second factor |
| `LOCAL_AUTH_WEBAUTHN_RP_ID` | host of `LOCAL_AUTH_LINK_BASE_URL` | WebAuthn relying party ID (registrable domain) |
| `LOCAL_AUTH_WEBAUTHN_ORIGINS` | origin of `LOCAL_AUTH_LINK_BASE_URL` | Allowed SPA origins, comma-separated |
| `LOCAL_AUTH_WEBAUTHN_TIMEOUT_SECONDS` | `300` | Ceremony timeout and lifetime of a registration token |

### Limitations and follow-ups

- Passkeys are an additional factor only: no passkey-only MFA (without TOTP) and no username-less
  (discoverable credential) sign-in; attestation is not verified against vendor metadata.
- No "remember this device" and no step-up authentication for sensitive actions (the `amr` claim
  is there to build on).
- No self-service sign-up (invitations only).
- No admin endpoint to disable a user account globally (`users.status`); tenant admins disable the
  membership instead (immediate effect) and can revoke the user's sessions.
- Rate limits are per worker process with the default `memory` store; set `RATE_LIMIT_STORE=redis` for several workers or replicas (auth endpoints then fail closed when Redis is down in staging/prod; see [security.md](security.md#bucket-store-rate_limit_store)).
- A user removed from every tenant can still sign in (and call `/me`), but reaches no data.
- Expired MFA challenges are only purged per user at their next sign-in (not by the periodic purge).
