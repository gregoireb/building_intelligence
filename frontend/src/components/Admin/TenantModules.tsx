import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { ACCESS_QUERY_KEY } from '../../hooks/useAccess'
import { getErrorMessage, getModules, setModuleEnabled } from '../../services/api'
import type { ModuleInfo } from '../../types'

export const MODULES_QUERY_KEY = ['modules'] as const

/** Enable or disable the tenant's modules (tenant.manage_modules). Core modules cannot be turned off. */
export function TenantModules(): JSX.Element {
  const queryClient = useQueryClient()
  const modulesQuery = useQuery({ queryKey: MODULES_QUERY_KEY, queryFn: getModules })
  const toggleMutation = useMutation({
    mutationFn: ({ key, enabled }: { key: string; enabled: boolean }) => setModuleEnabled(key, enabled),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: MODULES_QUERY_KEY })
      // Project tabs follow the enabled modules listed in /me/access.
      void queryClient.invalidateQueries({ queryKey: ACCESS_QUERY_KEY })
    },
  })
  const modules = modulesQuery.data ?? []

  return (
    <section className="space-y-4" aria-labelledby="tenant-modules-title">
      <div>
        <h3 id="tenant-modules-title" className="text-lg font-semibold text-ink">
          Modules
        </h3>
        <p className="text-sm text-slate-600">
          A disabled module disappears for every user of the tenant (tabs, API and assistant tools). Its data is
          kept and comes back when the module is enabled again.
        </p>
      </div>

      {modulesQuery.isLoading && <p className="text-sm text-slate-600">Loading modules...</p>}
      {modulesQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load modules. {getErrorMessage(modulesQuery.error)}
        </p>
      )}
      {toggleMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          {getErrorMessage(toggleMutation.error)}
        </p>
      )}

      <ul className="space-y-3">
        {modules.map((module) => (
          <ModuleRow
            key={module.key}
            module={module}
            busy={toggleMutation.isPending}
            onToggle={(enabled) => toggleMutation.mutate({ key: module.key, enabled })}
          />
        ))}
      </ul>
    </section>
  )
}

function ModuleRow({
  module,
  busy,
  onToggle,
}: {
  module: ModuleInfo
  busy: boolean
  onToggle: (enabled: boolean) => void
}): JSX.Element {
  return (
    <li className="panel flex flex-wrap items-center justify-between gap-3 p-4">
      <div className="min-w-0 flex-1">
        <p className="font-semibold text-ink">
          {module.name} <span className="text-xs font-normal text-slate-500">v{module.version}</span>
        </p>
        <p className="text-sm text-slate-600">{module.description}</p>
      </div>
      {module.core ? (
        <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs font-semibold text-slate-700">Always on</span>
      ) : (
        <label className="flex items-center gap-2 text-sm font-medium text-slate-700">
          <input
            type="checkbox"
            role="switch"
            aria-label={`${module.name} module`}
            checked={module.enabled}
            disabled={busy}
            onChange={(event) => onToggle(event.target.checked)}
          />
          {module.enabled ? 'Enabled' : 'Disabled'}
        </label>
      )}
    </li>
  )
}
