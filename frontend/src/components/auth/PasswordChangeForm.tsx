import { useState, type FormEvent } from 'react'

import { getErrorMessage } from '../../services/api'
import { changePassword } from '../../services/localAuth'
import { FormError, inputClass } from './AuthCard'

/** Change the password of the signed-in local account (other sessions are signed out). */
export function PasswordChangeForm(): JSX.Element {
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [confirm, setConfirm] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [done, setDone] = useState(false)
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault()
    setDone(false)
    if (next !== confirm) {
      setError('The new passwords do not match.')
      return
    }
    setBusy(true)
    setError(null)
    try {
      await changePassword(current, next)
      setCurrent('')
      setNext('')
      setConfirm('')
      setDone(true)
    } catch (err) {
      setError(getErrorMessage(err, 'The password could not be changed.'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="space-y-3" aria-labelledby="password-title">
      <h2 id="password-title" className="text-lg font-semibold text-ink">
        Password
      </h2>
      <form className="max-w-md space-y-3" onSubmit={(event) => void submit(event)}>
        <label className="block space-y-1 text-sm font-medium text-ink">
          <span>Current password</span>
          <input
            className={inputClass}
            type="password"
            autoComplete="current-password"
            value={current}
            onChange={(event) => setCurrent(event.target.value)}
            required
          />
        </label>
        <label className="block space-y-1 text-sm font-medium text-ink">
          <span>New password</span>
          <input
            className={inputClass}
            type="password"
            autoComplete="new-password"
            value={next}
            onChange={(event) => setNext(event.target.value)}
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
        {done && (
          <p role="status" className="text-sm text-emerald-700">
            Password changed. Your other sessions were signed out.
          </p>
        )}
        <button
          type="submit"
          className="rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-60"
          disabled={busy || !current || !next || !confirm}
        >
          {busy ? 'Changing…' : 'Change password'}
        </button>
      </form>
    </section>
  )
}
