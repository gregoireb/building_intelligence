import { NavLink, useParams } from 'react-router-dom'

import { AuditLog } from '../components/Admin/AuditLog'
import { RoleMappings } from '../components/Admin/RoleMappings'
import { TenantSettingsForm } from '../components/Admin/TenantSettingsForm'
import { TenantCorpora } from '../components/Admin/TenantCorpora'
import { TenantModules } from '../components/Admin/TenantModules'
import { TenantUsers } from '../components/Admin/TenantUsers'
import { Forbidden, NotFound } from '../components/layout/StatusPage'
import { useAccess, useCan } from '../hooks/useAccess'

type Section = 'users' | 'role-mappings' | 'modules' | 'corpora' | 'audit' | 'tenant'

/** `module`: the section needs that module enabled for the tenant (ADR 0003). */
const SECTIONS: { id: Section; label: string; permission: string; module?: string }[] = [
  { id: 'users', label: 'Users', permission: 'tenant.manage_users' },
  { id: 'role-mappings', label: 'Role mappings', permission: 'tenant.manage_roles' },
  { id: 'modules', label: 'Modules', permission: 'tenant.manage_modules' },
  { id: 'corpora', label: 'Licensed corpora', permission: 'corpora.manage', module: 'corpora' },
  { id: 'audit', label: 'Audit log', permission: 'audit.read' },
  { id: 'tenant', label: 'Tenant', permission: 'tenant.manage_settings' },
]

/** Tenant administration: sections shown per permission (auditors only get the audit log). */
export function Admin(): JSX.Element {
  const can = useCan()
  const access = useAccess().data
  const { section } = useParams<{ section?: string }>()
  const allowed = SECTIONS.filter((item) => can(item.permission) && (!item.module || access?.modules?.includes(item.module)))
  const current = section ? SECTIONS.find((item) => item.id === section) : allowed[0]

  if (allowed.length === 0) {
    return <Forbidden />
  }
  if (!current) {
    return <NotFound />
  }
  if (!can(current.permission) || !allowed.includes(current)) {
    return <Forbidden />
  }

  return (
    <section className="space-y-5">
      <div>
        <p className="text-xs font-semibold uppercase tracking-[0.16em] text-slate-500">Administration</p>
        <h2 className="mt-1 text-2xl font-semibold text-ink">Tenant settings</h2>
      </div>
      <nav aria-label="Administration sections" className="flex flex-wrap gap-2">
        {allowed.map((item) => (
          <NavLink
            key={item.id}
            to={`/admin/${item.id}`}
            aria-current={item.id === current.id ? 'page' : undefined}
            className={`rounded-xl px-4 py-2 text-sm font-semibold ${
              item.id === current.id ? 'bg-accent text-white' : 'bg-slate-100 text-slate-700'
            }`}
          >
            {item.label}
          </NavLink>
        ))}
      </nav>
      {current.id === 'users' && <TenantUsers />}
      {current.id === 'role-mappings' && <RoleMappings />}
      {current.id === 'modules' && <TenantModules />}
      {current.id === 'corpora' && <TenantCorpora />}
      {current.id === 'audit' && <AuditLog />}
      {current.id === 'tenant' && <TenantSettingsForm />}
    </section>
  )
}
