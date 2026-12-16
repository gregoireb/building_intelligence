# Security policy

## Supported versions

Building Intelligence is pre-1.0. Security fixes land on the `main` branch only; please run the
latest `main` before reporting.

## Reporting a vulnerability

**Do not open a public issue for security problems.**

Report privately through GitHub: on the repository page, open the **Security** tab and choose
**Report a vulnerability** (private vulnerability reporting). Include:

- the affected component (backend route, frontend page, Docker setup) and version / commit;
- steps to reproduce or a proof of concept;
- the impact you observed or expect.

We aim to acknowledge reports within 5 working days and to agree on a disclosure date with you once
a fix is available. Please give us reasonable time to fix the issue before any public disclosure,
and do not access, modify or delete data that is not yours while testing.

## Scope

In scope: the code in this repository (backend API, ingestion pipeline, frontend, Docker files).
Out of scope: third-party services the project integrates with (identity providers, LLM providers,
Geoportail), findings that require a deliberately insecure configuration (for example
`AUTH_ENABLED=false` outside local development), and missing tenant isolation / RBAC, which are
known and planned (see [docs/security.md](docs/security.md)).

The security controls currently in place are described in [docs/security.md](docs/security.md).
