import { useState, type FormEvent } from 'react'

import { getErrorMessage } from '../../services/api'
import { FormError, inputClass, primaryButtonClass } from './AuthCard'

interface MfaCodeFormProps {
  /** Verify the code; reject to show the error. */
  onSubmit: (code: string) => Promise<void>
  onCancel?: () => void
  submitLabel?: string
}

/** Second sign-in step: a 6-digit authenticator code, or a recovery code. */
export function MfaCodeForm({ onSubmit, onCancel, submitLabel = 'Verify' }: MfaCodeFormProps): JSX.Element {
  const [useRecovery, setUseRecovery] = useState(false)
  const [code, setCode] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await onSubmit(code.trim())
    } catch (err) {
      setError(getErrorMessage(err, 'Verification failed. Please retry.'))
      setCode('')
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="space-y-4" onSubmit={(event) => void submit(event)} noValidate>
      <p className="text-sm text-slate-600">
        {useRecovery
          ? 'Enter one of the recovery codes you saved when you set up two-factor authentication. Each code works once.'
          : 'Enter the 6-digit code from your authenticator app.'}
      </p>
      <label className="block space-y-1 text-sm font-medium text-ink">
        <span>{useRecovery ? 'Recovery code' : 'Authentication code'}</span>
        <input
          className={inputClass}
          name={useRecovery ? 'recovery-code' : 'totp'}
          value={code}
          onChange={(event) => setCode(event.target.value)}
          autoComplete="one-time-code"
          inputMode={useRecovery ? 'text' : 'numeric'}
          pattern={useRecovery ? undefined : '[0-9 ]*'}
          maxLength={useRecovery ? 24 : 7}
          placeholder={useRecovery ? 'xxxx-xxxx-xxxx-xxxx' : '123456'}
          autoFocus
          required
        />
      </label>
      <FormError message={error} />
      <button type="submit" className={primaryButtonClass} disabled={busy || !code.trim()}>
        {busy ? 'Verifying…' : submitLabel}
      </button>
      <div className="flex justify-between text-sm">
        <button
          type="button"
          className="font-medium text-accent hover:underline"
          onClick={() => {
            setUseRecovery((value) => !value)
            setCode('')
            setError(null)
          }}
        >
          {useRecovery ? 'Use an authenticator code' : 'Use a recovery code'}
        </button>
        {onCancel && (
          <button type="button" className="text-slate-600 hover:underline" onClick={onCancel}>
            Start over
          </button>
        )}
      </div>
    </form>
  )
}
