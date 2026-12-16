import { useId, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { deleteRoleMapping, getErrorMessage, getRoleMappings, saveRoleMapping } from '../../services/api'
import { TENANT_ROLES, tenantRoleLabel } from '../../services/permissions'
import type { RoleMapping, TenantRole } from '../../types'

const MAPPINGS_QUERY_KEY = ['role-mappings'] as const
const EMPTY: RoleMapping = { idp_value: '', tenant_role: 'member', can_create_projects: false }

/** IdP group/role claim values mapped to tenant roles (tenant.manage_roles). */
export function RoleMappings(): JSX.Element {
  const queryClient = useQueryClient()
  const ids = { value: useId(), role: useId(), create: useId() }
  const [form, setForm] = useState<RoleMapping>(EMPTY)
  const mappingsQuery = useQuery({ queryKey: MAPPINGS_QUERY_KEY, queryFn: getRoleMappings })

  const refresh = () => void queryClient.invalidateQueries({ queryKey: MAPPINGS_QUERY_KEY })
  const saveMutation = useMutation({
    mutationFn: saveRoleMapping,
    onSuccess: () => {
      setForm(EMPTY)
      refresh()
    },
  })
  const deleteMutation = useMutation({ mutationFn: deleteRoleMapping, onSuccess: refresh })
  const mappings = mappingsQuery.data ?? []

  return (
    <section className="space-y-4" aria-labelledby="role-mappings-title">
      <div>
        <h3 id="role-mappings-title" className="text-lg font-semibold text-ink">
          Identity provider role mappings
        </h3>
        <p className="text-sm text-slate-600">
          A value of the token&apos;s groups or roles claim gives its holders a tenant role at their next request.
          Saving an existing value replaces its mapping.
        </p>
      </div>

      <form
        aria-label="Add or replace a role mapping"
        className="panel flex flex-wrap items-end gap-3 p-4"
        onSubmit={(event) => {
          event.preventDefault()
          if (!form.idp_value.trim() || saveMutation.isPending) return
          saveMutation.mutate({ ...form, idp_value: form.idp_value.trim() })
        }}
      >
        <div className="min-w-[14rem] flex-1">
          <label htmlFor={ids.value} className="block text-sm font-medium text-slate-700">
            IdP group or role
          </label>
          <input
            id={ids.value}
            value={form.idp_value}
            maxLength={500}
            onChange={(event) => setForm((prev) => ({ ...prev, idp_value: event.target.value }))}
            placeholder="/acme/inspectors"
            className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
          />
        </div>
        <div>
          <label htmlFor={ids.role} className="block text-sm font-medium text-slate-700">
            Tenant role
          </label>
          <select
            id={ids.role}
            value={form.tenant_role}
            onChange={(event) => setForm((prev) => ({ ...prev, tenant_role: event.target.value as TenantRole }))}
            className="mt-1 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm"
          >
            {TENANT_ROLES.map((role) => (
              <option key={role} value={role}>
                {tenantRoleLabel(role)}
              </option>
            ))}
          </select>
        </div>
        <label htmlFor={ids.create} className="flex items-center gap-2 pb-2 text-sm text-slate-700">
          <input
            id={ids.create}
            type="checkbox"
            checked={form.can_create_projects}
            onChange={(event) => setForm((prev) => ({ ...prev, can_create_projects: event.target.checked }))}
          />
          Can create projects
        </label>
        <button
          type="submit"
          disabled={!form.idp_value.trim() || saveMutation.isPending}
          className="rounded-lg bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-60"
        >
          {saveMutation.isPending ? 'Saving...' : 'Save mapping'}
        </button>
        {saveMutation.isError && (
          <p role="alert" className="w-full text-sm font-medium text-red-600">
            Unable to save the mapping. {getErrorMessage(saveMutation.error)}
          </p>
        )}
      </form>

      {mappingsQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load mappings. {getErrorMessage(mappingsQuery.error)}
        </p>
      )}
      {deleteMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to delete the mapping. {getErrorMessage(deleteMutation.error)}
        </p>
      )}
      {mappingsQuery.isSuccess && mappings.length === 0 && (
        <p className="panel p-4 text-sm text-slate-600">No mapping yet: tenant roles are set per user.</p>
      )}
      {mappings.length > 0 && (
        <div className="panel overflow-x-auto">
          <table className="min-w-full divide-y divide-slate-200 text-sm">
            <thead className="bg-slate-50">
              <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                <th className="px-4 py-3">IdP value</th>
                <th className="px-4 py-3">Tenant role</th>
                <th className="px-4 py-3">Can create projects</th>
                <th className="px-4 py-3">Created</th>
                <th className="px-4 py-3">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 bg-white text-slate-700">
              {mappings.map((mapping) => (
                <tr key={mapping.idp_value}>
                  <td className="px-4 py-3 font-mono text-xs">{mapping.idp_value}</td>
                  <td className="px-4 py-3">{tenantRoleLabel(mapping.tenant_role)}</td>
                  <td className="px-4 py-3">{mapping.can_create_projects ? 'Yes' : 'No'}</td>
                  <td className="px-4 py-3">{mapping.created_at ? new Date(mapping.created_at).toLocaleDateString() : ''}</td>
                  <td className="space-x-2 whitespace-nowrap px-4 py-3 text-right">
                    <button
                      type="button"
                      onClick={() => setForm({ idp_value: mapping.idp_value, tenant_role: mapping.tenant_role, can_create_projects: mapping.can_create_projects })}
                      aria-label={`Edit mapping ${mapping.idp_value}`}
                      className="rounded-md border border-slate-200 px-2 py-1 text-xs font-semibold text-slate-600 hover:text-ink"
                    >
                      Edit
                    </button>
                    <button
                      type="button"
                      disabled={deleteMutation.isPending}
                      onClick={() => {
                        if (window.confirm(`Delete the mapping of "${mapping.idp_value}"? Its holders fall back to member.`)) {
                          deleteMutation.mutate(mapping.idp_value)
                        }
                      }}
                      aria-label={`Delete mapping ${mapping.idp_value}`}
                      className="rounded-md border border-slate-200 px-2 py-1 text-xs font-semibold text-slate-600 hover:border-red-200 hover:text-red-700"
                    >
                      Delete
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
