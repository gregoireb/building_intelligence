import type { MeAccess, ProjectRole, TenantRole } from '../types'

export const ME_ID = '00000000-0000-0000-0000-000000000001'
export const OTHER_ID = '00000000-0000-0000-0000-000000000002'

/** A `/me/access` payload; project permissions follow backend/core/rbac.py for the given role. */
export function makeAccess(
  tenantRole: TenantRole,
  projects: { id: number; role: ProjectRole | null; permissions: string[] }[] = [],
  overrides: Partial<MeAccess> = {},
): MeAccess {
  const tenantPermissions: Record<TenantRole, string[]> = {
    tenant_admin: ['audit.read', 'carbon.manage_factors', 'corpora.manage', 'projects.create', 'tenant.manage_modules', 'tenant.manage_roles', 'tenant.manage_settings', 'tenant.manage_users'],
    auditor: ['audit.read'],
    member: [],
  }
  return {
    user_id: ME_ID,
    tenant: { id: 't-1', slug: 'acme' },
    tenant_role: tenantRole,
    can_create_projects: false,
    managed_by: 'app',
    enforcement: 'enforce',
    permissions: tenantPermissions[tenantRole],
    projects: projects.map((project) => ({
      project_id: project.id,
      project_role: project.role,
      permissions: project.permissions,
    })),
    ...overrides,
  }
}

const READ = ['projects.read', 'files.read', 'carbon.read', 'cadastre.read', 'verification.read']

export const ROLE_PERMISSIONS: Record<ProjectRole, string[]> = {
  project_manager: [...READ, 'projects.update', 'projects.delete', 'projects.manage_members', 'files.upload', 'files.delete', 'chat.ask', 'chat.read_own', 'chat.read_all', 'chat.clear_own', 'carbon.export', 'carbon.recompute'],
  inspector: [...READ, 'files.upload', 'files.delete:own', 'chat.ask', 'chat.read_own', 'chat.clear_own', 'carbon.recompute'],
  reviewer: [...READ, 'chat.ask', 'chat.read_own', 'chat.read_all', 'chat.clear_own', 'carbon.export'],
  viewer: [...READ, 'chat.ask', 'chat.read_own', 'chat.clear_own'],
}
