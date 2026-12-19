import { useEffect, useId, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { ACCESS_QUERY_KEY, ME_QUERY_KEY, TENANTS_QUERY_KEY } from '../../hooks/useAccess'
import { getErrorMessage, getTenantSettings, renameTenant } from '../../services/api'

export const TENANT_SETTINGS_QUERY_KEY = ['tenant-settings'] as const
const MAX_NAME_LENGTH = 200

/** Display name of the active tenant (tenant.manage_settings). The slug never changes. */
export function TenantSettingsForm(): JSX.Element {
  const queryClient = useQueryClient()
  const nameId = useId()
  const settingsQuery = useQuery({ queryKey: TENANT_SETTINGS_QUERY_KEY, queryFn: getTenantSettings })
  const [name, setName] = useState('')
  const settings = settingsQuery.data

  useEffect(() => {
    if (settings) setName(settings.name)
  }, [settings])

  const renameMutation = useMutation({
    mutationFn: (newName: string) => renameTenant(newName),
    onSuccess: (updated) => {
      queryClient.setQueryData(TENANT_SETTINGS_QUERY_KEY, updated)
      // Names shown in the tenant switcher and picker.
      void queryClient.invalidateQueries({ queryKey: ME_QUERY_KEY })
      void queryClient.invalidateQueries({ queryKey: TENANTS_QUERY_KEY })
      void queryClient.invalidateQueries({ queryKey: ACCESS_QUERY_KEY })
    },
  })
  const trimmed = name.trim()
  const unchanged = settings ? trimmed === settings.name : true

  return (
    <section className="space-y-4" aria-labelledby="tenant-settings-title">
      <div>
        <h3 id="tenant-settings-title" className="text-lg font-semibold text-ink">
          Tenant
        </h3>
        <p className="text-sm text-slate-600">
          The display name appears in the tenant switcher of people who belong to several tenants.
        </p>
      </div>

      {settingsQuery.isLoading && <p className="text-sm text-slate-600">Loading tenant...</p>}
      {settingsQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load the tenant. {getErrorMessage(settingsQuery.error)}
        </p>
      )}

      {settings && (
        <form
          aria-label="Rename the tenant"
          className="panel flex flex-wrap items-end gap-3 p-4"
          onSubmit={(event) => {
            event.preventDefault()
            if (!trimmed || unchanged || renameMutation.isPending) return
            renameMutation.mutate(trimmed)
          }}
        >
          <div className="min-w-[16rem] flex-1">
            <label htmlFor={nameId} className="block text-sm font-medium text-slate-700">
              Display name
            </label>
            <input
              id={nameId}
              value={name}
              maxLength={MAX_NAME_LENGTH}
              required
              onChange={(event) => setName(event.target.value)}
              className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
            />
            <p className="mt-1 text-xs text-slate-500">
              Identifier: <span className="font-mono">{settings.slug}</span> (cannot be changed)
            </p>
          </div>
          <button
            type="submit"
            disabled={!trimmed || unchanged || renameMutation.isPending}
            className="rounded-lg bg-accent px-3 py-2 text-sm font-semibold text-white disabled:opacity-60"
          >
            {renameMutation.isPending ? 'Saving...' : 'Save'}
          </button>
        </form>
      )}
      {renameMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          {getErrorMessage(renameMutation.error)}
        </p>
      )}
      {renameMutation.isSuccess && !renameMutation.isPending && (
        <p role="status" className="text-sm text-emerald-700">
          Tenant renamed to {renameMutation.data.name}.
        </p>
      )}
    </section>
  )
}
