import { useEffect, useState, type ReactNode } from 'react'
import { Navigate, useLocation } from 'react-router-dom'

import { getAuthMode, getSignedInUser, login, loginPageUrl, oidcSignInEnabled } from '../../services/auth'
import { restoreLocalSession } from '../../services/localAuth'
import { getLocalSession } from '../../services/session'

interface RequireAuthProps {
  children: ReactNode
}

type GateState = 'checking' | 'ready' | 'login' | 'redirecting' | 'error'

/** Whether a session exists or can be restored: the in-memory local session, the refresh cookie
 * (local accounts) or the stored OIDC user. */
async function hasSession(): Promise<'ready' | 'login' | 'oidc-login'> {
  const mode = getAuthMode()
  if (mode === 'oidc') return (await getSignedInUser()) ? 'ready' : 'oidc-login'
  if (getLocalSession() || (await restoreLocalSession())) return 'ready'
  if (mode === 'both' && oidcSignInEnabled() && (await getSignedInUser())) return 'ready'
  return 'login'
}

/** Render children only for a signed-in user; send others to the sign-in (page or provider). */
export function RequireAuth({ children }: RequireAuthProps): JSX.Element {
  const location = useLocation()
  const enabled = getAuthMode() !== 'none'
  const [state, setState] = useState<GateState>(enabled ? 'checking' : 'ready')
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!enabled) return
    let cancelled = false
    hasSession()
      .then(async (result) => {
        if (cancelled) return
        if (result === 'ready') {
          setState('ready')
        } else if (result === 'login') {
          setState('login')
        } else {
          setState('redirecting')
          await login()
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return
        setError(err instanceof Error ? err.message : String(err))
        setState('error')
      })
    return () => {
      cancelled = true
    }
  }, [enabled])

  if (state === 'ready') {
    return <>{children}</>
  }
  if (state === 'login') {
    return <Navigate to={loginPageUrl(`${location.pathname}${location.search}`)} replace />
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
              onClick={() => window.location.reload()}
            >
              Try again
            </button>
          </>
        ) : (
          <p className="text-sm text-slate-600">{state === 'checking' ? 'Checking your session…' : 'Redirecting to sign-in…'}</p>
        )}
      </div>
    </div>
  )
}
