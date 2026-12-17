import type { LocalUser, TokenResponse } from '../types'

// In-memory state of a local-account session (no HTTP here; flows live in localAuth.ts).
// The access token is never written to storage: a reload restores the session through the
// HttpOnly refresh cookie (POST /api/v1/auth/refresh).

export interface LocalSession {
  accessToken: string
  /** Epoch milliseconds when the access token expires. */
  expiresAt: number
  user: LocalUser
  tenants: { id: string; slug: string }[]
  amr: string[]
  /** A tenant requires MFA and this session has no second factor: enrol first. */
  mfaEnrollmentRequired: boolean
}

export interface SessionSnapshot {
  session: LocalSession | null
  /** An API call answered 403 `mfa_required` (tenant policy). */
  mfaRequired: boolean
}

type Listener = () => void

let snapshot: SessionSnapshot = { session: null, mfaRequired: false }
const listeners = new Set<Listener>()

function emit(next: SessionSnapshot): void {
  snapshot = next
  listeners.forEach((listener) => listener())
}

export function sessionFromTokenResponse(response: TokenResponse, now: number = Date.now()): LocalSession {
  return {
    accessToken: response.access_token,
    expiresAt: now + response.expires_in * 1000,
    user: response.user,
    tenants: response.tenants,
    amr: response.amr ?? ['pwd'],
    mfaEnrollmentRequired: Boolean(response.mfa_enrollment_required),
  }
}

export function getSessionSnapshot(): SessionSnapshot {
  return snapshot
}

export function getLocalSession(): LocalSession | null {
  return snapshot.session
}

export function setLocalSession(session: LocalSession | null): void {
  const mfaRequired = session ? session.mfaEnrollmentRequired : false
  emit({ session, mfaRequired })
}

export function setMfaRequired(required: boolean): void {
  if (snapshot.mfaRequired !== required) emit({ ...snapshot, mfaRequired: required })
}

/** For React's useSyncExternalStore. */
export function subscribeSession(listener: Listener): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/** Tests only. */
export function resetSessionStore(): void {
  emit({ session: null, mfaRequired: false })
}
