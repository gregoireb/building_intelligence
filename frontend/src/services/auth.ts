import { User, UserManager, WebStorageStateStore } from 'oidc-client-ts'

// OIDC Authorization Code + PKCE login against any standards-compliant provider
// (Keycloak, Microsoft Entra ID, ...). Disabled unless VITE_AUTH_ENABLED is "true".
// This module talks to the identity provider only; backend calls stay in api.ts.

export const authEnabled = import.meta.env.VITE_AUTH_ENABLED === 'true'

export const AUTH_CALLBACK_PATH = '/auth/callback'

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

/** Return the signed-in user, or null when there is none or the session has expired. */
export async function getSignedInUser(): Promise<User | null> {
  if (!authEnabled) return null
  const user = await getManager().getUser()
  return isUsable(user) ? user : null
}

/** Current access token, or null when auth is disabled or nobody is signed in. */
export async function getAccessToken(): Promise<string | null> {
  const user = await getSignedInUser()
  return user?.access_token ?? null
}

/** Try to obtain a fresh token without user interaction (refresh token). */
export async function renewToken(): Promise<string | null> {
  if (!authEnabled) return null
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

// TODO(local-accounts): the local password sign-in (local accounts API, branch feat/local-accounts)
// plugs in here: expose `loginWithPassword(email, password)` storing the session token, make
// `getAccessToken()` / `renewToken()` read it, and let `login()` route to the local sign-in page
// when no OIDC provider is configured. RequireAuth and api.ts only use the functions below.
/** Redirect to the identity provider; the user comes back to `returnTo` after sign-in. */
export async function login(returnTo: string = currentLocation()): Promise<void> {
  const target = returnTo.startsWith(AUTH_CALLBACK_PATH) ? '/' : returnTo
  await getManager().signinRedirect({ state: { returnTo: target } })
}

export async function logout(): Promise<void> {
  if (!authEnabled) return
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
