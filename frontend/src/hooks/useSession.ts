import { useSyncExternalStore } from 'react'

import { getSessionSnapshot, subscribeSession, type SessionSnapshot } from '../services/session'

/** The local-account session (null for OIDC and development mode) and the MFA-required flag. */
export function useSession(): SessionSnapshot {
  return useSyncExternalStore(subscribeSession, getSessionSnapshot, getSessionSnapshot)
}
