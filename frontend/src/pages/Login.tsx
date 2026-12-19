import { useState, type FormEvent } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'

import { AuthCard, FormError, inputClass, primaryButtonClass, secondaryButtonClass } from '../components/auth/AuthCard'
import { MfaCodeForm } from '../components/auth/MfaCodeForm'
import { getErrorMessage } from '../services/api'
import { localSignInEnabled, loginWithOidc, oidcSignInEnabled } from '../services/auth'
import { afterSignInPath } from '../services/authNavigation'
import { passkeyErrorMessage } from '../services/webauthn'
import { canUsePasskey, completeMfaSignIn, completePasskeySignIn, signInWithPassword } from '../services/localAuth'
import type { MfaChallenge } from '../types'

/** Sign-in page: email + password, then the second factor when the account has MFA. */
export function Login(): JSX.Element {
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const returnTo = params.get('returnTo')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [challenge, setChallenge] = useState<MfaChallenge | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      const outcome = await signInWithPassword(email.trim(), password)
      setPassword('')
      if (outcome.kind === 'mfa') {
        setChallenge(outcome.challenge)
      } else {
        navigate(afterSignInPath(returnTo), { replace: true })
      }
    } catch (err) {
      setError(getErrorMessage(err, 'Sign-in failed. Please retry.'))
    } finally {
      setBusy(false)
    }
  }

  async function signInWithPasskey(current: MfaChallenge): Promise<void> {
    setBusy(true)
    setError(null)
    try {
      await completePasskeySignIn(current)
      navigate(afterSignInPath(returnTo), { replace: true })
    } catch (err) {
      setError(passkeyErrorMessage(err, 'The passkey was not accepted. Use your authenticator app or sign in again.'))
    } finally {
      setBusy(false)
    }
  }

  if (challenge) {
    return (
      <AuthCard title="Two-factor authentication" subtitle={email.trim()}>
        {canUsePasskey(challenge) && (
          <div className="mb-4 space-y-2 border-b border-slate-100 pb-4">
            <button
              type="button"
              className={primaryButtonClass}
              disabled={busy}
              onClick={() => void signInWithPasskey(challenge)}
            >
              {busy ? 'Waiting for the passkey…' : 'Use a passkey'}
            </button>
            <FormError message={error} />
            <p className="text-xs text-slate-500">Or enter a code from your authenticator app:</p>
          </div>
        )}
        <MfaCodeForm
          onSubmit={async (code) => {
            await completeMfaSignIn(challenge.mfa_token, code)
            navigate(afterSignInPath(returnTo), { replace: true })
          }}
          onCancel={() => {
            setChallenge(null)
            setError(null)
          }}
        />
      </AuthCard>
    )
  }

  return (
    <AuthCard title="Sign in">
      {localSignInEnabled() && (
        <form className="space-y-4" onSubmit={(event) => void submit(event)}>
          <label className="block space-y-1 text-sm font-medium text-ink">
            <span>Email</span>
            <input
              className={inputClass}
              type="email"
              name="email"
              autoComplete="username"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              required
              autoFocus
            />
          </label>
          <label className="block space-y-1 text-sm font-medium text-ink">
            <span>Password</span>
            <input
              className={inputClass}
              type="password"
              name="password"
              autoComplete="current-password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              required
            />
          </label>
          <FormError message={error} />
          <button type="submit" className={primaryButtonClass} disabled={busy || !email.trim() || !password}>
            {busy ? 'Signing in…' : 'Sign in'}
          </button>
          <p className="text-center text-sm">
            <Link to="/auth/forgot-password" className="font-medium text-accent hover:underline">
              Forgot your password?
            </Link>
          </p>
        </form>
      )}
      {oidcSignInEnabled() && (
        <div className="space-y-2 border-t border-slate-100 pt-4">
          <button
            type="button"
            className={`${secondaryButtonClass} w-full`}
            onClick={() => void loginWithOidc(afterSignInPath(returnTo))}
          >
            Sign in with single sign-on
          </button>
        </div>
      )}
    </AuthCard>
  )
}
