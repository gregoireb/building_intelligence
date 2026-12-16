import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { ACCESS_QUERY_KEY, useAccess, useCan } from '../../hooks/useAccess'
import { getErrorMessage, getTenantUsers, isConflictError, removeTenantUser, updateTenantUser } from '../../services/api'
import { TENANT_ROLES, tenantRoleLabel } from '../../services/permissions'
import type { TenantMember, TenantMemberUpdate, TenantRole } from '../../types'

export const TENANT_USERS_QUERY_KEY = ['tenant-users'] as const

function userName(user: TenantMember): string {
  return user.display_name || user.email || user.user_id
}

/** Tenant members: tenant role, project-creation flag, status (tenant.manage_roles), removal (tenant.manage_users). */
export function TenantUsers(): JSX.Element {
  const queryClient = useQueryClient()
  const can = useCan()
  const myId = useAccess().data?.user_id
  const canEdit = can('tenant.manage_roles')
  const canRemove = can('tenant.manage_users')
  const usersQuery = useQuery({ queryKey: TENANT_USERS_QUERY_KEY, queryFn: getTenantUsers })

  function refresh(): void {
    void queryClient.invalidateQueries({ queryKey: TENANT_USERS_QUERY_KEY })
    void queryClient.invalidateQueries({ queryKey: ACCESS_QUERY_KEY })
  }

  const updateMutation = useMutation({
    mutationFn: ({ userId, change }: { userId: string; change: TenantMemberUpdate }) => updateTenantUser(userId, change),
    onSuccess: refresh,
  })
  const removeMutation = useMutation({ mutationFn: removeTenantUser, onSuccess: refresh })
  const error = updateMutation.error ?? removeMutation.error
  const busy = updateMutation.isPending || removeMutation.isPending
  const users = usersQuery.data ?? []

  return (
    <section className="space-y-4" aria-labelledby="tenant-users-title">
      <div>
        <h3 id="tenant-users-title" className="text-lg font-semibold text-ink">
          Users
        </h3>
        <p className="text-sm text-slate-600">
          People appear here after their first sign-in. A role set here is replaced at the next sign-in when an IdP
          role mapping matches the person&apos;s token.
        </p>
      </div>

      {error && (
        <div role="alert" className="rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
          {isConflictError(error) ? (
            <>
              <p className="font-semibold">This change was refused.</p>
              <p>{getErrorMessage(error)} Promote another user to tenant admin first.</p>
            </>
          ) : (
            <p>{getErrorMessage(error)}</p>
          )}
        </div>
      )}
      {usersQuery.isLoading && <p className="text-sm text-slate-600">Loading users...</p>}
      {usersQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load users. {getErrorMessage(usersQuery.error)}
        </p>
      )}

      {users.length > 0 && (
        <div className="panel overflow-x-auto">
          <table className="min-w-full divide-y divide-slate-200 text-sm">
            <thead className="bg-slate-50">
              <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                <th className="px-4 py-3">User</th>
                <th className="px-4 py-3">Tenant role</th>
                <th className="px-4 py-3">Can create projects</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Projects</th>
                <th className="px-4 py-3">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 bg-white text-slate-700">
              {users.map((user) => {
                const name = userName(user)
                const update = (change: TenantMemberUpdate) => updateMutation.mutate({ userId: user.user_id, change })
                return (
                  <tr key={user.user_id}>
                    <td className="px-4 py-3">
                      <p className="font-medium text-ink">
                        {name}
                        {user.user_id === myId && <span className="ml-1 text-xs font-normal text-slate-500">(you)</span>}
                      </p>
                      {user.display_name && user.email && <p className="text-xs text-slate-500">{user.email}</p>}
                      <p className="text-xs text-slate-500">
                        {user.managed_by === 'idp' ? 'Role from identity provider' : 'Role set in the app'}
                        {user.last_seen_at && ` · last seen ${new Date(user.last_seen_at).toLocaleDateString()}`}
                      </p>
                    </td>
                    <td className="px-4 py-3">
                      {canEdit ? (
                        <select
                          aria-label={`Tenant role of ${name}`}
                          value={user.tenant_role}
                          disabled={busy}
                          onChange={(event) => update({ tenant_role: event.target.value as TenantRole })}
                          className="rounded-lg border border-slate-200 bg-white px-2 py-1 text-sm"
                        >
                          {TENANT_ROLES.map((role) => (
                            <option key={role} value={role}>
                              {tenantRoleLabel(role)}
                            </option>
                          ))}
                        </select>
                      ) : (
                        tenantRoleLabel(user.tenant_role)
                      )}
                    </td>
                    <td className="px-4 py-3">
                      <input
                        type="checkbox"
                        aria-label={`${name} can create projects`}
                        checked={user.can_create_projects}
                        disabled={!canEdit || busy || user.tenant_role !== 'member'}
                        title={user.tenant_role === 'member' ? undefined : 'Only applies to members'}
                        onChange={(event) => update({ can_create_projects: event.target.checked })}
                      />
                    </td>
                    <td className="px-4 py-3">
                      <span
                        className={`rounded-full px-2 py-1 text-xs font-semibold ${
                          user.status === 'active' ? 'bg-emerald-100 text-emerald-700' : 'bg-slate-200 text-slate-700'
                        }`}
                      >
                        {user.status === 'active' ? 'Active' : 'Disabled'}
                      </span>
                    </td>
                    <td className="px-4 py-3">{user.project_roles.length}</td>
                    <td className="space-x-2 whitespace-nowrap px-4 py-3 text-right">
                      {canEdit && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => update({ status: user.status === 'active' ? 'disabled' : 'active' })}
                          aria-label={`${user.status === 'active' ? 'Disable' : 'Enable'} ${name}`}
                          className="rounded-md border border-slate-200 px-2 py-1 text-xs font-semibold text-slate-600 hover:text-ink"
                        >
                          {user.status === 'active' ? 'Disable' : 'Enable'}
                        </button>
                      )}
                      {canRemove && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => {
                            if (
                              window.confirm(
                                `Remove ${name} and their project roles? They come back as a plain member at their next sign-in unless disabled.`,
                              )
                            ) {
                              removeMutation.mutate(user.user_id)
                            }
                          }}
                          aria-label={`Remove ${name}`}
                          className="rounded-md border border-slate-200 px-2 py-1 text-xs font-semibold text-slate-600 hover:border-red-200 hover:text-red-700"
                        >
                          Remove
                        </button>
                      )}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
