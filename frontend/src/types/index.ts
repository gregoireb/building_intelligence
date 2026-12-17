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
}

// Machine-readable marker of AI-generated content (EU AI Act Art. 50).
export interface AIProvenance {
  ai_generated: boolean
  generated_by?: { provider: string; model: string } | null
  generated_at?: string | null
  system: string
  system_version?: string | null
}

export interface ChatResponse {
  answer: string
  sources: SourceChunk[]
  route_used: string
  created_at: string
  provenance: AIProvenance
}

export interface ChatMessage {
  id: number
  role: string
  content: string
  sources: SourceChunk[]
  created_at: string
  provenance?: AIProvenance | null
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

export interface CarbonRow {
  material: string
  volume_m3: number
  carbon_kgco2e: number
  factor_source: string
}

export interface CarbonSummary {
  project_id: number
  total_kgco2e: number
  rows: CarbonRow[]
  disclaimer: string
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
  /** `oidc`, `local` (password account of the API) or `dev` (authentication disabled). */
  auth_method?: string
}

// --------------------------------------------------------------------------- access (ADR 0002)

export type TenantRole = 'tenant_admin' | 'auditor' | 'member'
export type ProjectRole = 'project_manager' | 'inspector' | 'reviewer' | 'viewer'
export type MembershipStatus = 'active' | 'disabled'

export interface TenantSummary {
  id: string
  slug: string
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
  before_id?: number
  action?: string
  user_id?: string
  outcome?: 'allowed' | 'denied'
}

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
  methods: ('totp' | 'recovery_code')[]
}

export type LoginResult = TokenResponse | MfaChallenge

export interface MfaStatus {
  enabled: boolean
  pending: boolean
  recovery_codes_remaining: number
  session_verified: boolean
  required_by_tenants: string[]
}

export interface MfaEnrollment {
  secret: string
  otpauth_uri: string
}

export interface MfaConfirmation extends TokenResponse {
  recovery_codes: string[]
}
