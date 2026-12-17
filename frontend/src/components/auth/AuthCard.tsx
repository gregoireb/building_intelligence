import type { ReactNode } from 'react'

interface AuthCardProps {
  title: string
  subtitle?: string
  children: ReactNode
}

/** Centered card of the pre-login pages (sign-in, invitation, password reset). */
export function AuthCard({ title, subtitle, children }: AuthCardProps): JSX.Element {
  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-50 p-6">
      <main className="panel w-full max-w-md space-y-5 bg-white p-6">
        <header className="space-y-1">
          <p className="text-xs font-semibold uppercase tracking-wide text-accent">Building Intelligence</p>
          <h1 className="text-xl font-semibold text-ink">{title}</h1>
          {subtitle && <p className="text-sm text-slate-600">{subtitle}</p>}
        </header>
        {children}
      </main>
    </div>
  )
}

export const inputClass =
  'w-full rounded-xl border border-slate-300 px-3 py-2 text-sm text-ink focus:border-accent focus:outline-none focus:ring-2 focus:ring-accentSoft'
export const primaryButtonClass =
  'w-full rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white hover:bg-accentDark disabled:cursor-not-allowed disabled:opacity-60'
export const secondaryButtonClass =
  'rounded-xl border border-slate-200 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-60'

/** Inline error announced to screen readers. */
export function FormError({ message }: { message: string | null }): JSX.Element | null {
  if (!message) return null
  return (
    <p role="alert" className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-700">
      {message}
    </p>
  )
}
