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
| Anonymous internet client | `/health`, the SPA, any `/api/v1` route (401 without a token) | Credential stuffing is out of scope (the IdP handles login); DoS through large bodies or expensive chat calls; probing for stack traces. |
| Authenticated user | Every `/api/v1` route | Uploading malicious files (path traversal, polyglots, oversized files); burning LLM budget; **reading other projects/tenants** (no tenancy or RBAC yet, see below). |
| Malicious document content | The LLM agent through retrieved chunks | Prompt injection steering agent tools (owned by the tenancy work, ADR 0001). |
| Browser-side attacker (XSS, clickjacking, malicious site) | The SPA and the API from another origin | Token theft from `sessionStorage`, framing, cross-origin calls. |

**Trust boundaries.** Browser ↔ API (bearer JWT over HTTPS), API ↔ identity provider (JWKS over
HTTPS), API ↔ PostgreSQL, API ↔ LLM provider, uploaded files ↔ parsers (PyMuPDF, ifcopenshell,
Tesseract).

OWASP API Security Top 10 (2023) status:

| Risk | Status |
|------|--------|
| API1 Broken object level authorization | **Open.** Any authenticated user can read/delete any project. Planned: tenancy + RLS (ADR 0001), project roles (ADR 0002). |
| API2 Broken authentication | OIDC JWT validation (signature, `iss`, `aud`, `exp`); startup guard refuses `AUTH_ENABLED=false` in staging/prod. |
| API3 Broken object property level authorization | Response models are explicit Pydantic schemas; raw token claims are never serialised. |
| API4 Unrestricted resource consumption | Body size caps, upload size cap, chat timeout, input length limits, per-user rate limits on chat and uploads. List endpoints are not paginated yet. |
| API5 Broken function level authorization | **Open** until RBAC (ADR 0002): every authenticated user can delete projects, files and chat history. |
| API6 Unrestricted access to sensitive business flows | Chat (LLM cost) and uploads are rate limited. |
| API7 SSRF | No user-controlled URLs: Geoportail and OIDC endpoints come from settings. |
| API8 Security misconfiguration | Security headers, strict CORS, API docs off in prod, generic errors, startup guard, no `Server` header. |
| API9 Improper inventory management | Single versioned prefix `/api/v1`; docs disabled in prod. |
| API10 Unsafe consumption of APIs | Geoportail responses are parsed defensively; LLM output is rendered as text by React (no HTML injection). |

## What is in place

### Startup guard (`backend/core/startup_checks.py`)

`ENVIRONMENT` is `dev` (default), `test`, `staging` or `prod`. In `staging` and `prod` the backend
refuses to start when:

- `AUTH_ENABLED` is false;
- the `DATABASE_URL` password is a known default (`building`, `postgres`, `password`, ...) or shorter
  than 12 characters;
- `CORS_ORIGINS` contains `*` or a localhost origin;
- `OIDC_ISSUER_URL` is not `https`.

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
is rejected at settings load in every environment. Only `GET, POST, DELETE, OPTIONS` and the
`Authorization, Content-Type, X-Request-ID` headers are allowed.

### Uploads (`backend/core/storage.py`, `backend/api/routes/files.py`)

- **Extension allow-list** `ALLOWED_UPLOAD_EXTENSIONS` (default `.pdf,.ifc`), else `415`.
- **Content sniffing**: `.pdf` must contain `%PDF-` in its first 1 KiB, `.ifc` must start with
  `ISO-10303-21`; a mismatch (renamed executable, HTML polyglot, PDF renamed `.ifc`) is `415`.
  Empty files are `400`.
- **Size cap** `MAX_UPLOAD_SIZE_MB` enforced twice: by the middleware on the raw body, and while
  copying the file (`413`).
- **Streaming**: the file is copied in `UPLOAD_CHUNK_SIZE_BYTES` chunks to a temporary
  `.upload-<uuid>.part` file in the project directory, then atomically renamed; it is never held
  in memory, and nothing is left on disk after a rejection.
- **Filename sanitisation**: only the last path segment is kept (`/` and `\` separators), control
  characters are removed, characters outside letters/digits/`._-() ` become `_`, leading dots are
  stripped (no hidden files, no `..`), length is capped (`MAX_FILENAME_LENGTH`). An existing name
  gets a `-1`, `-2`... suffix instead of being overwritten.
- **Path confinement**: every storage path is resolved and must be a direct child of
  `data/projects/<numeric id>/files/`; project ids must be numeric.

### Rate limiting (`backend/core/rate_limit.py`, `backend/api/dependencies.py`)

In-process token bucket, applied **after** authentication:

| Endpoint | Setting | Default |
|----------|---------|---------|
| `POST /api/v1/projects/{id}/chat` | `RATE_LIMIT_CHAT_PER_MINUTE` | 20 / min |
| `POST /api/v1/projects/{id}/files` | `RATE_LIMIT_UPLOAD_PER_MINUTE` | 30 / min |

The key is the token `sub` when auth is enabled, the client IP otherwise. Excess requests get `429`
with `Retry-After`. `RATE_LIMIT_ENABLED=false` turns it off (the test suite does). Limits are per
worker process and reset on restart; behind a reverse proxy, run uvicorn with `--proxy-headers`
and `FORWARDED_ALLOW_IPS` so the client IP is the real one.

### Timeouts and input bounds

- Chat answers are cut at `CHAT_TIMEOUT_SECONDS` (default 180 s) with `504`; the LLM client also has
  `LLM_TIMEOUT_SECONDS` and the agent `AGENT_RECURSION_LIMIT`.
- OIDC discovery/JWKS calls use `OIDC_HTTP_TIMEOUT_SECONDS`, Geoportail calls
  `GEOPORTAIL_TIMEOUT_SECONDS`, ingestion `PIPELINE_TIMEOUT_SECONDS`.
- Chat questions are limited to `CHAT_QUESTION_MAX_CHARS` (4000); project name / description /
  address to 200 / 5000 / 500 characters.

### Logging (`backend/core/log_config.py`)

One root handler, `LOG_FORMAT=text` or `json`. Every line carries the request id. Bearer tokens,
JWTs, `api_key=` / `password=` / `token=` values and database URL passwords are masked, including in
stack traces. The access log (`backend.access`) records method, path (no query string), status and
duration; it does not log user identifiers, bodies or headers.

### Frontend container (`frontend/nginx.conf`)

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

Downloads that need the bearer token (chat export, cadastre KML) are fetched through the API client
as blobs, never through plain links.

### Production checklist

1. `ENVIRONMENT=prod`, `AUTH_ENABLED=true` with `OIDC_*` set, `VITE_AUTH_ENABLED=true`.
2. Random `POSTGRES_PASSWORD` (12+ characters) in both `POSTGRES_PASSWORD` and `DATABASE_URL`; do
   not publish the database port.
3. `CORS_ORIGINS` = the exact SPA origin(s); `CSP_API_ORIGIN` / `CSP_OIDC_ORIGIN` set.
4. TLS in front of both containers; `HSTS_ENABLED=true` (or HSTS at the proxy).
5. Keep `.env` out of images and version control; rotate LLM keys if exposed.
6. Run `npm audit --omit=dev` and `uvx pip-audit` before each release.

## What is planned

| Item | Reference |
|------|-----------|
| Tenant isolation: `tenant_id` on every row, PostgreSQL Row-Level Security, non-superuser runtime role, tenant-scoped agent tools and vector search | [ADR 0001](adr/0001-multi-tenancy-and-data-isolation.md) |
| Role-based access control (tenant and project roles, permission matrix, separation of duties) | [ADR 0002](adr/0002-role-based-access-control.md) |
| Audit log of security-relevant actions (uploads, deletions, exports, role changes) | ADR 0002 |
| Per-module enablement so disabled features are unreachable | [ADR 0003](adr/0003-module-registry.md) |
| Shared rate-limit store (Redis) for multi-instance deployments; pagination on list endpoints | - |
| Non-root containers, malware scanning of uploads, sandboxed parsing of untrusted files | - |
