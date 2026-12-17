import { User, UserManager, WebStorageStateStore } from 'oidc-client-ts'

import { getLocalAccessToken, refreshLocalSession, signOutLocal } from './localAuth'
import { getLocalSession } from './session'

// Sign-in facade used by api.ts and the route guard. Modes (build time, VITE_AUTH_MODE):
// - `oidc`: Authorization Code + PKCE against any standards-compliant provider (Keycloak,
//   Microsoft Entra ID, ...). This module talks to the identity provider only.
// - `local`: password accounts of the API (localAuth.ts; backend calls stay in api.ts).
// - `both`: the /login page offers the password form and a "single sign-on" button.
// Disabled unless VITE_AUTH_ENABLED is "true" (development mode: the backend's dev user).

export type AuthMode = 'none' | 'oidc' | 'local' | 'both'

export function getAuthMode(): AuthMode {
  if (import.meta.env.VITE_AUTH_ENABLED !== 'true') return 'none'
  const mode = (import.meta.env.VITE_AUTH_MODE ?? '').trim().toLowerCase()
  if (mode === 'oidc' || mode === 'local' || mode === 'both') return mode
  return import.meta.env.VITE_OIDC_AUTHORITY ? 'oidc' : 'local'
}

export function isAuthEnabled(): boolean {
  return getAuthMode() !== 'none'
}

/** Whether this build offers the local password form. */
export function localSignInEnabled(): boolean {
  const mode = getAuthMode()
  return mode === 'local' || mode === 'both'
}

/** Whether this build offers single sign-on (OIDC). */
export function oidcSignInEnabled(): boolean {
  const mode = getAuthMode()
  return mode === 'oidc' || mode === 'both'
}

export const AUTH_CALLBACK_PATH = '/auth/callback'
export const LOGIN_PATH = '/login'
// In `both` mode, remembers (per tab) that the user chose single sign-on.
const PROVIDER_KEY = 'bi.auth.provider'

function usesOidcSession(): boolean {
  const mode = getAuthMode()
  if (mode === 'oidc') return true
  if (mode !== 'both' || getLocalSession()) return false
  return window.sessionStorage.getItem(PROVIDER_KEY) === 'oidc'
}

let manager: UserManager | null = null

function getManager(): UserManager {
  if (!manager) {
    const authority = import.meta.env.VITE_OIDC_AUTHORITY
    const clientId = import.meta.env.VITE_OIDC_CLIENT_ID
    if (!authority || !clientId) {
      throw new Error('VITE_OIDC_AUTHORITY and VITE_OIDC_CLIENT_ID are required when VITE_AUTH_ENABLED=true.')
    }
    manager = new UserManager({
      authority,
      client_id: clientId,
      redirect_uri: `${window.location.origin}${AUTH_CALLBACK_PATH}`,
      post_logout_redirect_uri: `${window.location.origin}/`,
      response_type: 'code',
      scope: import.meta.env.VITE_OIDC_SCOPE || 'openid profile email offline_access',
      // Renews the access token shortly before expiry using the refresh token.
      automaticSilentRenew: true,
      // Tokens live for the browser tab only.
      userStore: new WebStorageStateStore({ store: window.sessionStorage }),
    })
    manager.events.addSilentRenewError(() => {
      void manager?.removeUser()
    })
  }
  return manager
}

function isUsable(user: User | null): user is User {
  return Boolean(user && user.access_token && !user.expired)
}

/** Return the signed-in OIDC user, or null when there is none or the session has expired. */
export async function getSignedInUser(): Promise<User | null> {
  if (!oidcSignInEnabled()) return null
  const user = await getManager().getUser()
  return isUsable(user) ? user : null
}

/** Current access token, or null when auth is disabled or nobody is signed in. */
export async function getAccessToken(): Promise<string | null> {
  if (!isAuthEnabled()) return null
  if (!usesOidcSession()) return getLocalAccessToken()
  const user = await getSignedInUser()
  return user?.access_token ?? null
}

/** Try to obtain a fresh token without user interaction (refresh token). */
export async function renewToken(): Promise<string | null> {
  if (!isAuthEnabled()) return null
  if (!usesOidcSession()) {
    return localSignInEnabled() ? refreshLocalSession().catch(() => null) : null
  }
  try {
    const user = await getManager().signinSilent()
    return isUsable(user) ? user.access_token : null
  } catch {
    return null
  }
}

function currentLocation(): string {
  return `${window.location.pathname}${window.location.search}${window.location.hash}`
}

function safeReturnTo(returnTo: string): string {
  return returnTo.startsWith('/') && !returnTo.startsWith('//') && !returnTo.startsWith(AUTH_CALLBACK_PATH) &&
    !returnTo.startsWith(LOGIN_PATH)
    ? returnTo
    : '/'
}

/** URL of the local sign-in page that comes back to `returnTo`. */
export function loginPageUrl(returnTo: string = currentLocation()): string {
  const target = safeReturnTo(returnTo)
  return target === '/' ? LOGIN_PATH : `${LOGIN_PATH}?returnTo=${encodeURIComponent(target)}`
}

/** Redirect to the identity provider; the user comes back to `returnTo` after sign-in. */
export async function loginWithOidc(returnTo: string = currentLocation()): Promise<void> {
  if (getAuthMode() === 'both') window.sessionStorage.setItem(PROVIDER_KEY, 'oidc')
  await getManager().signinRedirect({ state: { returnTo: safeReturnTo(returnTo) } })
}

/** Start a sign-in: the identity provider (OIDC) or the local /login page. */
export async function login(returnTo: string = currentLocation()): Promise<void> {
  if (!usesOidcSession() && localSignInEnabled()) {
    if (window.location.pathname !== LOGIN_PATH) window.location.assign(loginPageUrl(returnTo))
    return
  }
  await loginWithOidc(returnTo)
}

export async function logout(): Promise<void> {
  if (!isAuthEnabled()) return
  if (!usesOidcSession()) {
    await signOutLocal().catch(() => undefined)
    window.location.assign(LOGIN_PATH)
    return
  }
  window.sessionStorage.removeItem(PROVIDER_KEY)
  const mgr = getManager()
  const user = await mgr.getUser()
  await mgr.removeUser()
  await mgr.signoutRedirect({ id_token_hint: user?.id_token })
}

let callbackPromise: Promise<string> | null = null

/**
 * Finish the redirect flow on the callback page and return the path to go back to.
 * Memoized so React StrictMode's double effect does not redeem the code twice.
 */
export function completeLogin(): Promise<string> {
  if (!callbackPromise) {
    callbackPromise = getManager()
      .signinRedirectCallback()
      .then((user) => {
        const state = user.state as { returnTo?: unknown } | undefined
        return typeof state?.returnTo === 'string' && state.returnTo.startsWith('/') ? state.returnTo : '/'
      })
  }
  return callbackPromise
}
