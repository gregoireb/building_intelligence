import { useQuery } from '@tanstack/react-query'
import { NavLink, Outlet, useNavigate } from 'react-router-dom'

import { getCurrentUser } from '../../services/api'
import { authEnabled, logout } from '../../services/auth'

const navItems = [
  { label: 'Projects', to: '/' },
]

export function Layout(): JSX.Element {
  const navigate = useNavigate()
  const meQuery = useQuery({ queryKey: ['me'], queryFn: getCurrentUser, staleTime: 5 * 60 * 1000 })
  const user = meQuery.data

  return (
    <div className="min-h-screen">
      <div className="mx-auto grid min-h-screen max-w-7xl grid-cols-1 gap-4 p-4 md:grid-cols-[280px_1fr]">
        <aside className="panel bg-white p-4">
          <h1 className="text-lg font-bold text-ink">Building Intelligence</h1>
          <p className="mt-1 text-sm text-slate-600">Inspection Copilot</p>
          <nav className="mt-6 space-y-2">
            {navItems.map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                end
                className={({ isActive }) =>
                  `block rounded-xl px-3 py-2 text-sm font-medium transition ${
                    isActive ? 'bg-accent text-white' : 'text-slate-700 hover:bg-slate-100 hover:text-accent'
                  }`
                }
              >
                {item.label}
              </NavLink>
            ))}
          </nav>
          <button
            type="button"
            className="mt-6 w-full rounded-xl bg-accent px-3 py-2 text-sm font-semibold text-white shadow-sm transition hover:bg-accentDark"
            onClick={() => navigate('/')}
          >
            + New Project
          </button>
          {user && (
            <div className="mt-6 border-t border-slate-200 pt-4 text-sm">
              <p className="font-medium text-ink">{user.name || user.preferred_username || user.sub}</p>
              {user.email && <p className="truncate text-slate-600">{user.email}</p>}
              {authEnabled && (
                <button
                  type="button"
                  className="mt-3 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100"
                  onClick={() => void logout()}
                >
                  Sign out
                </button>
              )}
            </div>
          )}
        </aside>
        <main className="panel p-5 md:p-6">
          <Outlet />
        </main>
      </div>
    </div>
  )
}
