import { MfaSettings } from '../components/auth/MfaSettings'
import { PasskeySettings } from '../components/auth/PasskeySettings'
import { PasswordChangeForm } from '../components/auth/PasswordChangeForm'
import { useCurrentUser } from '../hooks/useAccess'

/** Account security of a local (password) account: password and two-factor authentication. */
export function AccountSecurity(): JSX.Element {
  const user = useCurrentUser()
  if (user.isLoading) return <p className="text-sm text-slate-600">Loading…</p>
  if (user.data?.auth_method !== 'local') {
    return (
      <section className="space-y-2">
        <h1 className="text-xl font-semibold text-ink">Account security</h1>
        <p className="text-sm text-slate-600">
          Your password and two-factor authentication are managed by your organization&apos;s identity provider.
        </p>
      </section>
    )
  }
  return (
    <div className="space-y-8">
      <h1 className="text-xl font-semibold text-ink">Account security</h1>
      <MfaSettings />
      <PasskeySettings />
      <PasswordChangeForm />
    </div>
  )
}
