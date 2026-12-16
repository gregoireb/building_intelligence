import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'

import { completeLogin, login } from '../services/auth'

/** Landing page of the OIDC redirect: exchanges the code, then returns to the original page. */
export function AuthCallback(): JSX.Element {
  const navigate = useNavigate()
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    completeLogin()
      .then((returnTo) => navigate(returnTo, { replace: true }))
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))
  }, [navigate])

  return (
    <div className="flex min-h-screen items-center justify-center p-6">
      <div className="panel max-w-md space-y-3 bg-white p-6 text-center">
        {error ? (
          <>
            <p className="text-sm font-semibold text-ink">Sign-in failed.</p>
            <p className="text-sm text-slate-600">{error}</p>
            <button
              type="button"
              className="rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white"
              onClick={() => void login('/')}
            >
              Sign in again
            </button>
          </>
        ) : (
          <p className="text-sm text-slate-600">Completing sign-in…</p>
        )}
      </div>
    </div>
  )
}
