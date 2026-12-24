# Security

This page summarises the threat model, the controls in place and what is planned. Authentication
(OIDC / JWT validation) is described in [authentication.md](authentication.md); tenancy and RBAC
in [ADR 0001](adr/0001-multi-tenancy-and-data-isolation.md) and
[ADR 0002](adr/0002-role-based-access-control.md). To report a vulnerability, see
[SECURITY.md](../SECURITY.md).

## Threat model (summary)

**Assets.** Confidential inspection reports and BIM models uploaded by customers, the chunks and
embeddings derived from them, chat histories, LLM provider API keys, database credentials.

**Actors.**

| Actor | Can reach | Main concerns |
|-------|-----------|---------------|
| Anonymous internet client | `/health`, `/.well-known/jwks.json`, the SPA, the pre-login `/api/v1/auth/*` routes, any other `/api/v1` route (401 without a token) | With OIDC only, credential stuffing is the IdP's concern. With local accounts: credential stuffing, password spraying and account enumeration on `/api/v1/auth/login` and the reset flow (see [Local accounts](#local-accounts)); DoS through large bodies or expensive chat calls; probing for stack traces. |
| Authenticated user | Every `/api/v1` route | Uploading malicious files (path traversal, polyglots, oversized files, malware, parser bombs: mitigated by upload validation, malware scanning and sandboxed parsing); burning LLM budget; reading other tenants' data (prevented by tenancy + RLS); acting beyond their role inside their tenant (prevented by RBAC, ADR 0002). |
| Malicious document content | The LLM agent through retrieved chunks | Prompt injection steering agent tools (owned by the tenancy work, ADR 0001). |
| Browser-side attacker (XSS, clickjacking, malicious site) | The SPA and the API from another origin | Token theft from `sessionStorage`, framing, cross-origin calls. |

**Trust boundaries.** Browser ↔ API (bearer JWT over HTTPS), API ↔ identity provider (JWKS over
HTTPS), API ↔ PostgreSQL, API ↔ LLM provider, uploaded files ↔ parsers (pypdfium2/PDFium,
ifcopenshell, Tesseract).

OWASP API Security Top 10 (2023) status:

| Risk | Status |
|------|--------|
| API1 Broken object level authorization | **Across tenants: mitigated** (tenant resolved from the token, PostgreSQL RLS forced on every tenant table, tenant-scoped storage, cross-tenant API test suite; see [Tenant isolation](#tenant-isolation)). **Within a tenant: mitigated** (project roles: users only see projects they are members of, `404` otherwise; `:own` checks on file deletion; per-user chat threads; see [Role-based access control](#role-based-access-control)). Project membership is enforced in the API layer, not yet by RLS (ADR 0002 "Optional hardening"). |
| API2 Broken authentication | OIDC JWT validation (signature, `iss`, `aud`, `exp`); exact issuer allow-list when local accounts issue their own tokens (per-issuer keys and algorithms); local accounts: argon2id, lockout, rate limits, generic errors, rotating refresh tokens with reuse detection, server-side session revocation; startup guard refuses `AUTH_ENABLED=false` in staging/prod. TOTP MFA for local accounts (secrets encrypted at rest, replay-proof, attempt- and rate-limited second step, optional per-tenant requirement); WebAuthn passkeys as an additional, origin-bound second factor. |
| API1 Broken object level authorization | **Across tenants: mitigated** (tenant resolved from the token, PostgreSQL RLS forced on every tenant table, tenant-scoped storage, cross-tenant API test suite; see [Tenant isolation](#tenant-isolation)). **Within a tenant: mitigated** (project roles: users only see projects they are members of, `404` otherwise; `:own` checks on file deletion; per-user chat threads; see [Role-based access control](#role-based-access-control)). Project membership is enforced in the API layer and, as defence in depth, by RESTRICTIVE RLS policies on every project table (`core/0015`). |
| API2 Broken authentication | OIDC JWT validation (signature, `iss`, `aud`, `exp`); exact issuer allow-list when local accounts issue their own tokens (per-issuer keys and algorithms); local accounts: argon2id, lockout, rate limits, generic errors, rotating refresh tokens with reuse detection, server-side session revocation; startup guard refuses `AUTH_ENABLED=false` in staging/prod. TOTP MFA for local accounts (secrets encrypted at rest, replay-proof, attempt- and rate-limited second step, optional per-tenant requirement); WebAuthn is a follow-up. |
| API3 Broken object property level authorization | Response models are explicit Pydantic schemas; raw token claims are never serialised. |
| API4 Unrestricted resource consumption | Body size caps, upload size cap, chat timeout, input length limits, per-user rate limits on chat and uploads, parsing in a resource-limited child process (CPU, memory, wall clock). List endpoints are not paginated yet. |
| API5 Broken function level authorization | **Mitigated**: every `/api/v1` route declares one permission from the matrix in `backend/core/rbac.py`; a test fails on any unguarded route and a role x endpoint test checks every route for the seven roles; `AUTH_ENFORCEMENT=enforce` is required in staging/prod. Denials and writes are recorded in an append-only audit log. |
| API6 Unrestricted access to sensitive business flows | Chat (LLM cost) and uploads are rate limited. |
| API7 SSRF | No user-controlled URLs: Geoportail and OIDC endpoints come from settings. |
| API8 Security misconfiguration | Security headers, strict CORS, API docs off in prod, generic errors, startup guard, no `Server` header. |
| API9 Improper inventory management | Single versioned prefix `/api/v1`; docs disabled in prod. |
| API10 Unsafe consumption of APIs | Geoportail responses are parsed defensively; LLM output is rendered as text by React (no HTML injection). LLM answers pass the deterministic answer policy: citations of chunks not retrieved in the turn are stripped, numbers found in no cited source are flagged, and the assistant abstains when no project source supports an answer; the status is shown to the user and kept in provenance (AI Act transparency, see [architecture.md](architecture.md#answer-policy)). |

## What is in place

### Startup guard (`backend/core/startup_checks.py`)

`ENVIRONMENT` is `dev` (default), `test`, `staging` or `prod`. In `staging` and `prod` the backend
refuses to start when:

- `AUTH_ENABLED` is false;
- the `DATABASE_URL` password is a known default (`building`, `postgres`, `password`, ...) or shorter
  than 12 characters;
- `CORS_ORIGINS` contains `*` or a localhost origin;
- `OIDC_ISSUER_URL` is not `https`;
- with `LOCAL_AUTH_ENABLED`: no signing key file/secret (ephemeral key), `LOCAL_AUTH_ISSUER` not
  `https`, `LOCAL_AUTH_REFRESH_COOKIE_SECURE=false`, access tokens longer than 15 minutes, a
  minimum password length under 12, neither lockout nor rate limits, or no MFA encryption key
  (`LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE`). An unreadable or unsupported signing key, or a malformed
  MFA key, stops startup in every environment. `LOCAL_AUTH_NOTIFIER` must be
  `smtp` (with `SMTP_TLS` `starttls` or `ssl`) or `none`: `console` would write one-time links to
  the server output. `none` and a disabled periodic purge (`AUTH_PURGE_INTERVAL_SECONDS=0`) are
  warnings.
- `API_INSTANCES` is above 1 while rate limits use the per-process `memory` store (see
  [Bucket store](#bucket-store-rate_limit_store)).
- `UPLOAD_SCAN_ON_ERROR=accept` with a malware scanner configured (uploads would be stored unscanned
  while it is down). `UPLOAD_SCAN=none` and `PARSER_SANDBOX_ENABLED=false` are warnings.

In `dev`/`test` the same problems are logged as warnings. A missing `HSTS_ENABLED` is only a warning
in prod (the TLS proxy may already send the header). The error message names the setting, never
the secret value.

### HTTP security middleware (`backend/api/middleware.py`)

Every API response carries:

| Header | Value |
|--------|-------|
| `Content-Security-Policy` | `default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'` (a relaxed policy for `/docs` and `/redoc`, which load Swagger UI / ReDoc from jsDelivr) |
| `X-Content-Type-Options` | `nosniff` |
| `X-Frame-Options` | `DENY` |
| `Referrer-Policy` | `no-referrer` |
| `Cross-Origin-Opener-Policy` | `same-origin` |
| `Permissions-Policy` | camera, microphone, geolocation, payment, usb disabled |
| `Cache-Control` | `no-store` on `/api/*` |
| `Strict-Transport-Security` | when `HSTS_ENABLED=true` (`HSTS_MAX_AGE_SECONDS`, `HSTS_INCLUDE_SUBDOMAINS`) |
| `X-Request-ID` | echoed when the client sends a safe value (8-64 of `[A-Za-z0-9._-]`), generated otherwise |

The same middleware:

- **caps request bodies**: `MAX_REQUEST_BODY_BYTES` (1 MiB) for JSON, `MAX_UPLOAD_SIZE_MB` (+64 KiB
  multipart overhead) for `POST /api/v1/projects/{id}/files`. A larger `Content-Length` is refused
  with `413` before the route runs; chunked bodies are counted while streaming.
- **hides internal errors**: an unhandled exception returns
  `500 {"detail": "Internal server error.", "request_id": "..."}`; the stack trace is logged
  server-side with the same request id. No SQL, paths or exception text reach the client.

### CORS

Settings-driven (`CORS_ORIGINS`, `CORS_ALLOW_METHODS`, `CORS_ALLOW_HEADERS`,
`CORS_EXPOSE_HEADERS`, `CORS_MAX_AGE_SECONDS`). The SPA authenticates with an `Authorization`
header, not cookies, so `CORS_ALLOW_CREDENTIALS` defaults to `false`; `*` combined with credentials
is rejected at settings load in every environment. Only `GET, POST, PATCH, DELETE, OPTIONS` and the
`Authorization, Content-Type, X-Request-ID, X-Tenant, X-Requested-With` headers are allowed;
`Content-Disposition, X-Request-ID, Retry-After, X-Next-Cursor, Link` are exposed to the SPA.
Exception, with `LOCAL_AUTH_ENABLED` only: `/api/v1/auth/*` allows credentials (the HttpOnly
refresh cookie) for the same explicit origins (`ScopedCORSMiddleware`); `*` is then refused.

### Uploads (`backend/core/storage.py`, `backend/api/routes/files.py`)

- **Extension allow-list** `ALLOWED_UPLOAD_EXTENSIONS` (default `.pdf,.ifc`), else `415`.
- **Content sniffing**: `.pdf` must contain `%PDF-` in its first 1 KiB, `.ifc` must start with
  `ISO-10303-21`; a mismatch (renamed executable, HTML polyglot, PDF renamed `.ifc`) is `415`.
  Empty files are `400`.
- **Size cap** `MAX_UPLOAD_SIZE_MB` enforced twice: by the middleware on the raw body, and while
  copying the file (`413`).
- **Streaming**: the file is copied in `UPLOAD_CHUNK_SIZE_BYTES` chunks to a temporary
  `.upload-<uuid>.part` file in the project directory, then atomically renamed once its database
  row exists; it is never held in memory, and nothing is left on disk after a rejection.
- **Filename sanitisation**: only the last path segment is kept (`/` and `\` separators), control
  characters are removed, characters outside letters/digits/`._-() ` become `_`, leading dots are
  stripped (no hidden files, no `..`), length is capped (`MAX_FILENAME_LENGTH`). The stored name
  is `<file id>_<name>`, so two uploads never collide and nothing is overwritten (the final
  rename refuses an existing target).
- **Path confinement**: see [Tenant isolation](#tenant-isolation).
- **Malware scan** before the file is accepted for ingestion: see [Malware scanning](#malware-scanning-of-uploads-backendcoremalware_scanpy).
- **Parsing** of the stored file runs in a resource-limited child process: see
  [Sandboxed parsing](#sandboxed-parsing-backendpipelinesandboxpy).

### Malware scanning of uploads (`backend/core/malware_scan.py`)

After the name, size and magic-byte checks, and before any database row exists, the staged file is
scanned by the backend selected with `UPLOAD_SCAN`:

| Value | Scanner |
|-------|---------|
| `none` (default) | No scan (audited as `scan: not_scanned`); a startup warning in staging/prod. |
| `clamav` | clamd over TCP (`CLAMAV_HOST`, `CLAMAV_PORT`, `CLAMAV_TIMEOUT_SECONDS`): the file is streamed with the `INSTREAM` command over a plain socket (no client library). |

- **Infected**: `422 {"detail": "File rejected: the malware scanner flagged it."}`, the staged file is
  deleted, and a `files.upload` audit event with outcome `denied` records the file name, SHA-256,
  scanner and signature (the signature is not sent to the client). A warning is logged.
- **Clean**: the upload proceeds; its `files.upload` audit event carries `scan: clean`.
- **Scanner cannot decide** (unreachable, timeout, a clamd `ERROR` reply such as a stream over its
  `StreamMaxLength`, an unexpected answer): `UPLOAD_SCAN_ON_ERROR` decides. `auto` (default) fails
  **closed** in staging/prod and open in dev/test; `reject` always fails closed; `accept` stores the
  file unscanned (audited as `scan: unscanned`, logged). Failing closed answers `503` and audits a
  `denied` event with `reason: scanner_unavailable`. `accept` with a scanner configured refuses to
  start in staging/prod.
- The API pings the scanner at startup and logs whether it answers; an unreachable scanner never
  stops startup.
- **Sizing**: clamd's `StreamMaxLength` (and `MaxFileSize`) must exceed `MAX_UPLOAD_SIZE_MB`,
  otherwise large files cannot be scanned (and are refused when failing closed).

Local ClamAV: `docker compose --profile clamav up -d clamav` (image `clamav/clamav-debian`,
multi-arch; port bound to `127.0.0.1:${CLAMAV_PORT:-3310}`; signatures in the `clamav-db` volume,
downloaded on first start, then kept up to date by freshclam). `CLAMAV_STREAM_MAX_LENGTH`
(default `110M`) sets the clamd limits. Then `UPLOAD_SCAN=clamav`; the backend container reaches it
as `clamav:3310` (compose sets `CLAMAV_HOST`), a backend on the host with `CLAMAV_HOST=localhost`.

To add a scanner (e.g. an ICAP gateway), implement `MalwareScanner.scan` and return it from
`get_scanner`.

Tests: `tests/unit/test_malware_scan.py` (protocol against a fake clamd in `tests/fake_clamd.py`:
chunked streaming, verdicts, unreachable / hanging / garbage / closing scanner, size-limit error,
ping, fail-closed policy per environment, settings validation),
`tests/integration/test_upload_scan_api.py` (clean upload, infected upload refused with `422`,
nothing stored, `denied` audit event with signature; magic bytes checked before the scan; scanner
down: `503` or accepted unscanned depending on the policy; EICAR against a real clamd when
`TEST_CLAMAV_HOST` is set), `tests/unit/test_startup_checks.py`.

### Sandboxed parsing (`backend/pipeline/sandbox.py`)

pypdfium2 (PDFium), ifcopenshell and Tesseract parse attacker-controlled files. With
`PARSER_SANDBOX_ENABLED=true` (default) every file connector (`PDFConnector`, `IFCConnector`) runs
in a child process (`python -m backend.pipeline.sandbox`) instead of a thread of the API worker:

| Limit | Setting | Default | Effect when exceeded |
|-------|---------|---------|----------------------|
| CPU time (`RLIMIT_CPU`) | `PARSER_SANDBOX_CPU_SECONDS` | 600 | SIGXCPU, then SIGKILL 5 s later |
| Address space (`RLIMIT_AS`) | `PARSER_SANDBOX_MEMORY_MB` | 3072 (0: none) | `MemoryError` in the parser (Linux; macOS does not enforce it) |
| Written file size (`RLIMIT_FSIZE`) | `PARSER_SANDBOX_MAX_FILE_WRITE_MB` | 512 | SIGXFSZ (OCR temporary images) |
| Wall clock | `PIPELINE_TIMEOUT_SECONDS` | 60 | the process group (Tesseract included) is killed |
| Result size | `PARSER_SANDBOX_MAX_OUTPUT_MB` | 256 | the child is killed |

Core dumps are disabled. A failure of any kind (crash, limit, timeout, malformed result) marks the
file `failed` with a generic pipeline error (`Parser CPU time limit exceeded.`, `Parser process
crashed.`, ...) and never affects the API process; the child's stderr tail is logged server-side.

- **Result channel**: the child sends its `ExtractionResult` as JSON on a dedicated file
  descriptor (library output goes to stderr), and the parent validates every field. Never pickle:
  a parser exploited in the child must not be able to execute code in the API by crafting its
  answer. The source type comes from the parent, not from the child.
- **Environment**: the child receives an allow-list (`PATH`, `HOME`, locale, `TESSDATA_PREFIX`),
  neutral settings, and the parsing settings (`OCR_*`, `CHUNK_*`) in its job; no database URL, API
  key or other secret from the parent's environment. Its working and temporary directory is a
  private directory removed afterwards.
- **Interface**: connectors are unchanged (`extract` / `validate` / `to_chunks`). The child rebuilds
  the connector as `<module>.<class>(file_path=...)`, so a sandboxed connector class must be
  importable at module level; others fail with a clear error instead of silently running unsandboxed.
- **Limits of this layer**: the child runs as the same (non-root) user with the same filesystem
  and network access; it contains resource exhaustion and parser crashes, not code execution.
  The container hardening below, and an egress policy in production, are the next layers. Each
  ingestion starts a fresh interpreter (about 0.3 s).
- `PARSER_SANDBOX_ENABLED=false` parses in a worker thread of the API (startup warning in
  staging/prod).

Tests: `tests/unit/test_parser_sandbox.py` with the hostile connectors of
`tests/unit/sandbox_connectors.py` (stdout noise, secrets not inherited, settings forwarded, real
PDF parity with in-process parsing, exception, segfault, CPU limit, memory limit on Linux,
wall-clock kill of the process, oversized output, non-importable connector, malformed results);
ingestion tests (`tests/integration/test_orchestrator.py`, `test_modules_api.py`) run the real
PDF and IFC connectors through the sandbox.

### Containers

| Container | User | Hardening (docker-compose.yml) |
|-----------|------|------------------------------|
| `backend` | `app` (uid/gid `APP_UID`/`APP_GID` build args, default 10001) | `read_only: true`; writable: `./data` (uploads), the `hf-cache` volume at `/app/models/huggingface` (`HF_HOME`), a 1 GiB `/tmp` tmpfs (OCR, sandbox work dirs, `XDG_CACHE_HOME`); `cap_drop: [ALL]`; `no-new-privileges`. Code and virtualenv are owned by root (not writable by the app); uvicorn runs from the virtualenv, not `uv run`. |
| `frontend` | `nginx` (uid 101), image `nginxinc/nginx-unprivileged` | Listens on **8080** (no capability needed); `read_only: true` with tmpfs for `/tmp` (pid, temp files) and `/etc/nginx/conf.d` (rendered CSP template); `cap_drop: [ALL]`; `no-new-privileges`. |
| `db`, `redis`, `clamav` | Their images' defaults (PostgreSQL and ClamAV drop to their own users after initialization) | Unchanged. |

**Upgrading an existing checkout**: files written to `./data` by the former root container, and
the `hf-cache` volume, are owned by root. On a Linux host, either build with
`APP_UID=$(id -u) APP_GID=$(id -g)` and `sudo chown -R $(id -u):$(id -g) data`, or chown them to
10001; recreate the cache volume (`docker volume rm <project>_hf-cache`) or chown it from a root
container. Docker Desktop (macOS/Windows) bind mounts need nothing. The frontend container port
changed from 80 to 8080 (`FRONTEND_PORT` on the host is unchanged).

### Tenant isolation

[ADR 0001](adr/0001-multi-tenancy-and-data-isolation.md); details in
[database.md](database.md#tenancy) and [authentication.md](authentication.md#tenants).

- **Tenant from the token**: issuer + tenant claim mapped in `tenant_identities`; `X-Tenant` can
  only choose among tenants the token asserts; unknown or suspended tenant → `403`. Dev mode is
  refused outside `ENVIRONMENT=dev`/`test`.
- **Database**: every tenant-owned table has `FORCE ROW LEVEL SECURITY` with a `USING` + `WITH
  CHECK` policy on `app.tenant_id`, set transaction-locally by `tenant_tx`. Without a tenant,
  queries return nothing and writes fail. The runtime role is `NOSUPERUSER NOBYPASSRLS`, owns no
  table and cannot write the tenant registry (startup guard). Composite foreign keys keep children
  attached to a parent of the same tenant.
- **Tenant registry** (`core/0015`): the runtime role sees only its transaction's row of
  `tenants` and has no privilege on `tenant_identities`; resolving a token's tenant goes through
  `SECURITY DEFINER` lookups (`tenant_lookup_by_identity` / `_ids` / `_slug`, at most 64 values
  per call), so a compromised query path cannot list the customers.
- **Project membership** (`core/0015`): RESTRICTIVE `project_access` policies on `projects` and
  every table carrying `project_id`; rows are visible to project members, tenant admins and
  auditors, and to units of work that declare a reason (`TenantContext.all_projects`: ingestion,
  relocation, eval; never implicit). A route that forgot its RBAC check still gets nothing.
- **Break-glass** (`core/0015`): `bi_ops` is `NOLOGIN NOBYPASSRLS`; operators `SET ROLE bi_ops`
  from their own login role and open a time-boxed window with a reason
  (`ops_break_glass_begin`), recorded in the append-only `ops_access_log` and the server log;
  runbook in [database.md](database.md#break-glass-access). The runtime role must not be a
  member of `bi_ops` (startup guard).
- **Agent tools** are built per request with the server-side `TenantContext` and project id and run
  in read-only tenant transactions: a prompt-injected question cannot reach another tenant even if
  it names its project id.
- **Files**: `<STORAGE_ROOT>/tenants/<tenant uuid>/projects/<project id>/files/<file id>_<name>`.
  Keys are validated (tenant prefix, no `.`/`..`/empty segments, no backslash or NUL), resolved
  (symlinks included) and must stay inside the tenant's directory; tenant ids must be UUIDs and
  project ids numeric. A `CHECK` constraint binds `files.storage_key` to the row's tenant and project.
- **Licensed corpora** ([modules.md](modules.md#licensed-corpora), ticket #85): tenant-owned
  tables (`corpora`, `project_corpora`, `corpus_files`, `corpus_chunks`,
  `corpus_chunk_embeddings`) with forced RLS and composite foreign keys; documents stored under
  `tenants/<tenant uuid>/corpora/<corpus id>/files/` (`CHECK` on the key). Retrieval searches only
  the corpora enabled for the request's project (computed server-side from `project_corpora`
  inside the tenant transaction, never from the model) whose licence has not expired; disabled
  module → no corpus retrieval. Citations carry the corpus name and licence, never the licence
  notes. Chat `sources` store chunk ids and citations, not corpus text. Canary test:
  `tests/integration/test_corpora.py`.
- **Tests**: `tests/integration/test_row_level_security.py` (catalog: every table except the
  shared allow-list has forced RLS with exactly the tenant, break-glass and, for project tables,
  membership policies; fail-closed; cross-tenant INSERT/UPDATE rejected; project rows per user
  kind; background ingestion; registry lookups; break-glass windows), `tests/integration/test_tenant_isolation_api.py` (every project route enumerated
  from `app.routes`, called by tenant A with tenant B's ids → `404`, a canary string never
  appears, B's data intact; agent tools and the grounded fallback with B's project id),
  `tests/integration/test_tenant_isolation_routes.py` (ticket #178: **every** `/api/v1` route
  must declare an isolation case in `ISOLATION_CASES`, else the test fails; tenant A's admin,
  with an OIDC and with a local-account token, calls each route with B's projects, files,
  users, invitations and role mappings (`404`), with `X-Tenant: tenant-b` (`403`), and A's
  lists show only A; afterwards a digest of every tenant-owned row of B, B's registry row and
  B's stored files is unchanged; catalog check that every table with a `tenant_id` column
  except the shared `tenant_identities` registry has RLS enabled, forced and a policy),
  `tests/integration/test_tenant_resolution.py`, `tests/integration/test_vector_search_recall.py`.
  CI runs the isolation tests as their own step, with `REQUIRE_TEST_DATABASE=1` so database
  tests fail instead of being skipped when PostgreSQL is missing.

### Role-based access control

[ADR 0002](adr/0002-role-based-access-control.md); roles, IdP mappings and the bootstrap of the
first admin in [authentication.md](authentication.md#roles-and-permissions).

- **Matrix as code**: `backend/core/rbac.py` (tenant roles `tenant_admin`, `auditor`, `member`;
  project roles `project_manager`, `inspector`, `reviewer`, `viewer`; `<module>.<action>`
  permissions, `:own` grants). The same matrix drives enforcement, the agent tool filter,
  `GET /api/v1/me/access` and the tests.
- **Enforcement** (`backend/api/authorization.py`): each route depends on exactly one of
  `require_identity` (`/me` only), `require_tenant_member`, `require_permission(...)`,
  `require_project_permission(...)`. `404` when the project is missing or not visible to the
  caller (no existence leak), `403` when visible but not permitted, `403` for a disabled member.
  `AUTH_ENFORCEMENT`: `enforce` (default; required in staging/prod by the startup guard), `log`
  (denials logged and audited but allowed: rollout aid), `off` (no permission checks; tenant
  isolation unaffected).
- **Agent tools** are filtered by the caller's permissions (`chat.ask`, `carbon.read`).
- **Separation of duties**: `verification.approve` / `verification.reject` come only from the
  `reviewer` project role (never from `tenant_admin`), and `ProjectAccess.require_sign_off`
  refuses sign-off on work the reviewer authored, in every enforcement mode. The verification
  module must call it.
- **Last admin guard**: demoting, disabling or removing the last active tenant admin answers `409`.
- **Audit log** (`audit_events`, migration `core/0007`): writes (projects, files, members, roles,
  role mappings, chat clear/export, answer provenance bundles) in the same transaction as the write, and every denial.
  Append-only: the runtime role has `INSERT`/`SELECT` only (checked at startup) and a trigger
  refuses `UPDATE`/`DELETE`/`TRUNCATE` for every role. Read with
  `GET /api/v1/admin/audit-events` (`audit.read`: tenant admins, auditors).
- **Audit retention** (migration `core/0016`): per-tenant retention in days
  (`AUDIT_RETENTION_DEFAULT_DAYS`, a tenant admin may choose within
  `AUDIT_RETENTION_MIN_DAYS`..`AUDIT_RETENTION_MAX_DAYS` through
  `GET`/`PUT /api/v1/admin/audit-retention`, audited). The purge
  (`AUDIT_PURGE_INTERVAL_SECONDS` in the API under an advisory lock, or
  `python -m backend.audit_maintenance purge`) calls the `SECURITY DEFINER` function
  `audit_events_purge`: the database picks the cutoff from the tenant's setting (never under 7
  days, whatever the caller passes), deletes only the transaction tenant's events and appends an
  `audit.purge` event with the count. The trigger lets only this function delete; the runtime role
  still has no `DELETE` privilege, so a compromised API can at worst apply the retention early by
  lowering it to the minimum, which is itself audited.
- **Audit export**: `GET /api/v1/admin/audit-events/export?format=csv|jsonl` (`audit.read`), with
  `since` (inclusive), `until` (exclusive), repeatable `action` and `outcome` filters. Streamed
  oldest first in short keyset-paged read-only transactions, frozen at the newest event existing
  when it starts, `Cache-Control: no-store`. Recorded twice as `audit.export`: at the start
  (filters, `X-Export-Id` header value) and at the end with the row count and the SHA-256 of the
  exported bytes (or `interrupted`), so a file can be checked against the log. CSV cells starting
  with `=`, `+`, `-`, `@`, tab or CR are prefixed with `'` (spreadsheet formula injection).
- **Tests**: `tests/unit/test_rbac.py` (matrix snapshot of the ADR table, invariants, sign-off),
  `tests/integration/test_rbac_api.py` (no unguarded route, role x endpoint matrix, membership
  filtering, per-user chat, admin API, audit), `tests/integration/test_rbac_auth_context.py`
  (IdP mappings, dev roles, disabled members, enforcement modes, CLI bootstrap),
  `tests/integration/test_audit_retention.py` (purge scope, 7-day floor, append-only kept, job
  lock and CLI, retention API bounds and permissions, export filters, hash and CSV injection,
  tenant isolation).

### Local accounts

Details and API contract: [authentication.md](authentication.md#local-accounts).

- **Passwords**: argon2id (RFC 9106 parameters, rehash on change), 12-128 characters, common
  passwords and the email refused, optional breached-password check (k-anonymity). The runtime
  database role cannot read the credential tables: one user's hash at a time through
  `SECURITY DEFINER` functions (startup-checked grants).
- **Login**: one generic `401` for every failure, one argon2 verification even for unknown emails
  and locked accounts, lockout after 5 consecutive failures (15 min), rate limits per IP and per
  IP + email. Password-reset requests always answer `202` and deliver the link in a background task.
- **Tokens**: access JWTs signed by the backend (Ed25519 or RSA, `kid` + JWKS, rotation with a
  verification-key list), `typ: at+jwt`, 10 minutes; exact issuer and algorithm allow-lists per
  issuer, so OIDC and local tokens cannot be confused. Refresh tokens are opaque, hashed at rest,
  rotate on every use; reuse revokes the session. Each request with a local token checks that its
  session is open, so logout, reuse, password change/reset and disabled users take effect at once.
- **Cookie and CSRF**: refresh cookie `HttpOnly; Secure; SameSite=Strict; Path=/api/v1/auth`;
  `POST /api/v1/auth/*` require `X-Requested-With` and refuse foreign `Origin`s and
  `Sec-Fetch-Site: cross-site`. SPA and API must be same-site in production.
- **One-time tokens** (invitations, resets): 256-bit, SHA-256 at rest, single use, expiring,
  delivered in URL fragments; invitations are tenant-owned under RLS and can only be created by
  tenant admins (`tenant.manage_users`). Tenant membership of local users comes only from accepted
  invitations, is re-checked on every request and never provisioned just in time.
- **Sessions**: users list and revoke their sessions (user menu → Sessions); tenant admins list and
  revoke a member's (audited). Revocation is immediate (refresh refused, access tokens fail the
  `sid` check). Sessions store a cleaned User-Agent and a truncated IP prefix (/24, /48), never the
  full address.
- **Housekeeping**: `python -m backend.auth_maintenance purge` or `AUTH_PURGE_INTERVAL_SECONDS`
  delete dead sessions, used reset tokens and finished invitations after
  `AUTH_PURGE_RETENTION_DAYS`; an advisory lock serializes replicas. Failed emails are retried
  with backoff from an encrypted queue whose rows expire with their links
  ([email retry queue](authentication.md#email-retry-queue)).
- **Email**: `LOCAL_AUTH_NOTIFIER=smtp` sends links over STARTTLS or implicit TLS with certificate
  verification, from a background task; failures are logged without links or tokens and never
  reach the client.
- **MFA (TOTP, RFC 6238)**: enrolment needs the current password and a valid code before the
  factor is active. Secrets are AES-256-GCM encrypted with a key from settings (user id as
  associated data, key id for rotation) in a table the runtime role cannot read; recovery codes
  (~78 bits, single use) are stored as SHA-256. A login of an MFA account issues no token until
  the second step: a short-lived (5 min), single-use challenge with at most 5 attempts, a per-account
  rate limit, the shared lockout counter (a correct password does not reset it), and each time
  step accepted once (replay). Disabling needs password + code; a tenant admin can reset a
  member's factor (audited, sessions revoked) but not that of a user who belongs to other tenants
  (operator CLI). A tenant can require MFA: sessions without a second factor get `403
  mfa_required` on its routes. Sessions carry `amr` (`pwd`, `otp`, `mfa`) from login through refresh.
- **Audit**: `auth.*` events and invitation changes in `audit_events`, without secrets (tested).
- **Tests**: `tests/unit/test_passwords.py`, `tests/unit/test_local_tokens.py` (claims, header and
  algorithm confusion, wrong issuer/audience/expiry, key rotation and JWKS, both issuers side by
  side, settings and startup checks), `tests/integration/test_local_auth_api.py` (invitation,
  login, lockout, generic errors, refresh rotation and reuse, logout, password change and reset,
  CSRF, CORS scope, rate limits, cross-tenant isolation, audit without secrets, CLI bootstrap),
  `tests/integration/test_row_level_security.py` (credential tables unreadable by the runtime role),
  `tests/integration/test_auth_sessions_api.py` (session listing, metadata, revocation, admin
  revocation across tenants, purge and its lock), `tests/unit/test_notifier.py` (templates, SMTP
  against a stub server with STARTTLS/TLS/AUTH, certificate verification, failures without secrets,
  startup guard),
  `tests/unit/test_mfa.py` (RFC 6238 vectors, drift window, encryption binding and rotation,
  recovery codes), `tests/integration/test_local_mfa_api.py` (enrolment, two-step login, replay,
  challenge expiry and attempts, lockout, rate limit, recovery codes, disable, tenant policy,
  admin reset scope, secrets at rest and in the audit log, CLI).

### Rate limiting (`backend/core/rate_limit.py`, `backend/api/dependencies.py`)

Token bucket per scope and key. Project endpoints are limited **after** authentication; the auth
endpoints before it:

| Endpoint | Setting | Default |
|----------|---------|---------|
| `POST /api/v1/projects/{id}/chat` | `RATE_LIMIT_CHAT_PER_MINUTE` | 20 / min |
| `POST /api/v1/projects/{id}/files` | `RATE_LIMIT_UPLOAD_PER_MINUTE` | 30 / min |
| every `POST /api/v1/auth/*` (per client IP, before authentication) | `RATE_LIMIT_AUTH_PER_IP_PER_MINUTE` | 30 / min |
| `POST /api/v1/auth/login`, `/password/reset-request` (per IP + email); `/password/change` (per user) | `RATE_LIMIT_LOGIN_PER_MINUTE` | 5 / min |

The key is the token `sub` when auth is enabled, the client IP otherwise. Excess requests get `429`
with `Retry-After`. `RATE_LIMIT_ENABLED=false` turns it off (the test suite does). Behind a reverse
proxy, run uvicorn with `--proxy-headers` and `FORWARDED_ALLOW_IPS` so the client IP is the real one.

#### Bucket store (`RATE_LIMIT_STORE`)

| Store | Behaviour | Use |
|-------|-----------|-----|
| `memory` (default) | Buckets in the worker process (at most 10 000 keys per scope). With N workers or replicas each limit is effectively N times higher; restarts reset it. | Local development, a single API process |
| `redis` | Buckets in a Redis-compatible server (`REDIS_URL`; Valkey in compose), shared by every process. One Lua script per request reads, refills and decrements the bucket atomically, using the Redis server clock (replica clock skew does not matter). | Any deployment with more than one worker or replica |

Redis keys are `RATE_LIMIT_REDIS_PREFIX` (default `bi:ratelimit:`) followed by a SHA-256 of
`<scope>:<key>`, so no email address, IP or user id is stored in clear. Each key expires once its
bucket would be full again (`burst / rate + 1 s`), so idle clients leave nothing behind. Any
Redis-compatible server works; the compose service runs Valkey (`valkey/valkey`, BSD-3-Clause)
rather than Redis 7.4+ (RSALv2/SSPL). Use a dedicated instance (or database number), with a password (`requirepass` or an ACL user) and TLS
(`rediss://`) when it is not on a private network; the password in `REDIS_URL` is masked in logs.

**When Redis cannot answer** (down, timeout after `RATE_LIMIT_REDIS_TIMEOUT_SECONDS`, script error)
the API never crashes and never surfaces a 500. `RATE_LIMIT_ON_STORE_ERROR` decides:

| Value | Behaviour |
|-------|-----------|
| `auto` (default) | Fail **closed** on the auth endpoints (`auth_ip`, `login`, `mfa_verify`, `mfa_manage`, `password_change`, `password_reset_request` scopes) in staging/prod; fail **open** everywhere else, and on every endpoint in dev/test. |
| `open` | Allow the request; log a warning. Availability first. |
| `closed` | Answer `429` with `Retry-After: RATE_LIMIT_REDIS_RETRY_SECONDS`. |

Rationale: whoever can take Redis down must not gain unlimited password guesses (account lockout
still applies, but per-IP limits protect against spraying across accounts), whereas refusing chat
and uploads to authenticated users during a cache outage would turn it into an API outage. After an
error Redis is skipped for `RATE_LIMIT_REDIS_RETRY_SECONDS` (default 5 s) so a dead server does not
add its timeout to every request, and one warning is logged per window instead of one per request.
At startup the API pings Redis and logs the result; an unreachable Redis does not stop startup.

**Startup rule.** Declare the number of API processes serving traffic (replicas x uvicorn workers)
in `API_INSTANCES` (default 1). In staging/prod, `API_INSTANCES > 1` with `RATE_LIMIT_STORE=memory`
(and rate limiting on) refuses to start; with `API_INSTANCES=1` the memory store is only a warning.
A Redis URL without a password, and `RATE_LIMIT_ON_STORE_ERROR=open` with local accounts, are
warnings. `RATE_LIMIT_STORE=redis` without `REDIS_URL` is a configuration error in every
environment. The guard cannot count replicas itself: keep `API_INSTANCES` in sync with the
orchestrator (or simply always use Redis in production).

Local store: `docker compose --profile redis up -d redis` (Valkey, not started by default; password
`REDIS_PASSWORD`, default `building`, no persistence, port bound to `127.0.0.1`), then
`RATE_LIMIT_STORE=redis` and `REDIS_URL=redis://:building@localhost:6379/0` (or `@redis:6379/0`
from the `backend` container; start it with the same `--profile redis`).

Tests: `tests/unit/test_rate_limit.py` (both stores, Redis via `fakeredis` with Lua, key prefix,
hashing and TTL, shared quota across clients, thread races never exceeding the burst, fail open /
closed, back-off, startup ping), `tests/integration/test_redis_rate_limit.py` (real Redis-compatible server, e.g. the compose Valkey, at
`TEST_REDIS_URL`, skipped when unreachable), `tests/unit/test_startup_checks.py` (startup rule).

### Timeouts and input bounds

- Chat answers are cut at `CHAT_TIMEOUT_SECONDS` (default 180 s) with `504`; the LLM client also has
  `LLM_TIMEOUT_SECONDS` and the agent `AGENT_RECURSION_LIMIT`.
- OIDC discovery/JWKS calls use `OIDC_HTTP_TIMEOUT_SECONDS`, Geoportail calls
  `GEOPORTAIL_TIMEOUT_SECONDS`, ingestion `PIPELINE_TIMEOUT_SECONDS`.
- Chat questions are limited to `CHAT_QUESTION_MAX_CHARS` (4000); project name / description /
  address to 200 / 5000 / 500 characters.
- List endpoints are keyset-paginated with an SQL `LIMIT`: at most `PAGINATION_MAX_LIMIT` rows
  (default 500) per request, `PAGINATION_DEFAULT_LIMIT` (100) when `limit` is omitted; a larger
  `limit` is refused with `422`, a malformed cursor with `400` (README, "Pagination"). Cursors
  carry only the sort key of the last row seen; queries still run under the caller's tenant and
  permissions.

### Logging (`backend/core/log_config.py`)

One root handler, `LOG_FORMAT=text` or `json`. Every line carries the request id. Bearer tokens,
JWTs, `api_key=` / `password=` / `token=` values and database URL passwords are masked, including in
stack traces. The access log (`backend.access`) records method, path (no query string), status and
duration; it does not log user identifiers, bodies or headers.

### Frontend container (`frontend/nginx.conf`)

The image is `nginxinc/nginx-unprivileged` (non-root, port 8080; see [Containers](#containers)).
The nginx config is an envsubst template rendered at container start:

- `Content-Security-Policy`: `default-src 'self'; script-src 'self'` (the Vite build has no inline
  script), `style-src 'self' 'unsafe-inline'` (React/Recharts inline styles),
  `connect-src 'self' $CSP_API_ORIGIN $CSP_OIDC_ORIGIN`, `frame-src 'self' $CSP_OIDC_ORIGIN`
  (silent token renewal), `object-src 'none'`, `frame-ancestors 'none'`.
- `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy:
  strict-origin-when-cross-origin`, `Permissions-Policy`, `Cross-Origin-Opener-Policy`.
- `server_tokens off`, only `GET`/`HEAD`, long cache for hashed `/assets/`, no cache for
  `index.html`. HSTS is left commented: enable it where TLS terminates.

Set `CSP_API_ORIGIN` (defaults to `http://localhost:${API_PORT}`) and, with login enabled,
`CSP_OIDC_ORIGIN` (the identity provider **origin**, e.g. `https://login.microsoftonline.com`) in
`.env` for docker compose.

Downloads that need the bearer token (chat export, answer provenance bundles, cadastre KML) are fetched through the API client
as blobs, never through plain links.

### Third-party licence registry (`licences/registry.yaml`, `backend/licence_check.py`)

Datasets, emission-factor databases, model weights, LLM services and runtime components that
package metadata does not cover are listed in `licences/registry.yaml` with their licence, source
URL, usage and a `commercial_use` flag. `backend/licence_check.py` runs in CI (backend job:
registry + installed Python packages pinned by `backend/uv.lock`; frontend job: npm production
packages of `frontend/package-lock.json`, licences read from the lockfile or `node_modules`) and
fails when:

- an `in-use` registry entry has a forbidden licence or `commercial_use: false`;
- a dependency is blocked (Ultralytics YOLO, AGPL-3.0), whatever its metadata says;
- a dependency declares a forbidden licence: AGPL, SSPL, non-commercial (CC-BY-NC, "Other
  (Non-Commercial)" such as CODEBRIM), research-, academic- or educational-only;
- a dependency declares no licence and has no `overrides` entry.

The forbidden families live in the checker, not in the registry, so a registry edit cannot relax
the policy. A known case is accepted only through an `exception` with a `reason` and a
`review_by` date; once the date passes the check fails again. Current exceptions:
none. PDFs are read with pypdfium2 (Apache-2.0/BSD), the rate-limit store runs Valkey
(BSD-3-Clause) rather than the `redis:7` image (RSALv2/SSPL since 7.4), and no emission factor is
bundled: the carbon module computes embodied carbon only with the emission-factor datasets each
tenant imports under its own licence ([modules.md](modules.md#emission-factor-library)); datasets
whose licence does not allow commercial use are stored but never used.

Run it locally:

```bash
cd backend && uv run python licence_check.py --skip-npm      # registry + Python
cd frontend && npm ci && uv run --no-project --with pyyaml python ../backend/licence_check.py --skip-python
```

**Adding a dataset, model or service.** Before using it, add an entry under `entries`:

```yaml
  - name: RF-DETR Small
    kind: model            # dataset | emission-factors | model | service | runtime
    licence: Apache-2.0    # SPDX id when there is one, otherwise the licence's own name
    source: https://roboflow.com/model-licenses/rf-detr
    usage: Defect detection (vision module).
    commercial_use: true   # read the licence: SaaS, API and derived-weights clauses
    status: in-use         # or rejected, with a `reason`, to record a refused candidate
```

Check each variant (model sizes and dataset mirrors can carry different licences). A new Python or
npm dependency needs no entry unless its metadata has no licence (`overrides`, with a source URL)
or it is forbidden but must be kept for a while (`exceptions`, with a reason and `review_by`).

### Production checklist

1. `ENVIRONMENT=prod`, `AUTH_ENABLED=true` with `OIDC_*` set (and/or `LOCAL_AUTH_ENABLED=true` with
   a mounted `LOCAL_AUTH_SIGNING_KEY_FILE` and an https `LOCAL_AUTH_ISSUER`), `VITE_AUTH_ENABLED=true`,
   `AUTH_ENFORCEMENT=enforce` (the default); bootstrap the first tenant admin with
   `python -m backend.tenants add-member`, an IdP role mapping, or `add-local-user`. With local
   accounts, serve the SPA and the API on the same site (SameSite=Strict refresh cookie), set
   `LOCAL_AUTH_NOTIFIER=smtp` with the `SMTP_*` relay, schedule the purge
   (`AUTH_PURGE_INTERVAL_SECONDS` or a `python -m backend.auth_maintenance purge` cron job), mount
   `LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE` (`openssl rand -base64 32`, kept out of backups of the
   database) and consider `python -m backend.tenants mfa-policy <slug> --required`.
2. Random `POSTGRES_PASSWORD` (12+ characters) in both `POSTGRES_PASSWORD` and `DATABASE_URL`; do
   not publish the database port.
3. `CORS_ORIGINS` = the exact SPA origin(s); `CSP_API_ORIGIN` / `CSP_OIDC_ORIGIN` set.
4. TLS in front of both containers; `HSTS_ENABLED=true` (or HSTS at the proxy).
5. Keep `.env` out of images and version control; rotate LLM keys if exposed.
6. Run `npm audit --omit=dev` and `uvx pip-audit` before each release.
7. Choose the audit retention bounds (`AUDIT_RETENTION_DEFAULT_DAYS`, `_MIN_DAYS`, `_MAX_DAYS`)
   that match your legal obligations, then schedule the purge (`AUDIT_PURGE_INTERVAL_SECONDS`, off
   by default, e.g. `86400` for daily, or `python -m backend.audit_maintenance purge`).
8. More than one API worker or replica: `RATE_LIMIT_STORE=redis`, `REDIS_URL` to a
   Redis-compatible server under a permissive licence (Valkey, or Redis 7.2 and earlier; not a
   Redis 7.4+ image, RSALv2/SSPL) with a password (TLS when not on a private network) and `API_INSTANCES` set to the process count.
8. `UPLOAD_SCAN=clamav` with a clamd whose signatures are updated (freshclam) and whose
   `StreamMaxLength` exceeds `MAX_UPLOAD_SIZE_MB`; keep `UPLOAD_SCAN_ON_ERROR=auto` (fail closed).
9. Keep `PARSER_SANDBOX_ENABLED=true`; size `PARSER_SANDBOX_MEMORY_MB` and
   `PIPELINE_TIMEOUT_SECONDS` for the largest legitimate IFC models. Run the containers as shipped
   (non-root, read-only, no capabilities) and restrict the backend's egress to the database, the
   LLM provider, the IdP, Geoportail and clamd.
8. Grant `bi_ops` only to named operator login roles that log their statements
   (`ALTER ROLE <name> SET log_statement = 'all'`); never give it `LOGIN` or `BYPASSRLS`, never
   grant it to `bi_app` ([break-glass runbook](database.md#break-glass-access)).

## What is planned

| Item | Reference |
|------|-----------|
| Local accounts: passkey-only MFA and username-less passkey sign-in | [authentication.md](authentication.md#limitations-and-follow-ups) |
| Verification module using the sign-off hook | [ADR 0002](adr/0002-role-based-access-control.md) |
| Per-user chat-thread RLS (`chat.read_own`) behind the API check; pgaudit statement logging for `bi_ops` sessions | [ADR 0002](adr/0002-role-based-access-control.md), [database.md](database.md#break-glass-access) |
| Parser sandbox as a privilege boundary: separate unprivileged user or seccomp/no-network namespace for the child (today: resource limits only); signature-age check of clamd at startup | [Sandboxed parsing](#sandboxed-parsing-backendpipelinesandboxpy) |
| Licensed corpora: done (corpora, project enablement, retrieval with licence citations, expiry stops retrieval). Planned: purge of stored chat citations when a corpus is deleted or its licence expires, per-tenant LLM provider override for licensed content, per-tenant bucket / KMS key for corpus files, export of corpus usage for licensors | [ADR 0001](adr/0001-multi-tenancy-and-data-isolation.md#licensed-corpora-85-leak-paths-beyond-the-database), [modules.md](modules.md#licensed-corpora) |
