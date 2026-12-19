import { getLocalSession } from './session'

/** Where to go after sign-in: `returnTo` (same-origin paths only), or the MFA enrolment page
 * when a tenant requires MFA and the new session has none. */
export function afterSignInPath(returnTo: string | null): string {
  if (getLocalSession()?.mfaEnrollmentRequired) return '/account?mfa=required'
  return returnTo && returnTo.startsWith('/') && !returnTo.startsWith('//') && !returnTo.startsWith('/login')
    ? returnTo
    : '/'
}

/** One-time token from a link's fragment (`#token=...`): never sent to servers or logs. */
export function tokenFromHash(hash: string): string | null {
  const value = new URLSearchParams(hash.replace(/^#/, '')).get('token')
  return value && value.trim() ? value.trim() : null
}
