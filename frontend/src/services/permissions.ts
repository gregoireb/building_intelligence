import type { MeAccess, ProjectRole, TenantRole } from '../types'

// Mirror of `backend/core/rbac.py::can()` over the `/api/v1/me/access` payload (ADR 0002).
// The UI only hides or disables controls with it: the backend enforces every call.

export const OWN_SUFFIX = ':own'

export interface CanOptions {
  /** Project the action applies to; tenant-level permissions only when omitted. */
  projectId?: number
  /**
   * Owner of the resource (e.g. `file.uploaded_by`), to resolve ':own' grants.
   * Leave undefined for "any resource I may own" (e.g. show a column of delete buttons).
   */
  ownerId?: string | null
}

/** Effective permissions on a project: tenant-level grants plus the project's grants. */
export function effectivePermissions(access: MeAccess, projectId?: number): Set<string> {
  const perms = new Set(access.permissions)
  if (projectId !== undefined) {
    const entry = access.projects.find((project) => project.project_id === projectId)
    entry?.permissions.forEach((permission) => perms.add(permission))
  }
  return perms
}

/**
 * Whether `permission` is allowed.
 *
 * - A full grant allows the action on any resource.
 * - A ':own' grant allows it when `ownerId` is the caller; when `ownerId` is undefined it answers
 *   "allowed on own resources" (true), when it is null (resource without owner) it answers false.
 * - With AUTH_ENFORCEMENT `off` or `log` the backend does not refuse, so nothing is hidden.
 */
export function can(access: MeAccess | undefined, permission: string, options: CanOptions = {}): boolean {
  if (!access) return false
  if (access.enforcement !== 'enforce') return true
  const perms = effectivePermissions(access, options.projectId)
  if (perms.has(permission)) return true
  if (perms.has(permission + OWN_SUFFIX)) {
    if (options.ownerId === undefined) return true
    return options.ownerId !== null && options.ownerId === access.user_id
  }
  return false
}

/** The caller's role on a project (null when access comes from the tenant role, or none). */
export function projectRoleOf(access: MeAccess | undefined, projectId: number): ProjectRole | null {
  return access?.projects.find((project) => project.project_id === projectId)?.project_role ?? null
}

const TENANT_ROLE_LABELS: Record<TenantRole, string> = {
  tenant_admin: 'Tenant admin',
  auditor: 'Auditor',
  member: 'Member',
}

const PROJECT_ROLE_LABELS: Record<ProjectRole, string> = {
  project_manager: 'Project manager',
  inspector: 'Inspector',
  reviewer: 'Reviewer',
  viewer: 'Viewer',
}

export const TENANT_ROLES = Object.keys(TENANT_ROLE_LABELS) as TenantRole[]
export const PROJECT_ROLES = Object.keys(PROJECT_ROLE_LABELS) as ProjectRole[]

export function tenantRoleLabel(role: TenantRole): string {
  return TENANT_ROLE_LABELS[role] ?? role
}

export function projectRoleLabel(role: ProjectRole): string {
  return PROJECT_ROLE_LABELS[role] ?? role
}
