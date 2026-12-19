import { useState, type FormEvent } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { getErrorMessage, getMfaStatus, postMfaEnroll, postRecoveryCodes } from '../../services/api'
import { confirmMfaEnrollment, disableMfa } from '../../services/localAuth'
import type { MfaEnrollment } from '../../types'
import { FormError, inputClass, secondaryButtonClass } from './AuthCard'
import { QrCode } from './QrCode'
import { RecoveryCodes } from './RecoveryCodes'

export const MFA_STATUS_QUERY_KEY = ['mfa-status'] as const

type Step =
  | { kind: 'idle' }
  | { kind: 'password' }
  | { kind: 'scan'; enrollment: MfaEnrollment }
  | { kind: 'codes'; codes: string[] }
  | { kind: 'disable' }
  | { kind: 'regenerate' }

const primary = 'rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-60'

/** Two-factor authentication (TOTP) of the signed-in local account. */
export function MfaSettings(): JSX.Element {
  const queryClient = useQueryClient()
  const status = useQuery({ queryKey: MFA_STATUS_QUERY_KEY, queryFn: getMfaStatus })
  const [step, setStep] = useState<Step>({ kind: 'idle' })
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  function reset(next: Step = { kind: 'idle' }): void {
    setStep(next)
    setPassword('')
    setCode('')
    setError(null)
  }

  async function run(task: () => Promise<void>): Promise<void> {
    setBusy(true)
    setError(null)
    try {
      await task()
    } catch (err) {
      setError(getErrorMessage(err))
    } finally {
      setBusy(false)
    }
  }

  function refresh(): void {
    void queryClient.invalidateQueries({ queryKey: MFA_STATUS_QUERY_KEY })
    // A new session may unlock tenants whose policy requires MFA.
    void queryClient.invalidateQueries({ queryKey: ['access'] })
  }

  function onSubmit(event: FormEvent, task: () => Promise<void>): void {
    event.preventDefault()
    void run(task)
  }

  const data = status.data

  function body(): JSX.Element {
    if (step.kind === 'password') {
      return (
        <form
          className="max-w-md space-y-3"
          onSubmit={(event) =>
            onSubmit(event, async () => {
              const enrollment = await postMfaEnroll(password)
              reset({ kind: 'scan', enrollment })
            })
          }
        >
          <p className="text-sm text-slate-600">Confirm your password to set up an authenticator app.</p>
          <label className="block space-y-1 text-sm font-medium text-ink">
            <span>Current password</span>
            <input
              className={inputClass}
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              required
              autoFocus
            />
          </label>
          <FormError message={error} />
          <div className="flex gap-2">
            <button type="submit" className={primary} disabled={busy || !password}>
              Continue
            </button>
            <button type="button" className={secondaryButtonClass} onClick={() => reset()}>
              Cancel
            </button>
          </div>
        </form>
      )
    }
    if (step.kind === 'scan') {
      return (
        <form
          className="space-y-4"
          onSubmit={(event) =>
            onSubmit(event, async () => {
              const codes = await confirmMfaEnrollment(code.trim())
              reset({ kind: 'codes', codes })
              refresh()
            })
          }
        >
          <ol className="list-decimal space-y-1 pl-5 text-sm text-slate-700">
            <li>Scan this QR code with an authenticator app (Microsoft or Google Authenticator, 1Password, ...).</li>
            <li>Enter the 6-digit code the app shows to finish.</li>
          </ol>
          <div className="flex flex-wrap items-start gap-4">
            <QrCode value={step.enrollment.otpauth_uri} label="QR code for your authenticator app" />
            <div className="space-y-1 text-sm">
              <p className="text-slate-600">Cannot scan? Enter this key manually:</p>
              <code className="block break-all rounded-lg bg-slate-50 px-2 py-1 font-mono text-ink" aria-label="Setup key">
                {step.enrollment.secret.replace(/(.{4})/g, '$1 ').trim()}
              </code>
            </div>
          </div>
          <label className="block max-w-xs space-y-1 text-sm font-medium text-ink">
            <span>Authentication code</span>
            <input
              className={inputClass}
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={7}
              value={code}
              onChange={(event) => setCode(event.target.value)}
              required
            />
          </label>
          <FormError message={error} />
          <div className="flex gap-2">
            <button type="submit" className={primary} disabled={busy || !code.trim()}>
              Turn on two-factor authentication
            </button>
            <button type="button" className={secondaryButtonClass} onClick={() => reset()}>
              Cancel
            </button>
          </div>
        </form>
      )
    }
    if (step.kind === 'codes') {
      return <RecoveryCodes codes={step.codes} onDone={() => reset()} />
    }
    if (step.kind === 'disable') {
      return (
        <form
          className="max-w-md space-y-3"
          onSubmit={(event) =>
            onSubmit(event, async () => {
              await disableMfa(password, code.trim())
              reset()
              refresh()
            })
          }
        >
          <p className="text-sm text-slate-600">
            Turning off two-factor authentication signs out your other sessions. Organizations that require it will
            block your access until you turn it on again.
          </p>
          <label className="block space-y-1 text-sm font-medium text-ink">
            <span>Current password</span>
            <input
              className={inputClass}
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              required
            />
          </label>
          <label className="block space-y-1 text-sm font-medium text-ink">
            <span>Authentication or recovery code</span>
            <input
              className={inputClass}
              autoComplete="one-time-code"
              value={code}
              onChange={(event) => setCode(event.target.value)}
              required
            />
          </label>
          <FormError message={error} />
          <div className="flex gap-2">
            <button
              type="submit"
              className="rounded-xl bg-red-600 px-4 py-2 text-sm font-semibold text-white disabled:opacity-60"
              disabled={busy || !password || !code.trim()}
            >
              Turn off
            </button>
            <button type="button" className={secondaryButtonClass} onClick={() => reset()}>
              Cancel
            </button>
          </div>
        </form>
      )
    }
    if (step.kind === 'regenerate') {
      return (
        <form
          className="max-w-md space-y-3"
          onSubmit={(event) =>
            onSubmit(event, async () => {
              const codes = await postRecoveryCodes(code.trim())
              reset({ kind: 'codes', codes })
              refresh()
            })
          }
        >
          <p className="text-sm text-slate-600">
            New recovery codes replace the old ones. Enter a code from your authenticator app.
          </p>
          <label className="block space-y-1 text-sm font-medium text-ink">
            <span>Authentication code</span>
            <input
              className={inputClass}
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={7}
              value={code}
              onChange={(event) => setCode(event.target.value)}
              required
            />
          </label>
          <FormError message={error} />
          <div className="flex gap-2">
            <button type="submit" className={primary} disabled={busy || !code.trim()}>
              Generate new codes
            </button>
            <button type="button" className={secondaryButtonClass} onClick={() => reset()}>
              Cancel
            </button>
          </div>
        </form>
      )
    }
    if (status.isLoading) return <p className="text-sm text-slate-600">Loading…</p>
    if (status.isError || !data) {
      return <FormError message={getErrorMessage(status.error, 'Unable to load your two-factor settings.')} />
    }
    if (data.enabled) {
      return (
        <div className="space-y-3">
          <p className="text-sm text-emerald-700">Two-factor authentication is on.</p>
          <p className="text-sm text-slate-600">
            {data.recovery_codes_remaining} unused recovery code{data.recovery_codes_remaining === 1 ? '' : 's'} left.
          </p>
          <div className="flex flex-wrap gap-2">
            <button type="button" className={secondaryButtonClass} onClick={() => reset({ kind: 'regenerate' })}>
              New recovery codes
            </button>
            <button type="button" className={secondaryButtonClass} onClick={() => reset({ kind: 'disable' })}>
              Turn off
            </button>
          </div>
        </div>
      )
    }
    return (
      <div className="space-y-3">
        <p className="text-sm text-slate-600">
          Protect your account with a code from an authenticator app in addition to your password.
        </p>
        {data.pending && <p className="text-sm text-slate-600">A previous setup was not finished; start again.</p>}
        <button type="button" className={primary} onClick={() => reset({ kind: 'password' })}>
          Set up two-factor authentication
        </button>
      </div>
    )
  }

  return (
    <section className="space-y-3" aria-labelledby="mfa-title">
      <h2 id="mfa-title" className="text-lg font-semibold text-ink">
        Two-factor authentication
      </h2>
      {data && data.required_by_tenants.length > 0 && !data.enabled && (
        <p role="alert" className="rounded-lg bg-amber-50 px-3 py-2 text-sm text-amber-800">
          Your organization requires two-factor authentication ({data.required_by_tenants.join(', ')}). Set it up to
          continue.
        </p>
      )}
      {body()}
    </section>
  )
}
