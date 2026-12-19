import { isAxiosError } from 'axios'

import type { LoginResult, MfaChallenge, Passkey, TokenResponse } from '../types'
import {
  postInvitationAccept,
  postLogin,
  postLoginMfa,
  postLoginWebauthn,
  postPasskey,
  postPasskeyOptions,
  postLogout,
  postMfaConfirm,
  postMfaDisable,
  postPasswordChange,
  postRefresh,
} from './api'
import { getLocalSession, sessionFromTokenResponse, setLocalSession } from './session'
import { createPasskey, getPasskeyAssertion, isWebAuthnSupported } from './webauthn'

// Local-account session flows (docs/authentication.md#local-accounts):
// - the access token lives in memory only (session.ts); the refresh token is an HttpOnly cookie;
// - on page load `restoreLocalSession()` calls POST /refresh; on a 401 api.ts calls
//   `refreshLocalSession()` and replays the request once;
// - refreshes are single-flight: one in flight per tab, serialized across tabs with the Web
//   Locks API. Two concurrent refreshes would present the same (rotating) token and the second
//   one would be treated as reuse, which ends the session;
// - the access token is renewed shortly before it expires; logout is broadcast to other tabs.

export type SignInOutcome = { kind: 'signed-in' } | { kind: 'mfa'; challenge: MfaChallenge }

const REFRESH_LOCK = 'bi-local-auth-refresh'
const CHANNEL = 'bi-local-auth'
// Renew this long before the access token expires.
const RENEW_MARGIN_MS = 60_000

let inflight: Promise<string | null> | null = null
let renewTimer: ReturnType<typeof setTimeout> | null = null
let channel: BroadcastChannel | null = null

function getChannel(): BroadcastChannel | null {
  if (channel || typeof BroadcastChannel === 'undefined') return channel
  channel = new BroadcastChannel(CHANNEL)
  channel.onmessage = (event: MessageEvent<{ type?: string }>) => {
    if (event.data?.type === 'logout') clearSession()
  }
  return channel
}

function clearSession(): void {
  if (renewTimer) clearTimeout(renewTimer)
  renewTimer = null
  setLocalSession(null)
}

function scheduleRenewal(expiresAt: number): void {
  if (renewTimer) clearTimeout(renewTimer)
  const delay = Math.max(expiresAt - Date.now() - RENEW_MARGIN_MS, 5_000)
  renewTimer = setTimeout(() => {
    void refreshLocalSession().catch(() => undefined)
  }, delay)
}

/** Store a token response as the current session (and plan its renewal). */
export function acceptTokenResponse(response: TokenResponse): void {
  const session = sessionFromTokenResponse(response)
  setLocalSession(session)
  scheduleRenewal(session.expiresAt)
  getChannel()
}

function isChallenge(result: LoginResult): result is MfaChallenge {
  return 'mfa_required' in result && result.mfa_required === true
}

function outcome(result: LoginResult): SignInOutcome {
  if (isChallenge(result)) return { kind: 'mfa', challenge: result }
  acceptTokenResponse(result)
  return { kind: 'signed-in' }
}

/** Email + password. Accounts with MFA get a challenge to complete with `completeMfaSignIn`. */
export async function signInWithPassword(email: string, password: string): Promise<SignInOutcome> {
  return outcome(await postLogin(email, password))
}

/** Second step: a TOTP or recovery code for the challenge. */
export async function completeMfaSignIn(mfaToken: string, code: string): Promise<void> {
  acceptTokenResponse(await postLoginMfa(mfaToken, code))
}

/** Whether a challenge can be completed with a passkey in this browser. */
export function canUsePasskey(challenge: MfaChallenge): boolean {
  return challenge.methods.includes('webauthn') && Boolean(challenge.webauthn_options) && isWebAuthnSupported()
}

/** Second step with a passkey: the browser signs the challenge's options. */
export async function completePasskeySignIn(challenge: MfaChallenge): Promise<void> {
  if (!challenge.webauthn_options) throw new Error('This account has no passkey.')
  const assertion = await getPasskeyAssertion(challenge.webauthn_options)
  acceptTokenResponse(await postLoginWebauthn(challenge.mfa_token, assertion))
}

/** Register a passkey: options (password re-authentication), browser ceremony, attestation. */
export async function registerPasskey(password: string, name: string): Promise<Passkey> {
  const { options, registration_token: token } = await postPasskeyOptions(password)
  const credential = await createPasskey(options)
  return postPasskey(token, credential, name)
}

export async function acceptInvitation(token: string, password: string, displayName?: string): Promise<SignInOutcome> {
  return outcome(await postInvitationAccept(token, password, displayName))
}

async function withRefreshLock<T>(task: () => Promise<T>): Promise<T> {
  const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined
  if (locks?.request) {
    return locks.request(REFRESH_LOCK, task) as Promise<T>
  }
  return task()
}

async function doRefresh(): Promise<string | null> {
  try {
    const response = await postRefresh()
    acceptTokenResponse(response)
    return response.access_token
  } catch (error) {
    if (isAxiosError(error) && error.response && [400, 401, 403, 404].includes(error.response.status)) {
      clearSession()
      return null
    }
    throw error
  }
}

/**
 * Rotate the refresh cookie for a new access token (null when the session is over).
 * Single-flight: concurrent callers share one request.
 */
export function refreshLocalSession(): Promise<string | null> {
  if (!inflight) {
    inflight = withRefreshLock(doRefresh).finally(() => {
      inflight = null
    })
  }
  return inflight
}

/** On page load: true when the refresh cookie restored a session. */
export async function restoreLocalSession(): Promise<boolean> {
  if (getLocalSession()) return true
  return (await refreshLocalSession()) !== null
}

/** The access token, renewed first when it is (almost) expired; null without a session. */
export async function getLocalAccessToken(): Promise<string | null> {
  const session = getLocalSession()
  if (!session) return null
  if (session.expiresAt - Date.now() > 5_000) return session.accessToken
  return refreshLocalSession()
}

export async function signOutLocal(): Promise<void> {
  try {
    await postLogout()
  } finally {
    clearSession()
    getChannel()?.postMessage({ type: 'logout' })
  }
}

export async function changePassword(currentPassword: string, newPassword: string): Promise<void> {
  acceptTokenResponse(await postPasswordChange(currentPassword, newPassword))
}

/** Activate MFA; the backend ends other sessions and returns a new one plus the recovery codes. */
export async function confirmMfaEnrollment(code: string): Promise<string[]> {
  const response = await postMfaConfirm(code)
  acceptTokenResponse(response)
  return response.recovery_codes
}

export async function disableMfa(password: string, code: string): Promise<void> {
  acceptTokenResponse(await postMfaDisable(password, code))
}

/** Tests only. */
export function resetLocalAuthForTests(): void {
  inflight = null
  clearSession()
}
