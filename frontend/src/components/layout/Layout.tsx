import { Link, Outlet } from 'react-router-dom'

const navItems = [
  { label: 'Projects', to: '/' },
  { label: 'Chat', to: '/chat' },
  { label: 'Carbon', to: '/carbon' },
]

export function Layout(): JSX.Element {
  return (
    <div className="min-h-screen">
      <div className="mx-auto grid min-h-screen max-w-7xl grid-cols-1 gap-4 p-4 md:grid-cols-[280px_1fr]">
        <aside className="panel p-4">
          <h1 className="text-lg font-bold text-ink">Building Intelligence</h1>
          <p className="mt-1 text-sm text-slate-600">Inspection Copilot</p>
          <nav className="mt-6 space-y-2">
            {navItems.map((item) => (
              <Link
                key={item.to}
                to={item.to}
                className="block rounded-xl px-3 py-2 text-sm font-medium text-slate-700 transition hover:bg-teal-50 hover:text-accent"
              >
                {item.label}
              </Link>
            ))}
          </nav>
          <button
            type="button"
            className="mt-6 w-full rounded-xl bg-accent px-3 py-2 text-sm font-semibold text-white shadow-sm transition hover:bg-teal-700"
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
