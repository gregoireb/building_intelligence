import { describe, expect, it } from 'vitest'

import { makeAccess, ME_ID, OTHER_ID, ROLE_PERMISSIONS } from '../test/fixtures'
import { can, effectivePermissions } from './permissions'

describe('can()', () => {
  const inspector = makeAccess('member', [{ id: 1, role: 'inspector', permissions: ROLE_PERMISSIONS.inspector }])

  it('is false without access data', () => {
    expect(can(undefined, 'projects.read', { projectId: 1 })).toBe(false)
  })

  it('combines tenant-level and project permissions', () => {
    const admin = makeAccess('tenant_admin', [{ id: 7, role: null, permissions: ['files.delete', 'files.upload'] }])
    expect(can(admin, 'projects.create')).toBe(true)
    expect(can(admin, 'files.delete', { projectId: 7 })).toBe(true)
    expect(effectivePermissions(admin, 7).has('tenant.manage_users')).toBe(true)
  })

  it('does not leak project permissions to other projects or to tenant scope', () => {
    expect(can(inspector, 'files.upload', { projectId: 1 })).toBe(true)
    expect(can(inspector, 'files.upload', { projectId: 2 })).toBe(false)
    expect(can(inspector, 'files.upload')).toBe(false)
    expect(can(inspector, 'projects.create')).toBe(false)
  })

  it('resolves :own grants against the resource owner', () => {
    expect(can(inspector, 'files.delete', { projectId: 1, ownerId: ME_ID })).toBe(true)
    expect(can(inspector, 'files.delete', { projectId: 1, ownerId: OTHER_ID })).toBe(false)
    // Legacy rows without an owner are never "own".
    expect(can(inspector, 'files.delete', { projectId: 1, ownerId: null })).toBe(false)
    // No resource given: "allowed on own resources".
    expect(can(inspector, 'files.delete', { projectId: 1 })).toBe(true)
  })

  it('treats a full grant as covering every owner', () => {
    const manager = makeAccess('member', [{ id: 1, role: 'project_manager', permissions: ROLE_PERMISSIONS.project_manager }])
    expect(can(manager, 'files.delete', { projectId: 1, ownerId: OTHER_ID })).toBe(true)
    expect(can(manager, 'files.delete', { projectId: 1, ownerId: null })).toBe(true)
  })

  it('hides nothing when the backend does not enforce permissions', () => {
    const logOnly = makeAccess('member', [], { enforcement: 'log' })
    expect(can(logOnly, 'projects.create')).toBe(true)
  })
})
