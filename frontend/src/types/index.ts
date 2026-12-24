export interface ProjectCreate {
  name: string
  description?: string | null
  address?: string | null
}

export interface ProjectResponse {
  id: number
  name: string
  description?: string | null
  address?: string | null
  created_at: string
  file_count: number
}

export interface FileResponse {
  id: number
  project_id: number
  filename: string
  file_type: string
  status: string
  created_at: string
  /** User id of the uploader (null for files stored before RBAC). */
  uploaded_by?: string | null
}

export interface PipelineStatus {
  file_id: number
  status: string
  chunk_count: number
  error_msg: string
  run_at: string
}

export interface ChatRequest {
  question: string
}

export interface SourceChunk {
  text: string
  source_type: string
  source_id: string
  page?: number | null
  storey?: string | null
  score?: number | null
  /** Set when the chunk comes from a licensed corpus (`source_type` `corpus_chunk`). */
  corpus?: CorpusCitation | null
}

export interface CorpusCitation {
  corpus_id: number
  corpus_name: string
  licence_name: string
  licensor?: string | null
  licence_expires_at?: string | null
  document?: string | null
}

// Machine-readable marker of AI-generated content (EU AI Act Art. 50).
export type ReplyKind = 'llm_answer' | 'canned' | 'refusal' | 'error'

/** Answer policy status (abstain-when-unsupported). `unsupported`: the assistant abstained. */
export type AnswerStatus = 'supported' | 'partially_supported' | 'unsupported'

export interface AnswerSupport {
  policy_version: string
  status: AnswerStatus
  abstained: boolean
  reason?: string | null
  /** Cited chunks plus sources of structured tools that returned data. */
  source_count: number
  cited_chunk_ids: number[]
  checks: Array<Record<string, unknown>>
  /** Advisory LLM check; never changes `status`. */
  llm_check?: Record<string, unknown> | null
}

export interface AIProvenance {
  schema_version?: number
  /** False for fixed system messages (no data found, model refusal, error). */
  ai_generated: boolean
  reply_kind?: ReplyKind
  error?: string | null
  /** `model` is the configured name; `model_version` the exact id the provider reported. */
  generated_by?: { provider: string; model: string; model_version?: string | null } | null
  generated_at?: string | null
  system: string
  system_version?: string | null
  llm?: Record<string, unknown> | null
  prompts?: Array<Record<string, unknown>>
  retrieval?: Record<string, unknown> | null
  tool_calls?: Array<Record<string, unknown>>
  answer_support?: AnswerSupport | null
}

export type ProvenanceBundleFormat = 'json' | 'zip'

export interface ChatResponse {
  answer: string
  sources: SourceChunk[]
  route_used: string
  created_at: string
  provenance: AIProvenance
  support?: AnswerSupport | null
}

export interface ChatMessage {
  id: number
  role: string
  content: string
  sources: SourceChunk[]
  created_at: string
  provenance?: AIProvenance | null
  /** Answer policy status of an assistant answer (null for user messages and older answers). */
  support?: AnswerSupport | null
  /** Owner of the thread (null for messages stored before per-user threads). */
  user_id?: string | null
}

export type ChatScope = 'own' | 'all'

export interface CadastreCoordinates {
  lat?: number | null
  lon?: number | null
}

export interface CadastreGeometry {
  type: string
  coordinates: unknown[]
}

export interface CadastreSummary {
  project_id: number
  status: string
  source: string
  normalized_address?: string | null
  cadastral_reference?: string | null
  surface_m2?: number | null
  coordinates?: CadastreCoordinates | null
  parcel_label?: string | null
  parcel_objectid?: number | null
  parcel_nature_code?: number | null
  has_parcel_geometry: boolean
  parcel_geometry?: CadastreGeometry | null
  last_updated?: string | null
  error_message?: string | null
}

export type CarbonStatus = 'pending' | 'matched' | 'no_factor' | 'no_quantity'
export type DataQualityTier = 'epd_specific' | 'generic' | 'default'
export type DeclaredUnit = 'kg' | 't' | 'm3' | 'm2' | 'm' | 'piece'

/** One IFC element: quantities, A1-A3 result and the emission factor used (null when none applied). */
export interface CarbonRow {
  id?: number | null
  file_id?: number | null
  element_guid?: string | null
  ifc_type?: string | null
  material: string
  volume_m3: number | null
  status: CarbonStatus
  carbon_kgco2e: number | null
  factor_source?: string | null
  factor_id?: number | null
  dataset_name?: string | null
  dataset_version?: string | null
  licence_name?: string | null
  data_quality_tier?: DataQualityTier | null
  lifecycle_modules?: string | null
  declared_unit?: DeclaredUnit | null
  factor_kgco2e_per_unit?: number | null
  quantity_declared?: number | null
  unit_conversion?: string | null
  module_d_kgco2e?: number | null
  calculation_note?: string | null
  calculated_at?: string | null
}

export interface CarbonDatasetUsed {
  dataset_name: string
  dataset_version: string
  licence_name?: string | null
  rows: number
}

export interface CarbonSummary {
  project_id: number
  total_kgco2e: number
  total_module_d_kgco2e?: number | null
  matched_count: number
  unmatched_count: number
  unmatched_materials: string[]
  datasets_used: CarbonDatasetUsed[]
  rows: CarbonRow[]
  disclaimer: string
}

export interface CarbonRecalculation {
  matched: number
  no_factor: number
  no_quantity: number
  projects: number
}

/** A tenant emission-factor dataset; `usable`: active, valid today and licensed for commercial use. */
export interface EmissionFactorDataset {
  id: number
  name: string
  publisher?: string | null
  dataset_version: string
  licence_name: string
  licence_uri?: string | null
  source_uri?: string | null
  commercial_use_allowed: boolean
  valid_from?: string | null
  valid_until?: string | null
  notes?: string | null
  status: 'draft' | 'active' | 'retired'
  usable: boolean
  factor_count: number
  created_at: string
  updated_at: string
}

export interface EmissionFactorDatasetCreate {
  name: string
  dataset_version: string
  licence_name: string
  commercial_use_allowed: boolean
  publisher?: string | null
  licence_uri?: string | null
  source_uri?: string | null
  valid_from?: string | null
  valid_until?: string | null
  notes?: string | null
}

export interface EmissionFactorImportResult {
  dataset_id: number
  imported: number
  replaced: boolean
  factor_count: number
}

export interface CurrentUser {
  sub: string
  email?: string | null
  name?: string | null
  preferred_username?: string | null
  roles: string[]
  groups: string[]
  tenant_id?: string | null
  tenant_ids?: string[]
  issuer?: string | null
  /** Tenants the token lets the user select (older backends omit it). */
  available_tenants?: TenantOption[]
  /** `oidc` (identity provider), `local` (password account) or `dev` (auth disabled). */
  auth_method?: string
}

// --------------------------------------------------------------------------- access (ADR 0002)

export type TenantRole = 'tenant_admin' | 'auditor' | 'member'
export type ProjectRole = 'project_manager' | 'inspector' | 'reviewer' | 'viewer'
export type MembershipStatus = 'active' | 'disabled'

/** A tenant the user may select: `slug` goes in the X-Tenant header, `name` is shown. */
export interface TenantOption {
  slug: string
  name: string
}

export interface TenantSummary {
  id: string
  slug: string
  name?: string
}

/** GET/PATCH /api/v1/admin/tenant (tenant.manage_settings). */
export interface TenantSettings {
  id: string
  slug: string
  name: string
}

export interface ProjectPermissions {
  project_id: number
  /** Null when access comes from the tenant role (tenant admin, auditor). */
  project_role: ProjectRole | null
  /** Project permissions on top of the tenant-level ones; ':own' grants apply to own resources only. */
  permissions: string[]
}

/** GET /api/v1/me/access: what the caller may do in the active tenant. */
export interface MeAccess {
  user_id: string
  tenant: TenantSummary
  tenant_role: TenantRole
  can_create_projects: boolean
  managed_by: 'app' | 'idp'
  enforcement: 'off' | 'log' | 'enforce'
  /** Tenant-level permissions (e.g. projects.create, audit.read). */
  permissions: string[]
  projects: ProjectPermissions[]
  /** Tenants the caller may switch to, the active one included. */
  available_tenants?: TenantOption[]
  /** Module keys enabled for the tenant (core included); absent from older backends. */
  modules?: string[]
}

/** A platform module and its state for the current tenant (`GET /api/v1/modules`). */
export interface ModuleInfo {
  key: string
  name: string
  version: string
  description: string
  core: boolean
  default_enabled: boolean
  depends_on: string[]
  enabled: boolean
  tools: string[]
}

export interface ProjectMember {
  user_id: string
  email?: string | null
  display_name?: string | null
  project_role: ProjectRole
  tenant_role: TenantRole
  status: MembershipStatus
  granted_by?: string | null
  granted_at: string
}

/** Exactly one of `user_id` or `email`. */
export type ProjectMemberCreate =
  | { user_id: string; email?: never; project_role: ProjectRole }
  | { email: string; user_id?: never; project_role: ProjectRole }

export interface ProjectRoleEntry {
  project_id: number
  project_role: ProjectRole
}

export interface TenantMember {
  user_id: string
  email?: string | null
  display_name?: string | null
  tenant_role: TenantRole
  can_create_projects: boolean
  managed_by: 'app' | 'idp'
  status: MembershipStatus
  last_seen_at: string
  project_roles: ProjectRoleEntry[]
}

export interface TenantMemberUpdate {
  tenant_role?: TenantRole
  can_create_projects?: boolean
  status?: MembershipStatus
}

export interface RoleMapping {
  idp_value: string
  tenant_role: TenantRole
  can_create_projects: boolean
}

export interface RoleMappingResponse extends RoleMapping {
  created_by?: string | null
  created_at: string
}

export interface AuditEvent {
  id: number
  user_id?: string | null
  email?: string | null
  action: string
  resource: string
  outcome: 'allowed' | 'denied'
  at: string
  request_id?: string | null
  details: Record<string, unknown>
}

export interface AuditEventQuery {
  limit?: number
  cursor?: string
  action?: string
  user_id?: string
  outcome?: 'allowed' | 'denied'
}

export type AuditExportFormat = 'csv' | 'jsonl'

/** Filters of GET /api/v1/admin/audit-events/export (since inclusive, until exclusive, ISO-8601). */
export interface AuditExportQuery {
  format: AuditExportFormat
  since?: string
  until?: string
  action?: string
  outcome?: 'allowed' | 'denied'
}

/** The tenant's audit log retention (GET/PUT /api/v1/admin/audit-retention). */
export interface AuditRetention {
  retention_days: number
  is_default: boolean
  default_days: number
  min_days: number
  max_days: number
  updated_by?: string | null
  updated_at?: string | null
}

// --------------------------------------------------------------------------- sessions (local accounts)

/** An open sign-in session of a local account (GET /api/v1/auth/sessions). */
export interface UserSession {
  id: string
  created_at: string
  last_used_at: string
  expires_at: string
  user_agent?: string | null
  /** Truncated network of the last sign-in or refresh (/24 IPv4, /48 IPv6). */
  ip_prefix?: string | null
  /** The session of this browser. */
  current: boolean
}

/** Tenant security policy of local accounts (`/api/v1/admin/security-policy`). */
export interface SecurityPolicy {
  mfa_required: boolean
  updated_by?: string | null
  updated_at?: string | null
}

/** An open session of a tenant member, as an admin sees it (no `current` flag). */
export type MemberSession = Omit<UserSession, 'current'> & { current?: boolean }

// --------------------------------------------------------------------------- local accounts (docs/authentication.md)

export interface AuthConfig {
  auth_enabled: boolean
  oidc_enabled: boolean
  local_auth_enabled: boolean
  refresh_token_delivery: string[]
  mfa_methods?: string[]
}

export interface LocalUser {
  id: string
  email: string
  display_name?: string | null
}

/** A signed-in local session (the refresh token stays in the HttpOnly cookie). */
export interface TokenResponse {
  access_token: string
  token_type: 'Bearer'
  expires_in: number
  refresh_expires_in: number
  user: LocalUser
  tenants: { id: string; slug: string }[]
  amr?: string[]
  mfa_enrollment_required?: boolean
}

/** Password accepted; the second factor is still needed (`POST /auth/login/mfa`). */
export interface MfaChallenge {
  mfa_required: true
  mfa_token: string
  expires_in: number
  methods: ('totp' | 'recovery_code' | 'webauthn')[]
  /** PublicKeyCredentialRequestOptions (base64url JSON) when `methods` has `webauthn`. */
  webauthn_options?: PublicKeyCredentialRequestOptionsJSON | null
}

/** WebAuthn options as the backend sends them: binary fields are base64url strings. */
export interface PublicKeyCredentialRequestOptionsJSON {
  challenge: string
  rpId?: string
  timeout?: number
  allowCredentials?: { id: string; type: 'public-key'; transports?: string[] }[]
  userVerification?: 'required' | 'preferred' | 'discouraged'
}

export interface PublicKeyCredentialCreationOptionsJSON {
  challenge: string
  rp: { id?: string; name: string }
  user: { id: string; name: string; displayName: string }
  pubKeyCredParams: { type: 'public-key'; alg: number }[]
  timeout?: number
  excludeCredentials?: { id: string; type: 'public-key'; transports?: string[] }[]
  authenticatorSelection?: Record<string, unknown>
  attestation?: 'none' | 'indirect' | 'direct' | 'enterprise'
}

/** A PublicKeyCredential serialized for the backend (binary fields base64url). */
export interface PublicKeyCredentialJSON {
  id: string
  rawId: string
  type: string
  response: Record<string, string | string[] | null>
  clientExtensionResults: Record<string, unknown>
  authenticatorAttachment?: string | null
}

export interface PasskeyRegistrationOptions {
  options: PublicKeyCredentialCreationOptionsJSON
  registration_token: string
}

export interface Passkey {
  id: string
  name: string
  /** Synced passkey; false: bound to one device (security key). */
  backed_up: boolean
  transports: string[]
  created_at: string
  last_used_at?: string | null
}

export type LoginResult = TokenResponse | MfaChallenge

export interface MfaStatus {
  enabled: boolean
  pending: boolean
  recovery_codes_remaining: number
  session_verified: boolean
  required_by_tenants: string[]
  /** Registered passkeys (an additional second factor). */
  passkeys?: number
}

export interface MfaEnrollment {
  secret: string
  otpauth_uri: string
}

export interface MfaConfirmation extends TokenResponse {
  recovery_codes: string[]
}

// --------------------------------------------------------------------------- pagination

/** One page of a keyset-paginated list; `nextCursor` is null on the last page. */
export interface Page<T> {
  items: T[]
  nextCursor: string | null
}

// --------------------------------------------------------------------------- licensed corpora (#85)

export interface Corpus {
  id: number
  name: string
  description?: string | null
  licence_name: string
  licensor?: string | null
  licence_expires_at?: string | null
  licence_notes?: string | null
  licence_active: boolean
  file_count: number
  chunk_count: number
  project_count: number
  created_by?: string | null
  created_at: string
  updated_at: string
}

export interface CorpusCreate {
  name: string
  licence_name: string
  description?: string | null
  licensor?: string | null
  licence_expires_at?: string | null
  licence_notes?: string | null
}

export interface CorpusFile {
  id: number
  corpus_id: number
  filename: string
  file_type: string
  status: string
  chunk_count: number
  error_msg?: string | null
  sha256?: string | null
  uploaded_by?: string | null
  created_at: string
  processed_at?: string | null
}

export interface ProjectCorpus {
  id: number
  name: string
  description?: string | null
  licence_name: string
  licensor?: string | null
  licence_expires_at?: string | null
  licence_active: boolean
  enabled: boolean
  enabled_at?: string | null
}
