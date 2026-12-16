# Authentication (OIDC / SSO)

Building Intelligence delegates sign-in to any OpenID Connect provider. It is tested against
**Keycloak** and **Microsoft Entra ID**; other compliant providers (Auth0, Okta, Authentik,
Zitadel, ...) work with the same settings.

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
  picker opens on `400 tenant_selection_required`, a stale choice is dropped on `403`). The UI
  reads `GET /api/v1/me/access` through `can(permission, { projectId, ownerId })`
  (`services/permissions.ts`) and the `<Can>` component to hide actions the role cannot perform;
  switching tenant resets the React Query cache. The backend stays authoritative.
- **Backend** (`backend/core/auth.py`, `backend/api/dependencies.py`): the `get_current_user`
  dependency is applied to every `/api/v1` router. It validates the JWT signature (RS256 by
  default) with the issuer's public keys and checks `iss`, `aud`, `exp` and `sub`.
  - The JWKS URL is discovered from `<OIDC_ISSUER_URL>/.well-known/openid-configuration`
    (or set explicitly with `OIDC_JWKS_URL`) and cached for `OIDC_JWKS_CACHE_SECONDS`.
    A token signed with an unknown `kid` triggers one JWKS refresh, so key rotation is handled.
  - Missing or invalid token → `401` with a `WWW-Authenticate: Bearer` header.
    Provider unreachable → `503`.
  - `GET /health` stays open.
- `GET /api/v1/me` returns the current user (from the token; no database lookup).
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
   `{"error": "tenant_selection_required", "tenants": ["<slug>", ...]}`.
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
| `GET /api/v1/me/access` | any member: tenant role, tenant permissions, per-project permissions (for a frontend `can()` helper) |
| `GET/POST /api/v1/projects/{id}/members`, `PATCH/DELETE .../members/{user_id}` | `projects.read` (list) / `projects.manage_members` (POST takes `user_id` or the member's `email`) |
| `GET /api/v1/admin/users[/{user_id}]`, `DELETE /api/v1/admin/users/{user_id}` | `tenant.manage_users` |
| `PATCH /api/v1/admin/users/{user_id}` (`tenant_role`, `can_create_projects`, `status`) | `tenant.manage_roles` |
| `GET/POST/DELETE /api/v1/admin/role-mappings` (`?idp_value=` on delete) | `tenant.manage_roles` |
| `GET /api/v1/admin/audit-events` | `audit.read` (tenant admins, auditors) |

The last active tenant admin cannot be demoted, disabled or removed (`409`). Users are shared
across tenants but only listed through the tenant's memberships. Removing a member who still
signs in with a token for the tenant brings them back as a plain `member`: disable them instead.

`AUTH_ENFORCEMENT` (default `enforce`): `log` computes every decision and logs/audits denials
but lets requests through (rollout aid), `off` skips permission checks (tenant isolation still
applies). Staging and prod refuse to start with anything but `enforce`.

## Settings

Backend (`backend/core/config.py`, set in `.env`):

| Variable | Default | Purpose |
|----------|---------|---------|
| `AUTH_ENABLED` | `false` | Require a valid token on `/api/v1` |
| `OIDC_ISSUER_URL` | — | Must equal the token `iss` claim exactly (required when enabled) |
| `OIDC_AUDIENCE` | — | Accepted `aud` values, comma-separated (required when enabled) |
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

`docker compose up --build` forwards `VITE_AUTH_ENABLED`, `VITE_OIDC_AUTHORITY`,
`VITE_OIDC_CLIENT_ID` and `VITE_OIDC_SCOPE` from `.env` as frontend build arguments; the backend
reads the `OIDC_*` settings from `.env` at runtime.
