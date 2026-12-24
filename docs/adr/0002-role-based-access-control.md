# ADR 0002: Role-based access control (RBAC)

- Status: Accepted (implementation plan steps 10-12 and 18 implemented, audit log retention and
  export included; see the [README](README.md) for deviations). "Optional hardening"
  (project-membership RLS) implemented by migration `core/0015_rls_hardening` (2026-12-19).
- Date: 2026-12-13
- Tickets: #3 (Role-based access control)
- Depends on: [ADR 0001 Multi-tenancy](0001-multi-tenancy-and-data-isolation.md), OIDC authentication
  (branch `feat/auth-oidc`, `CurrentUser` dependency)
- Related: [ADR 0003 Module registry](0003-module-registry.md)

## Context and problem statement

Today every endpoint is anonymous and every caller can do everything:

- No authentication dependency on any router (`backend/main.py:34-38`, routers in
  `backend/api/routes/*.py`).
- `GET /api/v1/projects` lists all projects (`backend/api/routes/projects.py:48-55`).
- Any caller can delete a project and its files on disk (`projects.py:105-116`), delete files
  (`files.py:136-155`), or wipe a project's whole chat history (`chat.py:117-126`).
- Chat history is a single shared thread per project with no author (`chat_messages` has no user
  column, `backend/db/database.py:145-152`).
- Agent tools run with whatever scope the LLM passes (`backend/rag/chain.py:245-377`).

Inside one tenant (ADR 0001), different people need different rights: an inspector uploads
reports, a reviewer verifies them, a viewer only reads, an auditor reads everything but changes
nothing. Access is mostly **per project**: an inspector works on a few buildings, not all of them.

Authentication is handled separately: the `CurrentUser` dependency (branch `feat/auth-oidc`,
`backend/core/auth.py`) validates an OIDC JWT against **one exact issuer** and exposes `sub`,
`email`, `name`, `preferred_username`, `roles` (Entra `roles`, Keycloak realm/client roles),
`groups`, `issuer` and `tenant_id` (from `tid` / `tenant_id` / `tenant` / `org_id` / Keycloak
`organization`; claim paths overridable via `OIDC_ROLES_CLAIM`, `OIDC_GROUPS_CLAIM`,
`OIDC_TENANT_CLAIM`). `tenant_id` is `None` when the token carries several organizations or none.
With `AUTH_ENABLED=false` a fixed `dev_user()` without roles or tenant is returned.
This ADR decides what roles exist, what each may do per module, where role assignments live and how
the backend enforces them.

## Decision drivers

1. Least privilege per project; tenant-wide rights only for admins and auditors.
2. One source of truth for the permission matrix, unit-testable, also served to the frontend.
3. Backend is authoritative; the frontend only hides what the user cannot do (CLAUDE.md: no
   business logic in components).
4. Works with any OIDC IdP (Keycloak, Entra ID, Auth0...) without IdP-specific project modelling.
5. Changes of project membership take effect immediately (no re-login).
6. Separation of duties for verification (author cannot approve their own work).

## Roles

Two scopes. A user has at most one tenant role and at most one role per project.

| Role | Scope | Purpose |
|---|---|---|
| `tenant_admin` | Tenant | Manages users, memberships, modules, licensed corpora; full access to all projects of the tenant. |
| `auditor` | Tenant | Read-only on all projects, chat histories and the audit log (compliance, CSRD/AI-Act traceability). Cannot ask, upload, edit or approve. |
| `member` | Tenant | Default for any authenticated user of the tenant. Grants nothing by itself; rights come from project roles. Flag `can_create_projects` allows creating projects. |
| `project_manager` | Project | Owns a project: edits it, manages its members, uploads/deletes files, triggers enrichment. |
| `inspector` | Project | Field/technical author: uploads files, asks the assistant, records findings. |
| `reviewer` | Project | Reviewer/verifier: reads everything, comments, approves or rejects findings and reports (cannot approve items they authored). |
| `viewer` | Project | Reads project data and asks the assistant. |

The project creator becomes `project_manager` of the new project.

## Permission matrix

Permissions are strings `<module>.<action>`. `own` = only on resources the user created
(`files.uploaded_by`, `chat_messages.user_id`). `-` = denied.

| Permission | tenant_admin | project_manager | inspector | reviewer | viewer | auditor |
|---|---|---|---|---|---|---|
| **Projects (core)** | | | | | | |
| `projects.read` | yes | yes | yes | yes | yes | yes |
| `projects.create` (tenant-level) | yes | via `can_create_projects` | via flag | via flag | via flag | - |
| `projects.update` | yes | yes | - | - | - | - |
| `projects.delete` | yes | yes | - | - | - | - |
| `projects.manage_members` | yes | yes | - | - | - | - |
| **Files** | | | | | | |
| `files.read` (list, status, download) | yes | yes | yes | yes | yes | yes |
| `files.upload` | yes | yes | yes | - | - | - |
| `files.delete` | yes | yes | own | - | - | - |
| **Chat (assistant)** | | | | | | |
| `chat.ask` | yes | yes | yes | yes | yes | - |
| `chat.read_own` | yes | yes | yes | yes | yes | - |
| `chat.read_all` (all users' threads in project) | yes | yes | - | yes | - | yes |
| `chat.clear_own` | yes | yes | yes | yes | yes | - |
| **Carbon (CSRD E1-6)** | | | | | | |
| `carbon.read` | yes | yes | yes | yes | yes | yes |
| `carbon.export` | yes | yes | - | yes | - | yes |
| `carbon.recompute` (recalculate a project's carbon from its stored quantities) | yes | yes | yes | - | - | - |
| `carbon.manage_factors` (tenant emission-factor library: datasets, CSV import, tenant-wide recalculation) | yes | - | - | - | - | - |
| **Cadastre / enrichment** | | | | | | |
| `cadastre.read` (summary, KML) | yes | yes | yes | yes | yes | yes |
| `cadastre.refresh` | yes | yes | - | - | - | - |
| **Verification** (module to be built) | | | | | | |
| `verification.read` | yes | yes | yes | yes | yes | yes |
| `verification.submit` (submit findings/report for review) | yes | yes | yes | - | - | - |
| `verification.comment` | yes | yes | yes | yes | - | - |
| `verification.approve` / `verification.reject` | - | - | - | yes, not own | - | - |
| **Licensed corpora (#85)** | | | | | | |
| `corpora.manage` (upload, licence, delete) | yes | - | - | - | - | - |
| `corpora.enable_for_project` | yes | yes | - | - | - | - |
| **Tenant administration** | | | | | | |
| `tenant.manage_users` / `tenant.manage_roles` | yes | - | - | - | - | - |
| `tenant.manage_modules` | yes | - | - | - | - | - |
| `tenant.manage_settings` (tenant display name, #213) | yes | - | - | - | - | - |
| `audit.read` | yes | - | - | - | - | yes |

Notes:

- `tenant_admin` does not get `verification.approve`: sign-off requires an explicit `reviewer`
  project role (separation of duties). A tenant admin may assign themselves that role, which is
  audited.
- Auditors cannot `chat.ask`: asking writes chat rows and calls the LLM; auditing is read-only.
- Chat becomes **per-user threads** (`chat_messages.user_id`, ADR 0001 schema). `DELETE /chat` clears
  only the caller's thread; deleting other users' history is a retention-policy job, not an endpoint.
- Agent tools inherit the module permission: `vector_search`/`sql_query` require `chat.ask`;
  `carbon_summary` additionally requires `carbon.read` and the carbon module (ADR 0003).
- Project visibility: users without a project role (and not `tenant_admin`/`auditor`) do not see the
  project at all; endpoints answer **404, not 403**, to avoid revealing existence. A user who can see
  the project but lacks the action permission gets **403**.

## Where roles live: considered options

### Option A: Everything in IdP claims (`roles`/`groups` carry tenant and project roles)

- Good: one place for IT to manage; no user tables in the app.
- Bad: project roles (hundreds of projects, changing weekly) do not belong in an IdP; group
  explosion (`proj-123-inspector`), token size limits, changes need a new token.
- Bad: each IdP models groups differently; project managers cannot self-manage their teams.

### Option B: Everything in the application database

- Good: immediate changes, PMs manage their teams in-app, IdP-agnostic, easy to test.
- Bad: duplicates the organization's group management for tenant-level roles; joiners/leavers
  handled in two places; offboarding risk if the app is not told.

### Option C: Hybrid (chosen)

- **IdP** is authoritative for identity (`sub`, `email`, `name`), **tenant membership**
  (tenant claim, mapped through `tenant_identities`, ADR 0001) and, optionally, **tenant roles**
  via groups/roles.
- **App DB** is authoritative for **project memberships and project roles**, and stores the
  effective tenant role.
- Per tenant, a `tenant_role_mappings` table maps IdP group/role values to `tenant_admin` /
  `auditor` / `member` (+ `can_create_projects`). On each authenticated request (cached per token
  `jti`/expiry) the tenant role is re-derived from the token when a mapping exists
  (`managed_by = 'idp'`), otherwise the DB value set by a tenant admin is used (`managed_by = 'app'`).
- A platform operator role (claim value `bi:platform_admin`) gives access to platform endpoints
  (create tenant, suspend tenant); it does **not** bypass RLS on tenant data.

Rationale: tenant-level roles change rarely and belong to the customer's IT (offboarding through
the IdP works immediately: no valid token, no access); project-level roles are product data that
project managers maintain themselves.

## Decision

Option C (hybrid), the six roles above, the permission matrix above as the single source of truth in
`backend/core/rbac.py`, enforced by FastAPI dependencies on every route and by permission-filtered
agent tool sets.

### Data model (SQL sketch)

All tables are tenant-owned and get the ADR 0001 RLS policy.

```sql
CREATE TABLE tenant_memberships (
    tenant_id           UUID NOT NULL REFERENCES tenants(id) DEFAULT app_current_tenant(),
    user_id             UUID NOT NULL REFERENCES users(id),
    tenant_role         TEXT NOT NULL DEFAULT 'member'
                        CHECK (tenant_role IN ('tenant_admin', 'auditor', 'member')),
    can_create_projects BOOLEAN NOT NULL DEFAULT false,
    managed_by          TEXT NOT NULL DEFAULT 'app' CHECK (managed_by IN ('app', 'idp')),
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    last_seen_at        TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, user_id)
);

CREATE TABLE project_memberships (
    tenant_id    UUID   NOT NULL DEFAULT app_current_tenant(),
    project_id   BIGINT NOT NULL,
    user_id      UUID   NOT NULL,
    project_role TEXT   NOT NULL
                 CHECK (project_role IN ('project_manager', 'inspector', 'reviewer', 'viewer')),
    granted_by   UUID REFERENCES users(id),
    granted_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, project_id, user_id),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, user_id)    REFERENCES tenant_memberships(tenant_id, user_id) ON DELETE CASCADE
);
CREATE INDEX ON project_memberships (tenant_id, user_id);

CREATE TABLE tenant_role_mappings (      -- IdP group/role value -> tenant role
    tenant_id           UUID NOT NULL DEFAULT app_current_tenant(),
    idp_value           TEXT NOT NULL,   -- an entry of the "groups" or "roles" claim
    tenant_role         TEXT NOT NULL CHECK (tenant_role IN ('tenant_admin', 'auditor', 'member')),
    can_create_projects BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, idp_value)
);

CREATE TABLE audit_events (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   UUID NOT NULL DEFAULT app_current_tenant(),
    user_id     UUID,
    action      TEXT NOT NULL,             -- permission string, e.g. 'files.delete'
    resource    TEXT NOT NULL,             -- e.g. 'project:12/file:40'
    outcome     TEXT NOT NULL CHECK (outcome IN ('allowed', 'denied')),
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    details     JSONB NOT NULL DEFAULT '{}'::jsonb
);
-- audit_events: bi_app gets INSERT + SELECT only (no UPDATE/DELETE): append-only.
```

**Audit retention and export** (migration `core/0016`). Each tenant keeps its events
`AUDIT_RETENTION_DEFAULT_DAYS`, or a value a tenant admin sets (`tenant.manage_settings`) within
`AUDIT_RETENTION_MIN_DAYS`..`AUDIT_RETENTION_MAX_DAYS` (table `tenant_audit_settings`). The
purge goes through the `SECURITY DEFINER` function `audit_events_purge`, which chooses the cutoff
itself (never under 7 days), deletes only the transaction tenant's rows and appends an
`audit.purge` event; the append-only trigger lets only that function delete, and `bi_app` still
has no `DELETE` privilege. It runs periodically in the API when enabled (`AUDIT_PURGE_INTERVAL_SECONDS`, off by default,
advisory lock) or from `python -m backend.audit_maintenance purge`. Holders of `audit.read`
export the log as CSV or JSON Lines (`GET /api/v1/admin/audit-events/export`, date range, event
type and outcome filters, streamed in keyset pages); the export is audited at its start and at
its end with the row count and the SHA-256 of the exported bytes.

### Enforcement in the backend

```
JWT --(feat/auth-oidc)--> CurrentUser{sub, email, name, roles, groups, tenant_id, issuer}
    --> get_auth_context():   tenant = resolve_tenant(user, X-Tenant header)   (see below;
                                       403 if unknown, not asserted by the token, or suspended)
                              user   = upsert users (issuer, sub)          (JIT provisioning)
                              tenant_role = mapping(groups/roles) or tenant_memberships
                              -> AuthContext{tenant_id, user_id, tenant_role, can_create_projects}
    --> require_project_permission("files.upload")(project_id path param):
                              project_role = project_memberships (inside tenant_tx, RLS on)
                              perms = rbac.permissions_for(tenant_role, project_role)
                              404 if no project visibility, 403 if permission missing
                              -> ProjectAccess{auth, project_id, project_role, permissions}
```

- `backend/core/rbac.py` (new, pure Python, no I/O): `Role` enums, `PERMISSIONS: dict[role,
  frozenset[str]]`, `permissions_for(tenant_role, project_role) -> frozenset[str]`,
  `can(perms, permission, *, owner_id=None, user_id=None)` for the `own` cases.
- `backend/api/deps.py` (new): `get_auth_context`, `require_tenant_permission(p)`,
  `require_project_permission(p)`, plus the `tenant_tx` connection dependency from ADR 0001.
  Routes declare permissions in their signature, e.g.
  `access: ProjectAccess = Depends(require_project_permission("files.upload"))`.
- `GET /api/v1/projects` returns projects where the user has a membership, or all tenant projects
  for `tenant_admin`/`auditor`.
- Agent (`backend/rag/chain.py`): `run_chat_graph` receives `ProjectAccess`; `_build_tools` includes
  a tool only when its required permission is present and its module is enabled (ADR 0003); tool
  closures use the server-side project id only.
- Background jobs carry the `TenantContext` (ADR 0001) and the acting `user_id` for audit.
- Every write and every denied request emits an `audit_events` row.
- Frontend: `GET /api/v1/me` returns user, tenant, tenant role, enabled modules and a
  `permissions` map per project (from `rbac.permissions_for`). Components use it only to hide or
  disable controls; all calls still go through `frontend/src/services/api.ts`, which attaches the
  bearer token.

### Tenant resolution and authentication edge cases

These answer the open points raised by the `feat/auth-oidc` implementation.

**1. Multi-tenant Entra ID apps (`/common` / `/organizations` authority).** Not supported in the
first iteration: one deployment trusts one exact issuer (current validator behaviour), which covers
one Keycloak realm hosting several organizations, or one Entra tenant. When multi-tenant Entra is
needed, the validator accepts a token only if its `iss`
(`https://login.microsoftonline.com/{tid}/v2.0`) is the issuer of a registered
`tenant_identities` row (allow-list read from the DB and cached), and additionally checks that the
`tid` claim equals the `{tid}` in `iss`. Never accept issuers by pattern alone: any Entra tenant in
the world could otherwise sign in. Tenant onboarding then means inserting the customer's `tid`
into `tenant_identities` (after admin consent in Entra).

**2. Users in several organizations (Keycloak `organization` with more than one entry).** The
active tenant is selected per request with an `X-Tenant` header (application tenant slug), but
only among the tenants **asserted by the token**:

- `CurrentUser` must expose the full list of external tenant values (`tenant_ids: list[str]`, in
  addition to the existing single `tenant_id`); requested change on `feat/auth-oidc`.
- `resolve_tenant`: candidates = `tenant_identities` rows matching (`issuer`, each value of
  `tenant_ids`) for active tenants. Exactly one candidate and no header -> that tenant. Header
  present -> it must name one of the candidates, else 403. Several candidates and no header ->
  400 `tenant_selection_required` listing the candidate slugs. Zero candidates -> 403.
- Preferred where the IdP supports it: request a token scoped to one organization (Keycloak
  `organization:<alias>` scope), which yields a single value and needs no header.
- `GET /api/v1/me` returns `available_tenants`; the frontend shows a tenant switcher and sends
  `X-Tenant` from `services/api.ts`. React Query caches are keyed by tenant and cleared on switch.
- App-only "guest" memberships (an external consultant invited without an IdP organization) are
  out of scope; tenant access always requires an IdP assertion.

**3. Development mode (`AUTH_ENABLED=false`).** `dev_user()` has no tenant and no roles, so the
auth context is completed from settings in `backend/core/config.py`:
`AUTH_DEV_TENANT_SLUG` (default `default`, created at startup if missing), `AUTH_DEV_TENANT_ROLE`
(default `tenant_admin`) and `AUTH_DEV_CAN_CREATE_PROJECTS` (default `true`). The dev user goes
through the same `tenant_tx` and RLS path as real users, so local development exercises isolation.
Safety: the backend refuses to start with `AUTH_ENABLED=false` unless `ENVIRONMENT` is `dev` or
`test`. RBAC and isolation tests do not use dev mode; they use tokens signed by a test key
(validator configured with a local JWKS) so every role can be exercised.

### Optional hardening

Later: an RLS policy on `projects` and child tables that also requires a
`project_memberships` row for `app_current_user()` (or a tenant-wide role). Not in the first
iteration: it complicates background jobs and admin views, and the tenant boundary, the one that
must never fail, is already enforced in the database.

Implemented (migration `core/0015_rls_hardening`, [database.md](../database.md#project-membership)):
a RESTRICTIVE `project_access` policy on `projects`, `files`, `chunks`, `chunk_embeddings`,
`chat_messages`, `carbon_reports`, `pipeline_runs`, AND-ed with the tenant policy. A row is
visible when the user has an active project role on it, or an active `tenant_admin` / `auditor`
membership (admin views), or the unit of work declares that it sees every project of the tenant
(`TenantContext.all_projects`, set with `tenant.for_job(name)` by the ingestion orchestrator,
the relocation script and the eval harness, and by the request context when `AUTH_ENFORCEMENT`
is not `enforce`). Without user and without declaration: no row. Creators may insert a project
in their own name and become its manager in the same transaction. `tenant_memberships` and
`project_memberships` stay tenant-scoped (they are what the policy reads). Per-user chat threads
(`chat.read_own`) remain an API-level rule.

### Tests

1. Unit: the matrix in `rbac.py` matches a checked-in table (snapshot), and invariants hold
   (auditor has no write permission; nobody but reviewer has `verification.approve`).
2. "No unguarded route": iterate `app.routes`; every `/api/v1/**` route must depend on
   `get_auth_context` and declare exactly one `require_*_permission` (marker attribute on the
   dependency). `/health` is the only allowlisted public route.
3. Role x endpoint matrix: parametrized API test generated from the route->permission registry and
   `PERMISSIONS`; for each role the expected status is 2xx, 403 or 404.
4. Ownership: inspector can delete own file, not another inspector's; reviewer cannot approve own
   finding.
5. Agent: a viewer's tool list excludes tools whose module is disabled; carbon tool absent without
   `carbon.read`.
6. IdP mapping: token groups change -> tenant role changes on next request; tenant claim no longer contains the tenant ->
   403.

## Consequences

Positive:

- Clear least-privilege model aligned with how inspection projects are staffed.
- Single matrix drives backend enforcement, tests and frontend visibility.
- IdP offboarding is immediate; project staffing is self-service for project managers.

Negative / costs:

- New tables and an admin UI/API for memberships and role mappings.
- Every route signature changes; existing integration tests (`tests/integration/test_api.py`) need
  an authenticated client fixture (test JWT signed by a local key).
- Shared chat history per project disappears in favour of per-user threads (`chat.read_all` covers
  reviewers/auditors). This is a visible behaviour change for existing users.
- A user deleted from the IdP keeps rows in `users`/memberships until a cleanup job runs (harmless:
  no token, no access).

## Migration plan

1. Requires ADR 0001 steps up to the `tenant_tx` refactor and `feat/auth-oidc` merged.
2. Create `tenant_memberships`, `project_memberships`, `tenant_role_mappings`, `audit_events`.
3. Bootstrap: the first user of the default tenant whose token carries the configured
   `BOOTSTRAP_ADMIN_SUB`/group becomes `tenant_admin` (setting in `backend/core/config.py`).
4. Backfill: existing projects have no members; tenant admins see them all and assign project
   managers. Existing `chat_messages` get `user_id = NULL` and remain visible through `chat.read_all`.
5. Ship `rbac.py` + dependencies with an `AUTH_ENFORCEMENT` setting (`off` -> `log` -> `enforce`) so
   denials are first logged in staging, then enforced.
6. Frontend: consume `/api/v1/me`, attach the token, hide disallowed actions.
