# Modules

Implementation of [ADR 0003](adr/0003-module-registry.md) (plan steps 14-16): features are
modules, declared in a static registry, and each tenant enables the non-core modules it uses.

## The registry

`backend/modules/registry.py` lists every module the backend ships, core first:

| Module | Core | Default | Routers | Agent tools | Connectors | Hooks |
|---|---|---|---|---|---|---|
| `core` | yes | on | `/me`, `/projects`, members, files, chat, `/modules`, `/admin` | `vector_search`, `sql_query` (`chat.ask`) | PDF, IFC | - |
| `carbon` | no | on | `/projects/{id}/carbon[/recalculate]`, `/emission-factors[...]` | `carbon_summary` (`chat.ask` + `carbon.read`) | - | `on_chunks_persisted`: quantities + carbon rows for IFC files |
| `cadastre` | no | on | `/projects/{id}/cadastre[/kml]` | - | API (Geoportail) | `on_project_created`: Geoportail enrichment of the address |
| `corpora` | no | **off** | `/corpora[...]`, `/projects/{id}/corpora[/{corpus_id}]` | - (extends `vector_search`) | - (reuses PDF) | - |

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

## Licensed corpora

Module `corpora` (ticket #85, [ADR 0001](adr/0001-multi-tenancy-and-data-isolation.md#licensed-corpora-85-leak-paths-beyond-the-database)):
"bring your own norms". A tenant uploads norms it holds a licence for (DTU, Eurocodes, DIN, label
referentials) into **corpora** it owns; each project chooses which corpora its assistant may
retrieve from. The module is **off by default** (licensed content is opt-in): a tenant admin
enables it in Administration > Modules or with `python -m backend.tenants enable-module <tenant> corpora`.

Data (migration `core/0014_licensed_corpora`, every table tenant-owned with forced RLS):

| Table | Content |
|---|---|
| `corpora` | name (unique per tenant, case-insensitive), description, `licence_name`, `licensor`, `licence_expires_at` (NULL: no expiry), `licence_notes`, author, timestamps |
| `project_corpora` | `(tenant, project, corpus)` enablement, who and when; cascades from both sides |
| `corpus_files` | documents: `storage_key` under `tenants/<t>/corpora/<c>/files/<id>_<name>` (`CHECK` bound to the row's tenant and corpus), SHA-256, ingestion `status` / `chunk_count` / `error_msg` |
| `corpus_chunks`, `corpus_chunk_embeddings` | extracted text and vectors, linked to the corpus (not a project); chunk ids come from the `chunks` sequence, so an id is unique across project and corpus chunks; own HNSW index |

Separate tables rather than a nullable `project_id` on `files` / `chunks` (the ADR sketch):
project code paths (file lists, metrics, carbon, provenance) cannot pick up corpus rows by
accident and every composite foreign key stays fully enforced.

API (all module-gated: `404` while the module is off):

| Endpoint | Permission |
|---|---|
| `POST /api/v1/corpora`, `GET /api/v1/corpora`, `GET/PATCH/DELETE /api/v1/corpora/{corpus_id}` | `corpora.manage` (tenant admins) |
| `POST/GET /api/v1/corpora/{corpus_id}/files`, `DELETE /api/v1/corpora/{corpus_id}/files/{corpus_file_id}` | `corpora.manage` |
| `GET /api/v1/projects/{id}/corpora` | `projects.read`: callers who may enable see every corpus with `enabled`; others only the enabled ones (no licence notes) |
| `PUT/DELETE /api/v1/projects/{id}/corpora/{corpus_id}` | `corpora.enable_for_project` (tenant admins, project managers); idempotent |

Writes are audited (`corpora.manage` with `details.op`, `corpora.enable_for_project`). Uploads
follow the project upload checks (sanitized name, `MAX_UPLOAD_SIZE_MB`, magic bytes) with their
own allow-list `CORPUS_UPLOAD_EXTENSIONS` (default `.pdf`), then are ingested in the background by
`backend/pipeline/corpus_ingestion.py` (same connectors and embedder as project files, no project
hooks). Deleting a document or a corpus cascades its chunks, vectors and enablements and removes
the stored files.

Retrieval: `vector_search` and the grounded fallback (`backend/rag/tooling.py`
`search_project_chunks`) also search the corpora enabled for the request's project whose licence
has not expired, when the module is on. Corpus ids are derived server-side from
`project_corpora` in the tenant transaction; the model cannot choose them. Project and corpus
hits are merged by distance (top `AGENT_RETRIEVAL_TOP_K`). A corpus hit carries
`corpus` = `{corpus_id, corpus_name, licence_name, licensor, licence_expires_at, document}` and a
`cite_as` label; the agent prompt (`agent-v2`) and the fallback prompt (`grounded-fallback-v2`)
ask the model to cite the corpus and licence. Chat `sources` entries of type `corpus_chunk`
carry the same `corpus` object, and provenance bundles add a `corpus` entry to each corpus source.

UI: Administration > Licensed corpora (tenant admins, shown when the module is on) creates and
deletes corpora and their documents; the project **Norms** tab lists the corpora and lets users
with `corpora.enable_for_project` switch them on or off; chat sources from a corpus are labelled
`NORM - <corpus> (licensed corpus; licence: ...)`.

Limitations: stored chat citations are not purged when a corpus is deleted or expires (they hold
ids and licence metadata, not corpus text; the bundle then reports the chunk as unavailable); no
per-tenant LLM provider override for licensed content yet; eval datasets never include corpora.

## Emission-factor library

Module `carbon`, migration `core/0018_emission_factors`. **The product ships no emission factor**
(no values in code, no seed data). Each tenant imports the datasets it is licensed to use; until it
does, every carbon row says "no factor" and is left out of the totals. There is no fallback value.

### How carbon is computed

1. The IFC connector only extracts quantities per element: primary material (first IFC material),
   volume, area, length (`Length` quantities), mass (`IfcQuantityWeight`) and the material's
   `MassDensity` when the model declares them.
2. The `on_chunks_persisted` hook stores one `carbon_reports` row per element with these
   quantities, then computes it (same transaction). Because the quantities are stored, carbon can be
   recalculated after an import without re-parsing the model.
3. Factor selection (`backend/modules/carbon/calculation.py`):
   - candidates: A1-A3 factors (`lifecycle_modules = 'A1-A3'`) of datasets that are `active`, valid
     on the calculation date (`valid_from` / `valid_until`, inclusive) and whose
     `commercial_use_allowed` is true;
   - name match, case- and whitespace-insensitive, on `material_key` or an alias: an exact match
     beats a partial one (the key found as whole words in the material name, e.g. `concrete` in
     `Concrete C30/37`, longest key first);
   - the element's quantity must convert to the factor's declared unit: `m3`, `m2`, `m` from the
     model; `piece` = 1 per element; `kg` / `t` from the model's mass, else volume x density (the
     model's density, then the factor's `density_kg_m3`);
   - hierarchy among the remaining candidates: `epd_specific` > `generic` > `default`, then the
     longest matched name, the lowest dataset id, the lowest factor id (deterministic).
4. Each row records `status` (`matched`, `no_factor`, `no_quantity`, `pending`), the factor id,
   dataset name + version, licence, tier, declared unit, quantity in that unit, the unit conversion
   used and a note. Module D (`module_d_kgco2e_per_unit`) is stored apart and never added to the
   A1-A3 total.

`GET /projects/{id}/carbon` returns the rows, `total_kgco2e` (matched rows only),
`total_module_d_kgco2e`, `matched_count` / `unmatched_count`, `unmatched_materials`,
`datasets_used` and a disclaimer naming the datasets and licences actually used. The dashboard
shows the source dataset and tier of each row, a "no factor" state, and the CSV export carries the
same provenance columns. Deleting a dataset resets the rows computed with it to `pending`; other
changes (status, licence, validity, new factors) apply at the next recalculation.

### API, CLI

| Endpoint | Permission |
|---|---|
| `POST/GET /api/v1/emission-factors/datasets`, `GET/PATCH/DELETE /api/v1/emission-factors/datasets/{dataset_id}` | `carbon.manage_factors` (tenant admins) |
| `POST /api/v1/emission-factors/datasets/{dataset_id}/import?replace=false` (multipart `uploaded_file`, `.csv`) | `carbon.manage_factors` |
| `GET /api/v1/emission-factors/datasets/{dataset_id}/factors` (keyset pages, `limit` / `cursor`) | `carbon.manage_factors` |
| `POST /api/v1/emission-factors/recalculate` (every project of the tenant) | `carbon.manage_factors` |
| `POST /api/v1/projects/{id}/carbon/recalculate` | `carbon.recompute` (project managers, inspectors, tenant admins) |

A dataset needs `name`, `dataset_version` (unique together per tenant), `licence_name` and an
explicit `commercial_use_allowed`; optional `publisher`, `licence_uri`, `source_uri`,
`valid_from`, `valid_until`, `notes`, `status` (`draft`, `active`, `retired`). Writes are
audited as `carbon.manage_factors` (`details.op`: create, update, delete, import, recalculate);
project recalculations as `carbon.recompute`. The admin UI has an **Emission factors** section
(Administration, shown while the carbon module is on).

```bash
python -m backend.emission_factors datasets acme
python -m backend.emission_factors import acme factors.csv --name "<dataset>" --version <v> \
    --licence "<licence>" --commercial-use [--publisher ... --source-uri ... --valid-until 2027-12-31] [--recalculate]
python -m backend.emission_factors import acme more.csv --dataset-id 3 --replace
python -m backend.emission_factors recalculate acme [--project 42]
```

### CSV format

UTF-8 (BOM accepted), comma or semicolon separated, one header row, `.` as decimal separator.
The whole file is validated first and imported in one transaction: any error (every problem is
reported with its line, up to 50) imports nothing. Limits: `EMISSION_FACTOR_CSV_MAX_MB` (10) and
`EMISSION_FACTOR_CSV_MAX_ROWS` (50 000). Unknown columns are refused.

| Column | Required | Content |
|---|---|---|
| `material_key` | yes | material name matched against IFC material names |
| `declared_unit` | yes | `kg`, `t`, `m3`, `m2`, `m` or `piece` |
| `kgco2e_per_unit` | yes | kgCO2e per declared unit for `lifecycle_modules` (finite number) |
| `data_quality_tier` | yes | `epd_specific`, `generic` or `default` |
| `lifecycle_modules` | no | default `A1-A3`; only A1-A3 factors are used today |
| `module_d_kgco2e_per_unit` | no | module D per declared unit, reported apart |
| `density_kg_m3` | no | > 0, converts a volume to a mass for `kg` / `t` factors |
| `category` | no | free text |
| `aliases` | no | other material names, separated by `\|` |
| `epd_reference` | no | EPD registration number or reference |
| `source_uri` | no | http(s) link to the source record |

`material_key` + `declared_unit` + `lifecycle_modules` is unique per dataset (case-insensitive):
re-importing the same keys answers 409 unless `replace=true`.

### Sources to evaluate

None of these is bundled or endorsed, and their terms have **not** been checked here: verify each
licence (commercial use, use inside software, redistribution, attribution, version validity)
before importing, and record what it allows in `licence_name` / `licence_uri` /
`commercial_use_allowed`.

- National databases: ÖKOBAUDAT (Germany), INIES (France), Base Carbone / Base Empreinte (ADEME,
  France), and equivalents of the country of the project.
- EPD registries (programme operators) for product-specific `epd_specific` factors.
- EC3 (Building Transparency).
- Commercial databases such as ecoinvent or IC+, only under the client's own licence.

Limitations: one material per element (the first IFC material), no multi-layer split; all
usable factors of a tenant are loaded in memory per recalculation; no automatic recalculation
when a dataset's status, licence or validity changes.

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
