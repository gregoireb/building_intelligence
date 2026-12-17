import type { MeAccess } from '../types'

/**
 * Whether a module is enabled for the active tenant (from `/me/access`).
 *
 * Unknown while access loads, and assumed enabled when the backend does not report modules, so
 * the UI never hides a feature by mistake; the backend answers 404 for a disabled module anyway.
 */
export function isModuleEnabled(access: MeAccess | undefined, key: string | undefined): boolean {
  if (!key || !access?.modules) return true
  return access.modules.includes(key)
}
