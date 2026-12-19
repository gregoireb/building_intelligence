# ADR 0003: Modular app architecture (module registry) and per-tenant enablement

- Status: Accepted (plan steps 14-16 implemented, see [modules.md](../modules.md))
- Date: 2026-12-13
- Tickets: #5 (Modular app architecture), shapes #2 and #3; implemented by #174, #175, #176
- Related: [ADR 0001 Multi-tenancy](0001-multi-tenancy-and-data-isolation.md),
  [ADR 0002 RBAC](0002-role-based-access-control.md)

## Context and problem statement

Features are hard-wired today:

- Backend routers are imported and mounted one by one (`backend/api/routes/__init__.py`,
  `backend/main.py:34-38`).
- Agent tools are a fixed list in one closure (`backend/rag/chain.py:245-377`: `vector_search`,
  `sql_query`, `carbon_summary`).
- Cross-feature side effects live in the orchestrator: carbon rows are written during IFC ingestion
  (`backend/pipeline/orchestrator.py:111-134`), Geoportail enrichment runs inside project creation
  (`backend/api/routes/projects.py:69-80`), connectors are chosen by an `if` chain
  (`orchestrator.py:41-62`).
- DDL for every feature sits in one `init_db()` (`backend/db/database.py:95-196`); there is no
  migration tool.
- The frontend hard-codes project tabs (`frontend/src/pages/ProjectDetail.tsx:13` and `:72`:
  `'cadastre' | 'files' | 'chat' | 'carbon'`) and routes (`frontend/src/App.tsx`).

Tenants will buy different capabilities (carbon/CSRD, cadastre enrichment for Luxembourg only,
verification workflow, licensed corpora). We need a definition of "module", a way to enable it per
tenant, and a schema/migration story compatible with the shared-schema RLS model of ADR 0001.

## Decision drivers

1. Adding a module should not require editing `main.py`, `chain.py` and `ProjectDetail.tsx`.
2. A disabled module must be unreachable (API, agent tools, pipeline hooks, UI), not just hidden.
3. One schema for all tenants (ADR 0001): enablement is runtime state, not schema state.
4. Keep it simple for a small team; no plugin marketplace now.
5. Module permissions plug into the RBAC matrix (ADR 0002).

## What a module is

A module is a directory with a manifest, owned end-to-end by one feature:

| Part | Backend | Frontend |
|---|---|---|
| Identity | `key` (`carbon`), `name`, `version`, `depends_on` (`["files"]`), `core: bool`, `default_enabled` | same `key` |
| API | one or more `APIRouter`s under `/api/v1/...` | API functions in `frontend/src/services/api.ts` (stays the single HTTP entry point, per CLAUDE.md) |
| Agent | tool factories `(ToolContext) -> BaseTool`, each with a required permission | - |
| Pipeline | connectors (`DataConnector` subclasses keyed by `SourceType`) and hooks (`on_project_created`, `on_chunks_persisted`) | - |
| Data | ordered SQL migrations in `migrations/` (every table tenant-owned + RLS, checked by the ADR 0001 catalog test) | - |
| Permissions | the `<key>.<action>` strings it introduces and their default role grants (merged into `backend/core/rbac.py`) | - |
| UI | - | routes, project tabs / nav entries, each with a required permission |

Initial mapping of existing code:

| Module | Core | Contents (today's code) |
|---|---|---|
| `projects` | yes | `routes/projects.py`, `projects` table, `/me`, memberships (ADR 0002) |
| `files` | yes | `routes/files.py`, `files`, `chunks`, `chunk_embeddings`, `pipeline_runs`, PDF + IFC connectors, orchestrator |
| `chat` | no (default on) | `routes/chat.py`, `chat_messages`, `rag/chain.py` agent, tools `vector_search`, `sql_query` |
| `carbon` | no | `routes/carbon.py`, `carbon_reports`, tool `carbon_summary`, hook `on_chunks_persisted` (moved from `orchestrator._insert_carbon_reports`) |
| `cadastre` | no | `routes/cadastre.py`, Geoportail connector, hook `on_project_created` (moved from `projects.py:69-80`) |
| `verification` | no | future: review/approval workflow (ADR 0002 `verification.*`) |
| `corpora` | no | future (#85): `corpora`, `project_corpora`, corpus upload, retrieval extension |

## Considered options

### Option A: In-process static registry (chosen)

Modules live in `backend/modules/<key>/` and `frontend/src/modules/<key>/`, each exporting a
manifest; a registry lists them explicitly.

- Good: simple, typed, greppable; one deployable; tests see every module.
- Good: easy to evolve to Option B later (the manifest is the same contract).
- Bad: all modules ship in every deployment (enablement is per tenant at runtime).

### Option B: Python entry-point plugins (`importlib.metadata.entry_points(group="bi.modules")`)

- Good: third parties can ship modules as packages.
- Bad: versioning and migration ordering across packages, harder to test; premature for now.

### Option C: Modules as separate services behind a gateway

- Good: independent scaling and deployment.
- Bad: distributed auth/tenancy, cross-service agent tools, far too heavy for the MVP.

## Decision

**Option A**, with a manifest contract that keeps Option B possible.

### Backend contract (sketch)

```python
# backend/modules/base.py
@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    permission: str                                  # e.g. "carbon.read"
    factory: Callable[[ToolContext], BaseTool]       # ToolContext = ProjectAccess + conn + tenant_tx

@dataclass(frozen=True, slots=True)
class ModuleSpec:
    key: str
    name: str
    version: str
    core: bool = False
    default_enabled: bool = False
    depends_on: tuple[str, ...] = ()
    routers: tuple[APIRouter, ...] = ()
    tools: tuple[ToolSpec, ...] = ()
    connectors: Mapping[SourceType, type[DataConnector]] = field(default_factory=dict)
    hooks: Mapping[str, Callable[..., None]] = field(default_factory=dict)
    permissions: Mapping[str, frozenset[str]] = field(default_factory=dict)  # permission -> roles
    migrations_dir: Path | None = None

# backend/modules/registry.py
MODULES: tuple[ModuleSpec, ...] = (projects.MODULE, files.MODULE, chat.MODULE,
                                   carbon.MODULE, cadastre.MODULE)
```

- `backend/main.py` loops over `MODULES` and mounts each router with
  `dependencies=[Depends(require_module(spec.key))]` (core modules skip it).
- `require_module(key)`: reads the tenant's enabled set (from `tenant_modules`, cached per request in
  the `AuthContext`) and returns **404** when disabled, so a disabled module looks absent.
- `rag/chain.py` `_build_tools` becomes: for each enabled module, for each `ToolSpec` whose
  permission is in `ProjectAccess.permissions`, call `factory(ctx)`. The system prompt lists only
  the tools present.
- The orchestrator resolves connectors from the merged `connectors` maps of enabled modules and
  fires hooks (`on_project_created`, `on_chunks_persisted`) for enabled modules only, inside
  `tenant_tx`.
- `backend/core/rbac.py` merges module permission grants at import time; a duplicate permission
  string across modules is a startup error.

### Per-tenant enablement

```sql
CREATE TABLE tenant_modules (
    tenant_id  UUID NOT NULL DEFAULT app_current_tenant(),
    module_key TEXT NOT NULL,                -- validated against the registry at write time
    enabled    BOOLEAN NOT NULL DEFAULT true,
    settings   JSONB NOT NULL DEFAULT '{}'::jsonb,   -- module-specific per-tenant settings
    enabled_by UUID REFERENCES users(id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, module_key)
);
-- RLS: the ADR 0001 tenant_isolation policy.
```

- Effective set = core modules + modules with `enabled = true` (rows created from `default_enabled`
  when a tenant is provisioned). Enabling a module requires its `depends_on` to be enabled;
  disabling refuses while a dependent is enabled.
- `tenant.manage_modules` (ADR 0002, tenant admin) toggles modules; platform operators control which
  modules a tenant may enable (licensing) through a non-tenant table `module_entitlements` managed
  by the platform API.
- Disabling keeps the data (rows stay, RLS still applies); re-enabling restores access. Deleting a
  module's data is an explicit admin action.
- Per-project enablement is out of scope; if needed later, add `project_modules` with the same shape.

### Migrations

- New lightweight runner `backend/db/migrate.py`: plain `.sql` files
  `backend/modules/<key>/migrations/NNNN_<name>.sql`, applied in module dependency order (core
  first), tracked in `schema_migrations(module_key, version, checksum, applied_at)`, each file in a
  transaction, run as `bi_owner` (`DATABASE_MIGRATION_URL`, ADR 0001), via
  `uv run python -m backend.db.migrate`. Chosen over Alembic because the codebase uses plain SQL
  with no ORM models to autogenerate from, and per-module ordering is simple to express.
- **All module migrations run for all tenants**, regardless of enablement (shared schema). This
  is what makes enablement a cheap runtime toggle.
- The baseline `core/0001` reproduces today's `init_db()` DDL (`IF NOT EXISTS`, so it is a no-op on
  existing databases). `init_db()` is then reduced to "check migrations are applied" at startup;
  the embedding-dimension check (`database.py:186-193`) stays.
- Every module table must be tenant-owned with RLS; the ADR 0001 catalog test enforces it.

### Frontend contract

```ts
// frontend/src/modules/types.ts
export interface ProjectTab {
  id: string                    // 'carbon'
  label: string                 // 'Carbon'
  permission: string            // 'carbon.read'
  component: React.ComponentType<{ projectId: number }>
}
export interface ModuleManifest {
  key: string                   // must match the backend key
  projectTabs?: ProjectTab[]
  routes?: RouteObject[]        // top-level pages, e.g. tenant admin
  nav?: { label: string; path: string; permission: string }[]
}
// frontend/src/modules/index.ts exports MODULES: ModuleManifest[]
```

- `GET /api/v1/me` (ADR 0002) returns `modules: string[]` and per-project permissions; a React
  Query hook exposes them.
- `ProjectDetail.tsx` renders the tabs of enabled manifests filtered by permission instead of the
  hard-coded union type; `App.tsx` builds `appRouter` from core routes + enabled manifests' routes.
- Existing components move under their module folder (`components/CarbonDashboard` ->
  `modules/carbon/`, etc.); API calls stay in `services/api.ts` (optionally split into
  `services/api/<module>.ts` re-exported from `api.ts`).

## Consequences

Positive:

- New capability = new module folder + registry line on each side; `main.py`, `chain.py`,
  `ProjectDetail.tsx` stop growing.
- Disabled modules are unreachable through API, agent and pipeline, which also reduces the agent's
  tool surface (fewer tools, better tool selection).
- Migrations become explicit and versioned, a prerequisite for ADR 0001.

Negative / costs:

- Refactor of existing code into module folders (mostly moves; carbon and cadastre hooks need real
  extraction from the orchestrator and project routes).
- Two registries (backend and frontend) must agree on keys; a test compares the backend registry
  with a generated `frontend/src/modules/keys.json` (or `/me` validation in dev mode).
- All tables exist for all tenants even if a module is never enabled (negligible cost).

## Migration plan

1. Add the migration runner and baseline (`core/0001`), switch startup to "verify migrations".
2. Introduce `ModuleSpec`/registry with the existing routers wrapped as modules (no behaviour change).
3. Move agent tools into module `ToolSpec`s; build tools from the registry.
4. Extract carbon (`_insert_carbon_reports`) and cadastre enrichment into module hooks.
5. Add `tenant_modules`, `require_module`, `/me.modules`; default all existing modules to enabled for
   the default tenant.
6. Frontend manifests and dynamic tabs/routes.

## Implementation notes (plan steps 14-16)

Implemented as described above with these differences (details in [modules.md](../modules.md)):

- Modules shipped: `core` (projects, members, files, chat, access, tenant admin; tools
  `vector_search`, `sql_query`; PDF and IFC connectors), `carbon` (tool `carbon_summary`, hook
  `on_chunks_persisted`) and `cadastre` (Geoportail connector, hook `on_project_created`).
  `projects`, `files` and `chat` are grouped in `core` for now.
- `tenant_modules` is migration `core/0012` with `updated_by` instead of `enabled_by`. A missing
  row means `default_enabled` (no provisioning step for new tenants); existing tenants get
  explicit `carbon` and `cadastre` rows.
- The enabled set is read once per request by a FastAPI dependency (`get_enabled_modules`), not
  stored in `AuthContext`. `/me/access` (not `/me`) returns `modules`; `GET /api/v1/modules` and
  `PUT /api/v1/admin/modules/{key}` list and toggle them.
- Module permission grants stay in `backend/core/rbac.py`; route files stay in
  `backend/api/routes/`; module migrations stay in `core`; `module_entitlements` is not built.
- Frontend: tabs of disabled modules are hidden using `/me/access` `modules`; full frontend
  manifests remain plan step 17.
