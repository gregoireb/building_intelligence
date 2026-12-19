import { useMemo, useState, type FormEvent } from 'react'
import { Link, useLocation } from 'react-router-dom'

import { AuthCard, FormError, inputClass, primaryButtonClass } from '../components/auth/AuthCard'
import { getErrorMessage, postPasswordReset, postPasswordResetRequest } from '../services/api'
import { tokenFromHash } from '../services/authNavigation'

/** "Forgot your password?": asks for a reset link (always the same answer: no account probing). */
export function ForgotPassword(): JSX.Element {
  const [email, setEmail] = useState('')
  const [sent, setSent] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await postPasswordResetRequest(email.trim())
      setSent(true)
    } catch (err) {
      setError(getErrorMessage(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <AuthCard title="Reset your password">
      {sent ? (
        <p role="status" className="text-sm text-slate-700">
          If an account exists for {email.trim()}, a reset link is on its way. It expires in 30 minutes.
        </p>
      ) : (
        <form className="space-y-4" onSubmit={(event) => void submit(event)}>
          <label className="block space-y-1 text-sm font-medium text-ink">
            <span>Email</span>
            <input
              className={inputClass}
              type="email"
              autoComplete="username"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              required
              autoFocus
            />
          </label>
          <FormError message={error} />
          <button type="submit" className={primaryButtonClass} disabled={busy || !email.trim()}>
            Send the reset link
          </button>
        </form>
      )}
      <Link to="/login" className="block text-center text-sm font-medium text-accent hover:underline">
        Back to sign-in
      </Link>
    </AuthCard>
  )
}

/** Reset link (`#token=...`): set a new password; every session ends. */
export function ResetPassword(): JSX.Element {
  const location = useLocation()
  const token = useMemo(() => tokenFromHash(location.hash), [location.hash])
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [done, setDone] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault()
    if (password !== confirm) {
      setError('The passwords do not match.')
      return
    }
    setBusy(true)
    setError(null)
    try {
      await postPasswordReset(token as string, password)
      setDone(true)
      window.history.replaceState(null, '', location.pathname)
    } catch (err) {
      setError(getErrorMessage(err, 'The password could not be reset.'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <AuthCard title="Choose a new password">
      {!token ? (
        <p className="text-sm text-slate-600">This link is incomplete. Request a new one from the sign-in page.</p>
      ) : done ? (
        <p role="status" className="text-sm text-slate-700">
          Your password was changed and every session was signed out.
        </p>
      ) : (
        <form className="space-y-4" onSubmit={(event) => void submit(event)}>
          <label className="block space-y-1 text-sm font-medium text-ink">
            <span>New password</span>
            <input
              className={inputClass}
              type="password"
              autoComplete="new-password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              required
            />
          </label>
          <label className="block space-y-1 text-sm font-medium text-ink">
            <span>Confirm new password</span>
            <input
              className={inputClass}
              type="password"
              autoComplete="new-password"
              value={confirm}
              onChange={(event) => setConfirm(event.target.value)}
              required
            />
          </label>
          <FormError message={error} />
          <button type="submit" className={primaryButtonClass} disabled={busy || !password || !confirm}>
            Set the new password
          </button>
        </form>
      )}
      <Link to="/login" className="block text-center text-sm font-medium text-accent hover:underline">
        Go to sign-in
      </Link>
    </AuthCard>
  )
}
