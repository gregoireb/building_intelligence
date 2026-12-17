# Modules

Implementation of [ADR 0003](adr/0003-module-registry.md) (plan steps 14-16): features are
modules, declared in a static registry, and each tenant enables the non-core modules it uses.

## The registry

`backend/modules/registry.py` lists every module the backend ships, core first:

| Module | Core | Default | Routers | Agent tools | Connectors | Hooks |
|---|---|---|---|---|---|---|
| `core` | yes | on | `/me`, `/projects`, members, files, chat, `/modules`, `/admin` | `vector_search`, `sql_query` (`chat.ask`) | PDF, IFC | - |
| `carbon` | no | on | `/projects/{id}/carbon` | `carbon_summary` (`chat.ask` + `carbon.read`) | - | `on_chunks_persisted`: carbon reports for IFC files |
| `cadastre` | no | on | `/projects/{id}/cadastre[/kml]` | - | API (Geoportail) | `on_project_created`: Geoportail enrichment of the address |

A module is a `ModuleSpec` (`backend/modules/base.py`): `key`, `name`, `version`, `description`,
`core`, `default_enabled`, `depends_on`, `routers`, `tools` (`ToolSpec`: name, description,
required permissions, factory `ToolContext -> BaseTool`), `connectors` (`SourceType -> factory`)
and `hooks`. The registry is validated at import: unique keys, tool names and connector source
types, known dependencies (declared earlier), known hook names, tool permissions that exist in
`backend/core/rbac.py`.

What reads it:

- `backend/main.py` mounts every module's routers behind `get_current_user`; routers of non-core
  modules also get `require_module(key)`.
- `backend/rag/chain.py` `_build_tools` builds the agent tools from the enabled modules'
  `ToolSpec`s, keeping those whose permissions the caller holds (when enforcement is on).
- `backend/pipeline/orchestrator.py` resolves the connector of a source type from the enabled
  modules and fires `on_chunks_persisted` inside the transaction that stores the chunks.
- `POST /api/v1/projects` fires `on_project_created` after the project committed, outside any
  transaction; a failing hook is logged and never fails the creation. `defer(func, *args)` runs
  work after the response (background task).

## Per-tenant enablement

Table `tenant_modules` (migration `core/0012`, tenant-owned, RLS forced):
`(tenant_id, module_key) -> enabled, settings, updated_by, updated_at`.

- Effective set = core modules + modules whose row says `enabled`, or, without a row, whose
  `default_enabled` is true; a module whose dependency is off is off too.
- The migration records `carbon` and `cadastre` as enabled for tenants that existed before it.
  New tenants follow the defaults (every shipped module is on by default: no behaviour change).
- Enabling a module needs its `depends_on` enabled; disabling refuses while an enabled module
  depends on it (`409`). Core modules cannot be disabled (`409`).
- Disabling keeps the data: rows stay and come back when the module is enabled again.
- Enablement is independent of `AUTH_ENFORCEMENT`: it is product state, not a permission.

A disabled module is unreachable:

| Surface | Behaviour |
|---|---|
| API | every route of the module answers `404 Not Found`, before any permission check |
| Agent | its tools are not offered to the model |
| Pipeline | its connectors are not used (`Unsupported source type`), its hooks do not run |
| UI | its project tabs are hidden (`/me/access` `modules`) |

### API

| Endpoint | Permission |
|---|---|
| `GET /api/v1/modules` | any member: every module with `enabled` for the tenant, `core`, `depends_on`, `tools` |
| `PUT /api/v1/admin/modules/{module_key}` `{"enabled": bool}` | `tenant.manage_modules` (tenant admins); audited as `tenant.manage_modules` on `module:<key>` |
| `GET /api/v1/me/access` | `modules`: enabled module keys (drives the frontend tabs) |

The admin UI has a **Modules** section (Administration > Modules) with one switch per non-core
module.

### CLI

```bash
python -m backend.tenants modules acme              # key, state, source (core/tenant/default)
python -m backend.tenants disable-module acme cadastre
python -m backend.tenants enable-module acme cadastre
```

Toggles are audited (`details.via = "cli"`).

## Adding a module

1. Create `backend/modules/<key>/__init__.py` exporting `MODULE = ModuleSpec(...)` with its
   routers (each route still declares one RBAC requirement), tools, connectors and hooks.
2. Add it to `get_modules()` in `backend/modules/registry.py`, after its dependencies.
3. New permissions go to `backend/core/rbac.py` (`PROJECT_PERMISSIONS_BY_MODULE` and the role
   grants); new tables to a migration with RLS and `TENANT_TABLE_NAMES` (see
   [database.md](database.md)).
4. Frontend: give its project tab a `module` key in `ProjectDetail.tsx` (`TABS`).

## Deviations from ADR 0003

- One `core` module groups the ADR's `projects`, `files` and `chat` modules for now; `chat` can
  be split out later without changing the contract.
- Route files stay under `backend/api/routes/`; manifests reference them. Moving them into the
  module folders is mechanical and left for later.
- Module permission grants still live in `backend/core/rbac.py` (not merged from manifests);
  the registry only checks that tool permissions exist there.
- Migrations stay in `backend/db/migrations/core`; `ModuleSpec.migrations_dir` is reserved.
- No `module_entitlements` (platform licensing) table yet: every tenant may enable every module.
- Frontend manifests and dynamic routes (plan step 17) are not done: the project tabs carry a
  `module` key and are filtered by `/me/access` `modules`.
- Hook names follow the ADR: `on_project_created`, `on_chunks_persisted` (the ticket's
  `on_file_ingested`).
