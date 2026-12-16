import { useEffect, useState, type ReactNode } from 'react'

import { authEnabled, getSignedInUser, login } from '../../services/auth'

interface RequireAuthProps {
  children: ReactNode
}

type GateState = 'checking' | 'ready' | 'redirecting' | 'error'

/** Render children only for a signed-in user; start the OIDC login otherwise. */
export function RequireAuth({ children }: RequireAuthProps): JSX.Element {
  const [state, setState] = useState<GateState>(authEnabled ? 'checking' : 'ready')
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!authEnabled) return
    let cancelled = false
    getSignedInUser()
      .then(async (user) => {
        if (cancelled) return
        if (user) {
          setState('ready')
          return
        }
        setState('redirecting')
        await login()
      })
      .catch((err: unknown) => {
        if (cancelled) return
        setError(err instanceof Error ? err.message : String(err))
        setState('error')
      })
    return () => {
      cancelled = true
    }
  }, [])

  if (state === 'ready') {
    return <>{children}</>
  }

  return (
    <div className="flex min-h-screen items-center justify-center p-6">
      <div className="panel max-w-md space-y-3 bg-white p-6 text-center">
        {state === 'error' ? (
          <>
            <p className="text-sm font-semibold text-ink">Sign-in is unavailable.</p>
            <p className="text-sm text-slate-600">{error}</p>
            <button
              type="button"
              className="rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white"
              onClick={() => void login()}
            >
              Try again
            </button>
          </>
        ) : (
          <p className="text-sm text-slate-600">Redirecting to sign-in…</p>
        )}
      </div>
    </div>
  )
}
