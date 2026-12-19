import { useState } from 'react'

import { tenantLabel } from '../../services/api'
import type { TenantOption } from '../../types'
import { Dialog } from '../ui/Dialog'

interface TenantPickerProps {
  tenants: TenantOption[]
  onSelect: (slug: string) => void
}

/** Shown when the backend asks which tenant to work in (400 tenant_selection_required). */
export function TenantPicker({ tenants, onSelect }: TenantPickerProps): JSX.Element {
  const [selected, setSelected] = useState(tenants[0]?.slug ?? '')

  return (
    <Dialog title="Choose a tenant" description="Your account has access to several tenants. Pick the one to work in; you can switch later from the top bar.">
      <form
        onSubmit={(event) => {
          event.preventDefault()
          if (selected) onSelect(selected)
        }}
      >
        <fieldset>
          <legend className="sr-only">Tenant</legend>
          <div className="space-y-2">
            {tenants.map((tenant) => (
              <label key={tenant.slug} className="flex items-center gap-2 rounded-lg border border-slate-200 px-3 py-2 text-sm">
                <input
                  type="radio"
                  name="tenant"
                  value={tenant.slug}
                  checked={selected === tenant.slug}
                  onChange={() => setSelected(tenant.slug)}
                />
                <span className="font-medium text-ink">{tenantLabel(tenant)}</span>
                {tenantLabel(tenant) !== tenant.slug && <span className="text-xs text-slate-500">{tenant.slug}</span>}
              </label>
            ))}
          </div>
        </fieldset>
        {tenants.length === 0 && (
          <p role="alert" className="text-sm text-red-600">No tenant is available for your account.</p>
        )}
        <div className="mt-5 flex justify-end">
          <button
            type="submit"
            disabled={!selected}
            className="rounded-lg bg-accent px-3 py-2 text-sm font-semibold text-white disabled:opacity-60"
          >
            Continue
          </button>
        </div>
      </form>
    </Dialog>
  )
}
