/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_API_URL?: string
  readonly VITE_AUTH_ENABLED?: string
  /** `oidc`, `local` (password accounts of the API) or `both`; default: oidc when VITE_OIDC_AUTHORITY is set, else local. */
  readonly VITE_AUTH_MODE?: string
  readonly VITE_OIDC_AUTHORITY?: string
  readonly VITE_OIDC_CLIENT_ID?: string
  readonly VITE_OIDC_SCOPE?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}
