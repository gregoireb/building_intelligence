// Active tenant selection (ADR 0002 "Tenant resolution").
// The backend derives the tenant from the token; when the token asserts several tenants the
// `X-Tenant` header (a tenant slug) selects one. The choice is kept in localStorage so it
// survives reloads; api.ts reads it on every request.

const STORAGE_KEY = 'bi.activeTenant'

function readStorage(): string | null {
  try {
    return window.localStorage.getItem(STORAGE_KEY)
  } catch {
    return null
  }
}

/** Slug of the tenant selected by the user, or null to let the backend decide. */
export function getActiveTenant(): string | null {
  const value = readStorage()
  return value && value.trim() ? value : null
}

export function setActiveTenant(slug: string | null): void {
  try {
    if (slug) {
      window.localStorage.setItem(STORAGE_KEY, slug)
    } else {
      window.localStorage.removeItem(STORAGE_KEY)
    }
  } catch {
    // Storage unavailable (private mode): the selection only lasts for this page.
  }
}
