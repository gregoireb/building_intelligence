# Architecture Decision Records

MADR-style records of significant architecture decisions. Numbered, never renumbered; a superseded
ADR stays and links to its successor.

| ADR | Title | Status | Tickets |
|---|---|---|---|
| [0001](0001-multi-tenancy-and-data-isolation.md) | Multi-tenancy model and data isolation (shared schema + RLS) | Accepted (steps 1-9 implemented) | #2, #85 |
| [0002](0002-role-based-access-control.md) | Role-based access control | Accepted (steps 10-12, 18 implemented) | #3 |
| [0003](0003-module-registry.md) | Module registry and per-tenant enablement | Accepted (steps 14-16 implemented) | #5 |

Spikes live in [`spikes/`](spikes/) (throw-away SQL/code backing a decision; never run them against
the application database).

## Implementation plan for ADRs 0001-0003

Ordered, ticket-sized steps. Each step is shippable on its own and keeps the suite green.
Implementation notes for steps 4-9: [database.md](../database.md#tenancy),
[authentication.md](../authentication.md#tenants), [security.md](../security.md#tenant-isolation);
for steps 10-12 and 18: [authentication.md](../authentication.md#roles-and-permissions),
[security.md](../security.md#role-based-access-control); for steps 14-16: [modules.md](../modules.md).
Deviations from ADR 0002: `/api/v1/me` stays identity-only and `GET /api/v1/me/access` carries
the tenant role and per-project permissions; tenant roles are re-derived on every request (no
per-`jti` cache: one indexed read, a write only on change); dev mode reuses `AUTH_DEV_ROLES`
instead of `AUTH_DEV_TENANT_ROLE` / `AUTH_DEV_CAN_CREATE_PROJECTS`; the first admin is bootstrapped
with `python -m backend.tenants add-member` / `map-role` rather than a `BOOTSTRAP_ADMIN_SUB`
setting; legacy project creators are backfilled as project managers.
Deviation from ADR 0001, resolved by `core/0015_rls_hardening`: `tenants` now has RLS (the runtime
role sees its own tenant), `tenant_identities` is private, and the tenant is resolved before one is
set through the `SECURITY DEFINER` `tenant_lookup_*` functions. `bi_ops` is `NOLOGIN NOBYPASSRLS`
with explicit, logged break-glass policies instead of `BYPASSRLS`
([database.md](../database.md#break-glass-access)).

| # | Step | ADR | Depends on | Status |
|---|---|---|---|---|
| 1 | Security fix: remove the LLM-controlled `project_id` argument from agent tools and from `AGENT_SYSTEM_PROMPT`; scope tools from server context only (`backend/rag/chain.py`, `backend/rag/prompts.py`). | 0001 | - | Done |
| 2 | SQL migration runner (`backend/db/migrate.py`, `schema_migrations`), baseline `core/0001` from current `init_db()` DDL; startup verifies migrations. | 0003 | - | Done |
| 3 | Split DB roles: `bi_owner` (migrations) and `bi_app` (`NOSUPERUSER NOBYPASSRLS`), `DATABASE_MIGRATION_URL` setting, Compose init script, startup guard rejecting superuser/BYPASSRLS runtime roles. | 0001 | 2 | Done |
| 4 | Tenancy schema: `tenants`, `tenant_identities`, `users`, default tenant, `tenant_id` columns with backfill, composite FKs, indexes; denormalize `tenant_id`/`project_id` on `chunk_embeddings`. | 0001 | 2 | Done |
| 5 | `TenantContext` + `tenant_tx` helper; refactor `backend/db/database.py` helpers, all routes, orchestrator background jobs and agent tools to run in short tenant transactions (RLS still off). | 0001 | 4 | Done |
| 6 | Auth context: `resolve_tenant` (issuer + tenant claim, `X-Tenant` selection among token-asserted tenants), JIT user provisioning, dev-mode tenant/role settings with environment guard. | 0002 | 5, feat/auth-oidc | Done |
| 7 | Enable + force RLS and policies on all tenant tables; isolation tests: catalog, fail-closed, WITH CHECK, runtime-role guard. | 0001 | 3, 5 | Done |
| 8 | Tenant-aware vector search: iterative HNSW scan settings, materialized-candidates query with re-sort, small-tenant recall test. | 0001 | 7 | Done |
| 9 | Tenant-scoped storage: `storage_key`, `data/tenants/<t>/projects/<p>/files/<id>_<name>`, path assertions, one-off data move script. | 0001 | 4 | Done |
| 10 | RBAC core: `backend/core/rbac.py` matrix, `tenant_memberships`, `project_memberships`, `tenant_role_mappings`, `require_*_permission` dependencies, bootstrap admin. | 0002 | 6 | Done |
| 11 | Apply permissions to every route (`AUTH_ENFORCEMENT` off/log/enforce), project list filtered by membership, per-user chat threads, "no unguarded route" test and role x endpoint matrix tests. | 0002 | 10 | Done |
| 12 | Membership and tenant admin API: project members, tenant users/roles, IdP group mappings. | 0002 | 10 | Done |
| 13 | `GET /api/v1/me` (user, available tenants, tenant role, per-project permissions, modules) and frontend auth context, tenant switcher, permission-aware UI. | 0002 | 11 | Started: `GET /api/v1/me/access` (tenant role, tenant and per-project permissions, enabled modules); available tenants and frontend open |
| 14 | Module registry backend: `ModuleSpec`, registry, existing routers wrapped as modules, agent tools as `ToolSpec`s filtered by permission. | 0003 | 2, 10 | Done |
| 15 | Per-tenant enablement: `tenant_modules`, `require_module` (404 when disabled), module dependencies, `/me.modules`. | 0003 | 14 | Done (`/me/access` `modules`, `GET /api/v1/modules`, admin toggle, CLI, tabs hidden) |
| 16 | Extract module hooks: carbon (`_insert_carbon_reports`) and cadastre enrichment (project creation) into `on_chunks_persisted` / `on_project_created`. | 0003 | 14 | Done |
| 17 | Frontend module manifests: dynamic project tabs and routes in `ProjectDetail.tsx` / `App.tsx`. | 0003 | 13, 15 | - |
| 18 | Audit log: `audit_events` append-only table, writes and denials recorded, `audit.read` endpoint; per-tenant retention purge and CSV / JSON Lines export (migration `core/0016`). | 0002 | 11 | Done |
| 19 | Licensed corpora (#85): `corpora`, `project_corpora`, corpus upload, retrieval over enabled corpora, licence-expiry purge, canary isolation test. | 0001 | 8, 9, 15 | - |
| 20 | Cross-tenant API isolation suite enumerating all routes, run in CI against a non-bypass role. | 0001 | 11 | Started: tenant-level suite in `tests/integration/test_tenant_isolation_api.py`; role-level matrix in `tests/integration/test_rbac_api.py` |

Local password accounts (#206, outside the numbered plan): backend-issued tokens next to OIDC,
invitations, private credential tables behind `SECURITY DEFINER` functions; see
[authentication.md](../authentication.md#local-accounts).

Done outside the numbered steps: registry hardening and break-glass `bi_ops` (ADR 0001),
project-membership RLS (ADR 0002 "Optional hardening"), both in `core/0015_rls_hardening`.

Later / not scheduled: multi-tenant Entra issuer allow-list (ADR 0002), `chunk_embeddings` partitioning for very large tenants (ADR 0001),
dedicated-database "silo tier" (ADR 0001), entry-point plugins (ADR 0003).
