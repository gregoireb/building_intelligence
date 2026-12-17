import { Link, NavLink, Outlet, useLocation } from 'react-router-dom'

import { useAccess, useCan, useCurrentUser, useSwitchTenant } from '../../hooks/useAccess'
import { useSession } from '../../hooks/useSession'
import { getErrorMessage, getTenantSelection, isForbiddenError, isMfaRequiredError } from '../../services/api'
import { tenantRoleLabel } from '../../services/permissions'
import { TenantPicker } from '../tenancy/TenantPicker'
import { TenantSwitcher } from '../tenancy/TenantSwitcher'
import { UserMenu } from './UserMenu'

function navClass({ isActive }: { isActive: boolean }): string {
  return `block rounded-xl px-3 py-2 text-sm font-medium transition ${
    isActive ? 'bg-accent text-white' : 'text-slate-700 hover:bg-slate-100 hover:text-accent'
  }`
}

/** App shell: top bar (tenant, role, account), left navigation, page content. */
export function Layout(): JSX.Element {
  const user = useCurrentUser().data
  const accessQuery = useAccess()
  const access = accessQuery.data
  const can = useCan()
  const switchTenant = useSwitchTenant()
  const tenantChoices = getTenantSelection(accessQuery.error)
  const showAdmin = can('tenant.manage_users') || can('tenant.manage_settings') || can('audit.read')
  const { session, mfaRequired } = useSession()
  const onAccountPage = useLocation().pathname.startsWith('/account')
  const needsMfa = mfaRequired || isMfaRequiredError(accessQuery.error)

  function renderContent(): JSX.Element {
    // The account page only uses /api/v1/auth: it works before a tenant is reachable (MFA enrolment).
    if (onAccountPage && (needsMfa || accessQuery.isError)) {
      return <Outlet />
    }
    if (needsMfa && (accessQuery.isError || !access)) {
      return (
        <section role="alert" className="space-y-3 p-2">
          <h2 className="text-lg font-semibold text-ink">Two-factor authentication required</h2>
          <p className="text-sm text-slate-600">
            Your organization requires two-factor authentication. Set it up to access your workspace.
          </p>
          <Link to="/account" className="inline-block rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white">
            Set up two-factor authentication
          </Link>
        </section>
      )
    }
    if (tenantChoices) {
      return <TenantPicker tenants={tenantChoices} onSelect={(slug) => void switchTenant(slug)} />
    }
    if (accessQuery.isError) {
      return (
        <section role="alert" className="space-y-3 p-2">
          <h2 className="text-lg font-semibold text-ink">
            {isForbiddenError(accessQuery.error) ? 'No access to this workspace' : 'Unable to load your access'}
          </h2>
          <p className="text-sm text-slate-600">{getErrorMessage(accessQuery.error)}</p>
          {!isForbiddenError(accessQuery.error) && (
            <button
              type="button"
              className="rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white"
              onClick={() => void accessQuery.refetch()}
            >
              Retry
            </button>
          )}
        </section>
      )
    }
    if (!access) {
      return <p className="text-sm text-slate-600">Loading your workspace...</p>
    }
    return <Outlet />
  }

  return (
    <div className="min-h-screen">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-4 px-4 py-3">
          <div className="mr-auto">
            <p className="text-base font-bold text-ink">Building Intelligence</p>
            <p className="text-xs text-slate-500">Inspection Copilot</p>
          </div>
          {access && <TenantSwitcher current={access.tenant.slug} />}
          {access && (
            <span
              className="rounded-full bg-accentSoft px-2.5 py-1 text-xs font-semibold text-accent"
              title="Your role in this tenant"
            >
              {tenantRoleLabel(access.tenant_role)}
            </span>
          )}
          <UserMenu
            user={user}
            roleLabel={access ? tenantRoleLabel(access.tenant_role) : undefined}
            localAccount={Boolean(session) || user?.auth_method === 'local'}
          />
        </div>
      </header>
      <div className="mx-auto grid max-w-7xl grid-cols-1 gap-4 p-4 md:grid-cols-[220px_1fr]">
        <aside className="panel h-fit bg-white p-3">
          <nav aria-label="Main" className="space-y-1">
            <NavLink to="/" end className={navClass}>
              Projects
            </NavLink>
            {showAdmin && (
              <NavLink to="/admin" className={navClass}>
                Admin
              </NavLink>
            )}
          </nav>
        </aside>
        <main className="panel p-5 md:p-6">{renderContent()}</main>
      </div>
    </div>
  )
}
