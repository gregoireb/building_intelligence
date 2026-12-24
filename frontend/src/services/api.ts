import axios, { AxiosError, isAxiosError, type InternalAxiosRequestConfig } from 'axios'

import type {
  AuditEvent,
  AuditEventQuery,
  AuditExportQuery,
  AuditRetention,
  CadastreSummary,
  CarbonRecalculation,
  CarbonSummary,
  AnswerSupport,
  EmissionFactorDataset,
  EmissionFactorDatasetCreate,
  EmissionFactorImportResult,
  ChatMessage,
  ChatResponse,
  ChatScope,
  Corpus,
  CorpusCreate,
  CorpusFile,
  ProjectCorpus,
  ProvenanceBundleFormat,
  AuthConfig,
  CurrentUser,
  FileResponse,
  LoginResult,
  MfaConfirmation,
  MfaEnrollment,
  MfaStatus,
  Passkey,
  PasskeyRegistrationOptions,
  PublicKeyCredentialJSON,
  MeAccess,
  MemberSession,
  ModuleInfo,
  Page,
  PipelineStatus,
  ProjectCreate,
  ProjectMember,
  ProjectMemberCreate,
  ProjectResponse,
  ProjectRole,
  RoleMapping,
  RoleMappingResponse,
  SecurityPolicy,
  TenantMember,
  TenantMemberUpdate,
  TenantOption,
  TenantSettings,
  UserSession,
  TokenResponse,
} from '../types'
import { getAccessToken, isAuthEnabled, login, renewToken } from './auth'
import { setMfaRequired } from './session'
import { getActiveTenant, setActiveTenant } from './tenant'

declare module 'axios' {
  interface AxiosRequestConfig {
    /** Do not send the X-Tenant header (used to discover the tenants available to the user). */
    skipTenant?: boolean
    /** No bearer token and no 401 handling (pre-login local-account endpoints). */
    skipAuth?: boolean
  }
}

export const TENANT_HEADER = 'X-Tenant'
// Detail of the backend's 403 when X-Tenant names a tenant the token does not grant
// (backend/core/tenant_resolution.py). The stored selection is then stale and is dropped.
const TENANT_DENIED_DETAIL = 'No access to a tenant with this identity.'

// Base URL comes from Vite env (`VITE_API_URL`) to decouple frontend code from deployment URL.
// Every HTTP call goes through this module so changing backend host/version is a single-file edit.
export const api = axios.create({
  baseURL: import.meta.env.VITE_API_URL ?? 'http://localhost:8000',
  timeout: 30000,
})

// Attach the OIDC access token (no-op when auth is disabled) and the selected tenant.
api.interceptors.request.use(async (config) => {
  const token = config.skipAuth ? null : await getAccessToken()
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  const tenant = config.skipTenant ? null : getActiveTenant()
  if (tenant) {
    config.headers.set(TENANT_HEADER, tenant)
  } else {
    config.headers.delete(TENANT_HEADER)
  }
  return config
})

type RetriableConfig = InternalAxiosRequestConfig & { _authRetried?: boolean; _tenantRetried?: boolean }

api.interceptors.response.use(undefined, async (error: AxiosError) => {
  const config = error.config as RetriableConfig | undefined
  const status = error.response?.status
  if (!config) {
    throw error
  }
  // Stale tenant selection (tenant removed from the token, or dev mode): forget it and retry once.
  if (
    status === 403 &&
    !config._tenantRetried &&
    config.headers.has(TENANT_HEADER) &&
    errorDetail(error) === TENANT_DENIED_DETAIL
  ) {
    config._tenantRetried = true
    setActiveTenant(null)
    return api.request(config)
  }
  // Tenant policy: this local session has no second factor (enrolment screen).
  if (status === 403 && isMfaRequiredError(error)) {
    setMfaRequired(true)
    throw error
  }
  // On 401: renew the token once and replay the request; otherwise send the user to sign in.
  if (!isAuthEnabled() || status !== 401 || config.skipAuth) {
    throw error
  }
  if (!config._authRetried) {
    config._authRetried = true
    const token = await renewToken()
    if (token) {
      config.headers.Authorization = `Bearer ${token}`
      return api.request(config)
    }
  }
  // OIDC: redirect to the provider; local accounts: the /login page.
  await login()
  throw error
})

// --------------------------------------------------------------------------- pagination
// List endpoints are keyset-paginated: `limit` and an opaque `cursor`; the body is the page (a
// JSON array) and the X-Next-Cursor header carries the next page's cursor (absent on the last).

export const NEXT_CURSOR_HEADER = 'x-next-cursor'
/** Page size used when a whole list is needed (pickers, short reference lists). */
export const FULL_LIST_PAGE_SIZE = 200

type QueryParams = Record<string, string | number | undefined>

function definedParams(params: QueryParams): Record<string, string | number> | undefined {
  const entries = Object.entries(params).filter(([, value]) => value !== undefined && value !== '')
  return entries.length ? (Object.fromEntries(entries) as Record<string, string | number>) : undefined
}

async function getPage<T>(url: string, params: QueryParams = {}): Promise<Page<T>> {
  const response = await api.get<T[]>(url, { params: definedParams(params) })
  const next: unknown = response.headers?.[NEXT_CURSOR_HEADER]
  return { items: response.data, nextCursor: typeof next === 'string' && next ? next : null }
}

/** Every page of a list, following the cursors (for lists the UI needs in full). */
async function getAllPages<T>(url: string, params: QueryParams = {}): Promise<T[]> {
  const items: T[] = []
  let cursor: string | undefined
  do {
    const page = await getPage<T>(url, { ...params, limit: FULL_LIST_PAGE_SIZE, cursor })
    items.push(...page.items)
    cursor = page.nextCursor ?? undefined
  } while (cursor)
  return items
}

function errorDetail(error: unknown): unknown {
  return isAxiosError(error) ? error.response?.data?.detail : undefined
}

export async function getCurrentUser(): Promise<CurrentUser> {
  const { data } = await api.get<CurrentUser>('/api/v1/me')
  return data
}

/** Tenant role and permissions of the caller in the active tenant (input for `can()`). */
export async function getMyAccess(): Promise<MeAccess> {
  const { data } = await api.get<MeAccess>('/api/v1/me/access')
  return data
}

/**
 * Tenants the caller may select, with their display names (several only when the token
 * asserts several). Read from `GET /api/v1/me`, which needs no X-Tenant. Backends without
 * `available_tenants` are asked `/me/access` without X-Tenant instead: it answers with the
 * single tenant, or 400 `tenant_selection_required` listing the candidates.
 */
export async function getAvailableTenants(): Promise<TenantOption[]> {
  const { data: me } = await api.get<CurrentUser>('/api/v1/me', { skipTenant: true })
  if (Array.isArray(me.available_tenants)) return me.available_tenants.map(toTenantOption)
  try {
    const { data } = await api.get<MeAccess>('/api/v1/me/access', { skipTenant: true })
    return [{ slug: data.tenant.slug, name: data.tenant.name || data.tenant.slug }]
  } catch (error) {
    const tenants = getTenantSelection(error)
    if (tenants) return tenants
    throw error
  }
}

function toTenantOption(value: unknown): TenantOption {
  if (value && typeof value === 'object' && 'slug' in value) {
    const { slug, name } = value as { slug: unknown; name?: unknown }
    return { slug: String(slug), name: name ? String(name) : String(slug) }
  }
  return { slug: String(value), name: String(value) }
}

/** Tenants to choose from when the backend answered 400 `tenant_selection_required`, else null. */
export function getTenantSelection(error: unknown): TenantOption[] | null {
  if (!isAxiosError(error) || error.response?.status !== 400) return null
  const detail = errorDetail(error) as { error?: unknown; tenants?: unknown; available_tenants?: unknown } | undefined
  if (detail && typeof detail === 'object' && detail.error === 'tenant_selection_required') {
    // `available_tenants` carries display names; older backends only send the slugs.
    const list = Array.isArray(detail.available_tenants) ? detail.available_tenants : detail.tenants
    return Array.isArray(list) ? list.map(toTenantOption) : []
  }
  return null
}

/** Label of a tenant in selectors: its display name, or the slug when it has none. */
export function tenantLabel(tenant: TenantOption): string {
  return tenant.name.trim() || tenant.slug
}

/** True for the 403 `mfa_required` of a tenant whose policy requires MFA (local accounts). */
export function isMfaRequiredError(error: unknown): boolean {
  if (!isAxiosError(error) || error.response?.status !== 403) return false
  const detail = errorDetail(error) as { error?: unknown } | undefined
  return Boolean(detail && typeof detail === 'object' && detail.error === 'mfa_required')
}

/** True when the backend answered 404 (e.g. unknown project id). */
export function isNotFoundError(error: unknown): boolean {
  return isAxiosError(error) && error.response?.status === 404
}

/** True when the backend answered 403 (permission denied or disabled membership). */
export function isForbiddenError(error: unknown): boolean {
  return isAxiosError(error) && error.response?.status === 403
}

/** True when the backend answered 409 (conflict, e.g. the last tenant admin). */
export function isConflictError(error: unknown): boolean {
  return isAxiosError(error) && error.response?.status === 409
}

export const PERMISSION_DENIED_MESSAGE = "You don't have permission to do this."

/** Turn any request error into a short message suitable for the UI. */
export function getErrorMessage(error: unknown, fallback = 'Something went wrong. Please retry.'): string {
  if (isAxiosError(error)) {
    const detail = errorDetail(error)
    if (error.response?.status === 403 && (typeof detail !== 'string' || detail.startsWith('Permission denied'))) {
      return PERMISSION_DENIED_MESSAGE
    }
    if (typeof detail === 'string' && detail.trim()) {
      return detail
    }
    if (detail && typeof detail === 'object' && typeof (detail as { message?: unknown }).message === 'string') {
      return (detail as { message: string }).message
    }
    if (error.code === 'ECONNABORTED') {
      return 'The server took too long to respond. Please retry.'
    }
    if (!error.response) {
      return 'Cannot reach the server. Check your connection and retry.'
    }
  }
  return fallback
}

/** One page of the projects, newest first. */
export async function getProjects(cursor?: string): Promise<Page<ProjectResponse>> {
  return getPage<ProjectResponse>('/api/v1/projects', { cursor })
}

export async function createProject(payload: ProjectCreate): Promise<ProjectResponse> {
  const { data } = await api.post<ProjectResponse>('/api/v1/projects', payload)
  return data
}

export async function getProject(projectId: number): Promise<ProjectResponse> {
  const { data } = await api.get<ProjectResponse>(`/api/v1/projects/${projectId}`)
  return data
}

export async function deleteProject(projectId: number): Promise<void> {
  await api.delete(`/api/v1/projects/${projectId}`)
}

export async function uploadFile(projectId: number, file: File): Promise<FileResponse> {
  const formData = new FormData()
  formData.append('uploaded_file', file)
  const { data } = await api.post<FileResponse>(`/api/v1/projects/${projectId}/files`, formData)
  return data
}

/** One page of a project's files, newest first. */
export async function getFilesPage(projectId: number, cursor?: string): Promise<Page<FileResponse>> {
  return getPage<FileResponse>(`/api/v1/projects/${projectId}/files`, { cursor })
}

/** Every file of a project. */
export async function getFiles(projectId: number): Promise<FileResponse[]> {
  return getAllPages<FileResponse>(`/api/v1/projects/${projectId}/files`)
}

export async function getFileStatus(projectId: number, fileId: number): Promise<PipelineStatus> {
  const { data } = await api.get<PipelineStatus>(`/api/v1/projects/${projectId}/files/${fileId}/status`)
  return data
}

export async function deleteFile(projectId: number, fileId: number): Promise<void> {
  await api.delete(`/api/v1/projects/${projectId}/files/${fileId}`)
}

export async function sendMessage(projectId: number, question: string): Promise<ChatResponse> {
  const { data } = await api.post<ChatResponse>(`/api/v1/projects/${projectId}/chat`, { question })
  return data
}

export type AnswerSupportTone = 'supported' | 'partial' | 'unsupported'

export interface AnswerSupportBadge {
  label: string
  tone: AnswerSupportTone
  /** Longer explanation (tooltip). */
  title: string
}

/** Support status of a chat message (top-level `support`, else its provenance). */
export function answerSupportOf(message: Pick<ChatMessage, 'support' | 'provenance'>): AnswerSupport | null {
  return message.support ?? message.provenance?.answer_support ?? null
}

/**
 * Badge of the answer policy status (abstain-when-unsupported): computed here so that
 * components only render it. Null when the message has no status (user messages, errors,
 * refusals, answers stored before the policy).
 */
export function answerSupportBadge(support: AnswerSupport | null | undefined): AnswerSupportBadge | null {
  if (!support) return null
  switch (support.status) {
    case 'supported': {
      const n = support.source_count
      return {
        label: `Supported by ${n} source${n === 1 ? '' : 's'}`,
        tone: 'supported',
        title: 'Every statement checked cites a project source retrieved for this question.',
      }
    }
    case 'partially_supported':
      return {
        label: 'Partially supported',
        tone: 'partial',
        title:
          'Some statements are not backed by a cited project source (missing citation or a number found in no source). Verify before use.',
      }
    case 'unsupported':
      return {
        label: 'No supporting source',
        tone: 'unsupported',
        title: 'The project documents do not support an answer to this question.',
      }
    default:
      return null
  }
}

/**
 * One page of the conversation: the first page holds the latest messages, `nextCursor` loads
 * the earlier ones. Messages are oldest first within a page.
 */
export async function getChatHistory(projectId: number, scope?: ChatScope, cursor?: string): Promise<Page<ChatMessage>> {
  return getPage<ChatMessage>(`/api/v1/projects/${projectId}/chat`, { scope, cursor })
}

export async function clearChat(projectId: number): Promise<void> {
  await api.delete(`/api/v1/projects/${projectId}/chat`)
}

// JSON export of the conversation; carries machine-readable AI-generated content markers.
// Fetched through the client (not a plain link) so the bearer token is sent.
export async function getChatExport(projectId: number, scope?: ChatScope): Promise<Blob> {
  const { data } = await api.get<Blob>(`/api/v1/projects/${projectId}/chat/export`, {
    responseType: 'blob',
    params: scope ? { scope } : undefined,
  })
  return data
}

// Provenance bundle of one assistant answer (question, answer, model info, sources with hashes).
// `zip` adds the source chunk texts and a SHA256SUMS file.
export async function getAnswerProvenance(
  projectId: number,
  messageId: number,
  format: ProvenanceBundleFormat = 'json',
): Promise<Blob> {
  const { data } = await api.get<Blob>(`/api/v1/projects/${projectId}/chat/${messageId}/provenance`, {
    responseType: 'blob',
    params: { format },
  })
  return data
}

export async function getCadastreSummary(projectId: number): Promise<CadastreSummary> {
  const { data } = await api.get<CadastreSummary>(`/api/v1/projects/${projectId}/cadastre`)
  return data
}

// Fetched through the client (not a plain link) so the bearer token is sent.
export async function getCadastreKml(projectId: number): Promise<Blob> {
  const { data } = await api.get<Blob>(`/api/v1/projects/${projectId}/cadastre/kml`, {
    responseType: 'blob',
  })
  return data
}

export async function getCarbonSummary(projectId: number): Promise<CarbonSummary> {
  const { data } = await api.get<CarbonSummary>(`/api/v1/projects/${projectId}/carbon`)
  return data
}

/** Recompute a project's carbon from its stored quantities with the factors usable today. */
export async function recalculateProjectCarbon(projectId: number): Promise<CarbonSummary> {
  const { data } = await api.post<CarbonSummary>(`/api/v1/projects/${projectId}/carbon/recalculate`)
  return data
}

// --------------------------------------------------------------------------- emission-factor library

export async function getEmissionFactorDatasets(): Promise<EmissionFactorDataset[]> {
  const { data } = await api.get<EmissionFactorDataset[]>('/api/v1/emission-factors/datasets')
  return data
}

export async function createEmissionFactorDataset(payload: EmissionFactorDatasetCreate): Promise<EmissionFactorDataset> {
  const { data } = await api.post<EmissionFactorDataset>('/api/v1/emission-factors/datasets', payload)
  return data
}

export async function deleteEmissionFactorDataset(datasetId: number): Promise<void> {
  await api.delete(`/api/v1/emission-factors/datasets/${datasetId}`)
}

/** Import a factor CSV into a dataset (validated server-side, all or nothing). */
export async function importEmissionFactors(
  datasetId: number,
  file: File,
  replace = false,
): Promise<EmissionFactorImportResult> {
  const formData = new FormData()
  formData.append('uploaded_file', file)
  const { data } = await api.post<EmissionFactorImportResult>(
    `/api/v1/emission-factors/datasets/${datasetId}/import`,
    formData,
    { params: { replace } },
  )
  return data
}

/** Recompute the carbon of every project of the tenant (after an import). */
export async function recalculateTenantCarbon(): Promise<CarbonRecalculation> {
  const { data } = await api.post<CarbonRecalculation>('/api/v1/emission-factors/recalculate')
  return data
}

// --------------------------------------------------------------------------- project members

export async function getProjectMembers(projectId: number): Promise<ProjectMember[]> {
  return getAllPages<ProjectMember>(`/api/v1/projects/${projectId}/members`)
}

export async function addProjectMember(projectId: number, payload: ProjectMemberCreate): Promise<ProjectMember> {
  const { data } = await api.post<ProjectMember>(`/api/v1/projects/${projectId}/members`, payload)
  return data
}

export async function updateProjectMember(
  projectId: number,
  userId: string,
  projectRole: ProjectRole,
): Promise<ProjectMember> {
  const { data } = await api.patch<ProjectMember>(
    `/api/v1/projects/${projectId}/members/${encodeURIComponent(userId)}`,
    { project_role: projectRole },
  )
  return data
}

export async function removeProjectMember(projectId: number, userId: string): Promise<void> {
  await api.delete(`/api/v1/projects/${projectId}/members/${encodeURIComponent(userId)}`)
}

// --------------------------------------------------------------------------- tenant administration

export async function getTenantSettings(): Promise<TenantSettings> {
  const { data } = await api.get<TenantSettings>('/api/v1/admin/tenant')
  return data
}

export async function renameTenant(name: string): Promise<TenantSettings> {
  const { data } = await api.patch<TenantSettings>('/api/v1/admin/tenant', { name })
  return data
}

export async function getTenantUsers(): Promise<TenantMember[]> {
  return getAllPages<TenantMember>('/api/v1/admin/users')
}

export async function updateTenantUser(userId: string, payload: TenantMemberUpdate): Promise<TenantMember> {
  const { data } = await api.patch<TenantMember>(`/api/v1/admin/users/${encodeURIComponent(userId)}`, payload)
  return data
}

export async function removeTenantUser(userId: string): Promise<void> {
  await api.delete(`/api/v1/admin/users/${encodeURIComponent(userId)}`)
}

export async function getRoleMappings(): Promise<RoleMappingResponse[]> {
  return getAllPages<RoleMappingResponse>('/api/v1/admin/role-mappings')
}

export async function saveRoleMapping(payload: RoleMapping): Promise<RoleMappingResponse> {
  const { data } = await api.post<RoleMappingResponse>('/api/v1/admin/role-mappings', payload)
  return data
}

export async function deleteRoleMapping(idpValue: string): Promise<void> {
  await api.delete('/api/v1/admin/role-mappings', { params: { idp_value: idpValue } })
}

// --------------------------------------------------------------------------- modules (ADR 0003)

export async function getModules(): Promise<ModuleInfo[]> {
  const { data } = await api.get<ModuleInfo[]>('/api/v1/modules')
  return data
}

export async function setModuleEnabled(key: string, enabled: boolean): Promise<ModuleInfo> {
  const { data } = await api.put<ModuleInfo>(`/api/v1/admin/modules/${encodeURIComponent(key)}`, { enabled })
  return data
}

// --------------------------------------------------------------------------- licensed corpora (#85)

export async function getCorpora(): Promise<Corpus[]> {
  const { data } = await api.get<Corpus[]>('/api/v1/corpora')
  return data
}

export async function createCorpus(payload: CorpusCreate): Promise<Corpus> {
  const { data } = await api.post<Corpus>('/api/v1/corpora', payload)
  return data
}

export async function deleteCorpus(corpusId: number): Promise<void> {
  await api.delete(`/api/v1/corpora/${corpusId}`)
}

export async function getCorpusFiles(corpusId: number): Promise<CorpusFile[]> {
  const { data } = await api.get<CorpusFile[]>(`/api/v1/corpora/${corpusId}/files`)
  return data
}

export async function uploadCorpusFile(corpusId: number, file: File): Promise<CorpusFile> {
  const formData = new FormData()
  formData.append('uploaded_file', file)
  const { data } = await api.post<CorpusFile>(`/api/v1/corpora/${corpusId}/files`, formData)
  return data
}

export async function deleteCorpusFile(corpusId: number, fileId: number): Promise<void> {
  await api.delete(`/api/v1/corpora/${corpusId}/files/${fileId}`)
}

export async function getProjectCorpora(projectId: number): Promise<ProjectCorpus[]> {
  const { data } = await api.get<ProjectCorpus[]>(`/api/v1/projects/${projectId}/corpora`)
  return data
}

export async function setProjectCorpusEnabled(projectId: number, corpusId: number, enabled: boolean): Promise<ProjectCorpus> {
  const url = `/api/v1/projects/${projectId}/corpora/${corpusId}`
  const { data } = enabled ? await api.put<ProjectCorpus>(url) : await api.delete<ProjectCorpus>(url)
  return data
}

export const AUDIT_PAGE_SIZE = 50

/** One page of the audit log, newest first; pass `nextCursor` back as `cursor` for the next. */
export async function getAuditEvents(query: AuditEventQuery = {}): Promise<Page<AuditEvent>> {
  return getPage<AuditEvent>('/api/v1/admin/audit-events', { limit: AUDIT_PAGE_SIZE, ...query })
}

function exportParams<T extends object>(query: T): Record<string, unknown> {
  return Object.fromEntries(Object.entries(query).filter(([, value]) => value !== undefined && value !== ''))
}

/** The audit log as a CSV or JSON Lines file (audit.read). The export itself is audited. */
export async function exportAuditEvents(query: AuditExportQuery): Promise<Blob> {
  const { data } = await api.get<Blob>('/api/v1/admin/audit-events/export', {
    params: exportParams(query),
    responseType: 'blob',
  })
  return data
}

export async function getAuditRetention(): Promise<AuditRetention> {
  const { data } = await api.get<AuditRetention>('/api/v1/admin/audit-retention')
  return data
}

/** Set the tenant's audit retention in days; null restores the deployment default. */
export async function setAuditRetention(retentionDays: number | null): Promise<AuditRetention> {
  const { data } = await api.put<AuditRetention>('/api/v1/admin/audit-retention', { retention_days: retentionDays })
  return data
}

// --------------------------------------------------------------------------- sessions (local accounts)

export async function getMySessions(): Promise<UserSession[]> {
  return getAllPages<UserSession>('/api/v1/auth/sessions')
}

export async function revokeMySession(sessionId: string): Promise<void> {
  await api.delete(`/api/v1/auth/sessions/${encodeURIComponent(sessionId)}`)
}

/** Ends every session except this one; returns how many were revoked. */
export async function revokeOtherSessions(): Promise<number> {
  const { data } = await api.post<{ revoked: number }>('/api/v1/auth/sessions/revoke-others')
  return data.revoked
}

// --------------------------------------------------------------------------- local-account administration

export async function getSecurityPolicy(): Promise<SecurityPolicy> {
  const { data } = await api.get<SecurityPolicy>('/api/v1/admin/security-policy')
  return data
}

export async function setSecurityPolicy(mfaRequired: boolean): Promise<SecurityPolicy> {
  const { data } = await api.put<SecurityPolicy>('/api/v1/admin/security-policy', { mfa_required: mfaRequired })
  return data
}

/** Removes a member's second factor and ends their sessions (lost device). */
export async function resetMemberMfa(userId: string): Promise<void> {
  await api.delete(`/api/v1/admin/users/${encodeURIComponent(userId)}/mfa`)
}

export async function getMemberSessions(userId: string): Promise<MemberSession[]> {
  const { data } = await api.get<MemberSession[]>(`/api/v1/admin/users/${encodeURIComponent(userId)}/sessions`)
  return data
}

/** Ends one session of a member (`sessionId`) or all of them; returns how many were revoked. */
export async function revokeMemberSessions(userId: string, sessionId?: string): Promise<number> {
  const { data } = await api.post<{ revoked: number }>(
    `/api/v1/admin/users/${encodeURIComponent(userId)}/sessions/revoke`,
    sessionId ? { session_id: sessionId } : {},
  )
  return data.revoked
}

// --------------------------------------------------------------------------- local accounts (/api/v1/auth)
// The refresh token travels in an HttpOnly cookie scoped to /api/v1/auth: these calls send
// credentials and the CSRF header the backend requires on every POST.

const AUTH_BASE = '/api/v1/auth'
const CSRF_HEADERS = { 'X-Requested-With': 'XMLHttpRequest' }
const PRE_LOGIN = { withCredentials: true, skipAuth: true, skipTenant: true, headers: CSRF_HEADERS }
const SIGNED_IN = { withCredentials: true, skipTenant: true, headers: CSRF_HEADERS }

export async function getAuthConfig(): Promise<AuthConfig> {
  const { data } = await api.get<AuthConfig>(`${AUTH_BASE}/config`, { skipAuth: true, skipTenant: true })
  return data
}

export async function postLogin(email: string, password: string): Promise<LoginResult> {
  const { data } = await api.post<LoginResult>(`${AUTH_BASE}/login`, { email, password }, PRE_LOGIN)
  return data
}

export async function postLoginMfa(mfaToken: string, code: string): Promise<TokenResponse> {
  const { data } = await api.post<TokenResponse>(`${AUTH_BASE}/login/mfa`, { mfa_token: mfaToken, code }, PRE_LOGIN)
  return data
}

export async function postLoginWebauthn(mfaToken: string, credential: PublicKeyCredentialJSON): Promise<TokenResponse> {
  const { data } = await api.post<TokenResponse>(
    `${AUTH_BASE}/login/webauthn`,
    { mfa_token: mfaToken, credential },
    PRE_LOGIN,
  )
  return data
}

export async function postRefresh(): Promise<TokenResponse> {
  const { data } = await api.post<TokenResponse>(`${AUTH_BASE}/refresh`, undefined, PRE_LOGIN)
  return data
}

export async function postLogout(): Promise<void> {
  await api.post(`${AUTH_BASE}/logout`, undefined, PRE_LOGIN)
}

export async function postPasswordChange(currentPassword: string, newPassword: string): Promise<TokenResponse> {
  const { data } = await api.post<TokenResponse>(
    `${AUTH_BASE}/password/change`,
    { current_password: currentPassword, new_password: newPassword },
    SIGNED_IN,
  )
  return data
}

export async function postPasswordResetRequest(email: string): Promise<void> {
  await api.post(`${AUTH_BASE}/password/reset-request`, { email }, PRE_LOGIN)
}

export async function postPasswordReset(token: string, newPassword: string): Promise<void> {
  await api.post(`${AUTH_BASE}/password/reset`, { token, new_password: newPassword }, PRE_LOGIN)
}

export async function postInvitationAccept(
  token: string,
  password: string,
  displayName?: string,
): Promise<LoginResult> {
  const { data } = await api.post<LoginResult>(
    `${AUTH_BASE}/invitations/accept`,
    { token, password, display_name: displayName || undefined },
    PRE_LOGIN,
  )
  return data
}

export async function getMfaStatus(): Promise<MfaStatus> {
  const { data } = await api.get<MfaStatus>(`${AUTH_BASE}/mfa`, { skipTenant: true })
  return data
}

export async function postMfaEnroll(password: string): Promise<MfaEnrollment> {
  const { data } = await api.post<MfaEnrollment>(`${AUTH_BASE}/mfa/enroll`, { password }, SIGNED_IN)
  return data
}

export async function postMfaConfirm(code: string): Promise<MfaConfirmation> {
  const { data } = await api.post<MfaConfirmation>(`${AUTH_BASE}/mfa/enroll/confirm`, { code }, SIGNED_IN)
  return data
}

export async function postMfaDisable(password: string, code: string): Promise<TokenResponse> {
  const { data } = await api.post<TokenResponse>(`${AUTH_BASE}/mfa/disable`, { password, code }, SIGNED_IN)
  return data
}

export async function getPasskeys(): Promise<Passkey[]> {
  const { data } = await api.get<Passkey[]>(`${AUTH_BASE}/mfa/passkeys`, { skipTenant: true })
  return data
}

export async function postPasskeyOptions(password: string): Promise<PasskeyRegistrationOptions> {
  const { data } = await api.post<PasskeyRegistrationOptions>(
    `${AUTH_BASE}/mfa/passkeys/register/options`,
    { password },
    SIGNED_IN,
  )
  return data
}

export async function postPasskey(
  registrationToken: string,
  credential: PublicKeyCredentialJSON,
  name: string,
): Promise<Passkey> {
  const { data } = await api.post<Passkey>(
    `${AUTH_BASE}/mfa/passkeys`,
    { registration_token: registrationToken, credential, name },
    SIGNED_IN,
  )
  return data
}

export async function deletePasskey(passkeyId: string, password: string): Promise<void> {
  await api.delete(`${AUTH_BASE}/mfa/passkeys/${encodeURIComponent(passkeyId)}`, { ...SIGNED_IN, data: { password } })
}

export async function postRecoveryCodes(code: string): Promise<string[]> {
  const { data } = await api.post<{ recovery_codes: string[] }>(`${AUTH_BASE}/mfa/recovery-codes`, { code }, SIGNED_IN)
  return data.recovery_codes
}
