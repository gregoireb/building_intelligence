import { NavLink, Outlet, useNavigate } from 'react-router-dom'

const navItems = [
  { label: 'Projects', to: '/' },
]

export function Layout(): JSX.Element {
  const navigate = useNavigate()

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
        </aside>
        <main className="panel p-5 md:p-6">
          <Outlet />
        </main>
      </div>
    </div>
  )
}
