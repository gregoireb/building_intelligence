import { useId } from 'react'

import { useAvailableTenants, useCurrentUser, useSwitchTenant } from '../../hooks/useAccess'

interface TenantSwitcherProps {
  /** Slug of the tenant the backend resolved for this session. */
  current: string
}

/** Tenant name in the top bar; a selector when the user's token grants several tenants. */
export function TenantSwitcher({ current }: TenantSwitcherProps): JSX.Element {
  const id = useId()
  const user = useCurrentUser().data
  const tenantsQuery = useAvailableTenants((user?.tenant_ids?.length ?? 0) > 1)
  const switchTenant = useSwitchTenant()
  const tenants = tenantsQuery.data ?? []

  if (tenants.length < 2) {
    return (
      <p className="text-sm text-slate-600">
        <span className="sr-only">Tenant: </span>
        <span className="font-medium text-ink">{current}</span>
      </p>
    )
  }

  return (
    <div className="flex items-center gap-2 text-sm">
      <label htmlFor={id} className="text-slate-600">
        Tenant
      </label>
      <select
        id={id}
        value={current}
        onChange={(event) => {
          if (event.target.value !== current) void switchTenant(event.target.value)
        }}
        className="rounded-lg border border-slate-200 bg-white px-2 py-1 text-sm font-medium text-ink"
      >
        {tenants.map((slug) => (
          <option key={slug} value={slug}>
            {slug}
          </option>
        ))}
      </select>
    </div>
  )
}
