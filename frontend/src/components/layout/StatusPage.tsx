import type { ReactNode } from 'react'
import { Link } from 'react-router-dom'

interface StatusPageProps {
  title: string
  children: ReactNode
  /** Show a link back to the project list (default true). */
  backLink?: boolean
}

function StatusPage({ title, children, backLink = true }: StatusPageProps): JSX.Element {
  return (
    <section className="panel space-y-3 p-6 text-center" aria-labelledby="status-page-title">
      <h2 id="status-page-title" className="text-lg font-semibold text-ink">
        {title}
      </h2>
      <div className="text-sm text-slate-600">{children}</div>
      {backLink && (
        <Link to="/" className="inline-flex rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white">
          Back to projects
        </Link>
      )}
    </section>
  )
}

export function NotFound({ what = 'page' }: { what?: string }): JSX.Element {
  return <StatusPage title={`${what.charAt(0).toUpperCase()}${what.slice(1)} not found`}>
    <p>This {what} does not exist, has been deleted, or is not shared with you.</p>
  </StatusPage>
}

export function Forbidden({ message }: { message?: string }): JSX.Element {
  return (
    <StatusPage title="You don't have permission">
      <p>{message ?? 'Your role does not allow you to open this page. Ask a tenant admin if you need access.'}</p>
    </StatusPage>
  )
}
