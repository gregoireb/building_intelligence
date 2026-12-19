import { useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { deletePasskey, getErrorMessage, getMfaStatus, getPasskeys } from '../../services/api'
import { registerPasskey } from '../../services/localAuth'
import { formatSessionDate } from '../../services/sessions'
import { isWebAuthnSupported, passkeyErrorMessage } from '../../services/webauthn'
import type { Passkey } from '../../types'
import { FormError, inputClass, secondaryButtonClass } from './AuthCard'
import { MFA_STATUS_QUERY_KEY } from './MfaSettings'

export const PASSKEYS_QUERY_KEY = ['passkeys'] as const

const primary = 'rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-60'

type Step = { kind: 'idle' } | { kind: 'add' } | { kind: 'remove'; passkey: Passkey }

/** Passkeys (WebAuthn) of the signed-in local account: an additional second factor. */
export function PasskeySettings(): JSX.Element | null {
  const queryClient = useQueryClient()
  const status = useQuery({ queryKey: MFA_STATUS_QUERY_KEY, queryFn: getMfaStatus })
  const enabled = Boolean(status.data?.enabled)
  const list = useQuery({ queryKey: PASSKEYS_QUERY_KEY, queryFn: getPasskeys, enabled })
  const [step, setStep] = useState<Step>({ kind: 'idle' })
  const [password, setPassword] = useState('')
  const [name, setName] = useState('')

  function done(): void {
    setStep({ kind: 'idle' })
    setPassword('')
    setName('')
    void queryClient.invalidateQueries({ queryKey: PASSKEYS_QUERY_KEY })
    void queryClient.invalidateQueries({ queryKey: MFA_STATUS_QUERY_KEY })
  }

  const add = useMutation({ mutationFn: () => registerPasskey(password, name.trim() || 'Passkey'), onSuccess: done })
  const remove = useMutation({
    mutationFn: (passkeyId: string) => deletePasskey(passkeyId, password),
    onSuccess: done,
  })

  if (!status.data) return null
  const supported = isWebAuthnSupported()

  function submitAdd(event: FormEvent): void {
    event.preventDefault()
    add.mutate()
  }

  function submitRemove(event: FormEvent, passkey: Passkey): void {
    event.preventDefault()
    remove.mutate(passkey.id)
  }

  return (
    <section className="space-y-3" aria-labelledby="passkeys-title">
      <h2 id="passkeys-title" className="text-lg font-semibold text-ink">
        Passkeys
      </h2>
      {!enabled ? (
        <p className="text-sm text-slate-600">
          Set up an authenticator app first: passkeys are an additional, phishing-resistant second factor.
        </p>
      ) : (
        <>
          <p className="text-sm text-slate-600">
            Sign in with your device&apos;s screen lock or a security key instead of a code. Your authenticator app and
            recovery codes keep working.
          </p>
          {list.isError && <FormError message={getErrorMessage(list.error)} />}
          {list.data && list.data.length > 0 && (
            <ul className="divide-y divide-slate-100" aria-label="Your passkeys">
              {list.data.map((passkey) => (
                <li key={passkey.id} className="space-y-2 py-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="mr-auto">
                      <p className="text-sm font-medium text-ink">{passkey.name}</p>
                      <p className="text-xs text-slate-500">
                        {passkey.backed_up ? 'Synced passkey' : 'Device-bound key'} · added{' '}
                        {formatSessionDate(passkey.created_at)}
                        {passkey.last_used_at && ` · last used ${formatSessionDate(passkey.last_used_at)}`}
                      </p>
                    </div>
                    <button
                      type="button"
                      className={secondaryButtonClass}
                      onClick={() => {
                        setPassword('')
                        setStep({ kind: 'remove', passkey })
                      }}
                      aria-label={`Remove passkey ${passkey.name}`}
                    >
                      Remove
                    </button>
                  </div>
                  {step.kind === 'remove' && step.passkey.id === passkey.id && (
                    <form className="max-w-md space-y-2" onSubmit={(event) => submitRemove(event, passkey)}>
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
                      <FormError message={remove.isError ? getErrorMessage(remove.error) : null} />
                      <div className="flex gap-2">
                        <button type="submit" className={primary} disabled={remove.isPending || !password}>
                          Remove passkey
                        </button>
                        <button type="button" className={secondaryButtonClass} onClick={() => setStep({ kind: 'idle' })}>
                          Cancel
                        </button>
                      </div>
                    </form>
                  )}
                </li>
              ))}
            </ul>
          )}
          {!supported && <p className="text-sm text-slate-600">This browser does not support passkeys.</p>}
          {supported && step.kind !== 'add' && (
            <button type="button" className={primary} onClick={() => setStep({ kind: 'add' })}>
              Add a passkey
            </button>
          )}
          {supported && step.kind === 'add' && (
            <form className="max-w-md space-y-3" onSubmit={submitAdd}>
              <label className="block space-y-1 text-sm font-medium text-ink">
                <span>Name</span>
                <input
                  className={inputClass}
                  value={name}
                  maxLength={100}
                  placeholder="e.g. Work laptop"
                  onChange={(event) => setName(event.target.value)}
                />
              </label>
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
              <FormError message={add.isError ? passkeyErrorMessage(add.error, 'The passkey could not be added.') : null} />
              <div className="flex gap-2">
                <button type="submit" className={primary} disabled={add.isPending || !password}>
                  {add.isPending ? 'Waiting for the passkey…' : 'Create passkey'}
                </button>
                <button type="button" className={secondaryButtonClass} onClick={() => setStep({ kind: 'idle' })}>
                  Cancel
                </button>
              </div>
            </form>
          )}
        </>
      )}
    </section>
  )
}
