import { useMemo, useState, type FormEvent } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'

import { AuthCard, FormError, inputClass, primaryButtonClass } from '../components/auth/AuthCard'
import { MfaCodeForm } from '../components/auth/MfaCodeForm'
import { getErrorMessage } from '../services/api'
import { afterSignInPath, tokenFromHash } from '../services/authNavigation'
import { acceptInvitation, completeMfaSignIn } from '../services/localAuth'
import type { MfaChallenge } from '../types'

/** Invitation link: choose a password (new account) or confirm the existing one, then sign in. */
export function AcceptInvitation(): JSX.Element {
  const navigate = useNavigate()
  const location = useLocation()
  const token = useMemo(() => tokenFromHash(location.hash), [location.hash])
  const [displayName, setDisplayName] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [challenge, setChallenge] = useState<MfaChallenge | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  if (!token) {
    return (
      <AuthCard title="Invalid invitation link">
        <p className="text-sm text-slate-600">Open the complete link from your invitation, or ask for a new one.</p>
        <Link to="/login" className="text-sm font-medium text-accent hover:underline">
          Go to sign-in
        </Link>
      </AuthCard>
    )
  }

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault()
    if (password !== confirm) {
      setError('The passwords do not match.')
      return
    }
    setBusy(true)
    setError(null)
    try {
      const outcome = await acceptInvitation(token as string, password, displayName.trim() || undefined)
      if (outcome.kind === 'mfa') {
        setChallenge(outcome.challenge)
      } else {
        // Drop the token from the address bar and history.
        navigate(afterSignInPath('/'), { replace: true })
      }
    } catch (err) {
      setError(getErrorMessage(err, 'The invitation could not be accepted.'))
    } finally {
      setBusy(false)
    }
  }

  if (challenge) {
    return (
      <AuthCard title="Two-factor authentication" subtitle="You joined the organization. Confirm it is you.">
        <MfaCodeForm
          onSubmit={async (code) => {
            await completeMfaSignIn(challenge.mfa_token, code)
            navigate(afterSignInPath('/'), { replace: true })
          }}
          onCancel={() => navigate('/login', { replace: true })}
        />
      </AuthCard>
    )
  }

  return (
    <AuthCard
      title="Accept your invitation"
      subtitle="Choose a password for your new account. If you already have an account with this email, enter its current password."
    >
      <form className="space-y-4" onSubmit={(event) => void submit(event)}>
        <label className="block space-y-1 text-sm font-medium text-ink">
          <span>Display name (optional)</span>
          <input
            className={inputClass}
            name="display_name"
            autoComplete="name"
            maxLength={200}
            value={displayName}
            onChange={(event) => setDisplayName(event.target.value)}
          />
        </label>
        <label className="block space-y-1 text-sm font-medium text-ink">
          <span>Password</span>
          <input
            className={inputClass}
            type="password"
            name="password"
            autoComplete="new-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            required
          />
        </label>
        <label className="block space-y-1 text-sm font-medium text-ink">
          <span>Confirm password</span>
          <input
            className={inputClass}
            type="password"
            name="confirm"
            autoComplete="new-password"
            value={confirm}
            onChange={(event) => setConfirm(event.target.value)}
            required
          />
        </label>
        <p className="text-xs text-slate-500">At least 12 characters. A passphrase of several words works well.</p>
        <FormError message={error} />
        <button type="submit" className={primaryButtonClass} disabled={busy || !password || !confirm}>
          {busy ? 'Joining…' : 'Join and sign in'}
        </button>
      </form>
    </AuthCard>
  )
}
