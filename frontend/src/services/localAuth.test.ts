import { AxiosError, AxiosHeaders, type AxiosAdapter, type InternalAxiosRequestConfig } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { api, getProjects } from './api'
import { getAuthMode, getAccessToken, loginPageUrl } from './auth'
import { afterSignInPath, tokenFromHash } from './authNavigation'
import {
  completeMfaSignIn,
  refreshLocalSession,
  resetLocalAuthForTests,
  restoreLocalSession,
  signInWithPassword,
  signOutLocal,
} from './localAuth'
import { getLocalSession, getSessionSnapshot } from './session'

type Reply = { status: number; data?: unknown }
type Handler = (config: InternalAxiosRequestConfig) => Reply | Promise<Reply>

let seen: InternalAxiosRequestConfig[] = []
const originalAdapter = api.defaults.adapter

function respondWith(handler: Handler): void {
  const adapter: AxiosAdapter = async (config) => {
    seen.push(config)
    const { status, data } = await handler(config)
    const response = { status, data, statusText: String(status), headers: {}, config }
    if (status >= 400) throw new AxiosError(`HTTP ${status}`, String(status), config, null, response)
    return response
  }
  api.defaults.adapter = adapter
}

function header(config: InternalAxiosRequestConfig, name: string): string | undefined {
  const value = AxiosHeaders.from(config.headers).get(name)
  return typeof value === 'string' ? value : undefined
}

function tokenResponse(token: string, extra: Record<string, unknown> = {}) {
  return {
    access_token: token,
    token_type: 'Bearer',
    expires_in: 600,
    refresh_expires_in: 1209600,
    user: { id: 'u1', email: 'ada@example.com', display_name: 'Ada' },
    tenants: [{ id: 't1', slug: 'acme' }],
    amr: ['pwd'],
    ...extra,
  }
}

const paths = () => seen.map((config) => `${config.method?.toUpperCase()} ${config.url}`)

beforeEach(() => {
  seen = []
  vi.stubEnv('VITE_AUTH_ENABLED', 'true')
  vi.stubEnv('VITE_AUTH_MODE', 'local')
})

afterEach(() => {
  api.defaults.adapter = originalAdapter
  resetLocalAuthForTests()
  vi.unstubAllEnvs()
})

describe('auth mode', () => {
  it('is selected by VITE_AUTH_MODE, with OIDC as the default when an authority is set', () => {
    expect(getAuthMode()).toBe('local')
    vi.stubEnv('VITE_AUTH_MODE', 'both')
    expect(getAuthMode()).toBe('both')
    vi.stubEnv('VITE_AUTH_MODE', '')
    vi.stubEnv('VITE_OIDC_AUTHORITY', 'https://sso.example.com')
    expect(getAuthMode()).toBe('oidc')
    vi.stubEnv('VITE_OIDC_AUTHORITY', '')
    expect(getAuthMode()).toBe('local')
    vi.stubEnv('VITE_AUTH_ENABLED', 'false')
    expect(getAuthMode()).toBe('none')
  })
})

describe('password sign-in', () => {
  it('keeps the access token in memory and sends the CSRF header with credentials', async () => {
    respondWith(() => ({ status: 200, data: tokenResponse('tok-1') }))
    await expect(signInWithPassword('ada@example.com', 'secret passphrase')).resolves.toEqual({ kind: 'signed-in' })
    expect(getLocalSession()?.accessToken).toBe('tok-1')
    const [login] = seen
    expect(login.url).toBe('/api/v1/auth/login')
    expect(login.withCredentials).toBe(true)
    expect(header(login, 'X-Requested-With')).toBe('XMLHttpRequest')
    expect(header(login, 'Authorization')).toBeUndefined()
    expect(window.localStorage.length).toBe(0)
    expect(window.sessionStorage.getItem('bi.auth.provider')).toBeNull()
    await expect(getAccessToken()).resolves.toBe('tok-1')
  })

  it('stops at the MFA challenge and opens the session after the second factor', async () => {
    respondWith((config) =>
      config.url === '/api/v1/auth/login'
        ? { status: 200, data: { mfa_required: true, mfa_token: 'chal', expires_in: 300, methods: ['totp', 'recovery_code'] } }
        : { status: 200, data: tokenResponse('tok-mfa', { amr: ['pwd', 'otp', 'mfa'] }) },
    )
    const outcome = await signInWithPassword('ada@example.com', 'secret passphrase')
    expect(outcome.kind).toBe('mfa')
    expect(getLocalSession()).toBeNull()
    if (outcome.kind !== 'mfa') return
    await completeMfaSignIn(outcome.challenge.mfa_token, '123456')
    expect(JSON.parse(String(seen[1].data))).toEqual({ mfa_token: 'chal', code: '123456' })
    expect(getLocalSession()?.amr).toEqual(['pwd', 'otp', 'mfa'])
  })

  it('flags a session that must enrol in MFA', async () => {
    respondWith(() => ({ status: 200, data: tokenResponse('tok', { mfa_enrollment_required: true }) }))
    await signInWithPassword('ada@example.com', 'secret passphrase')
    expect(getSessionSnapshot().mfaRequired).toBe(true)
    expect(afterSignInPath('/projects/1')).toBe('/account?mfa=required')
  })
})

describe('refresh', () => {
  it('is single-flight: concurrent callers share one request', async () => {
    let release: () => void = () => undefined
    const gate = new Promise<void>((resolve) => {
      release = resolve
    })
    respondWith(async () => {
      await gate
      return { status: 200, data: tokenResponse('tok-2') }
    })
    const calls = [refreshLocalSession(), refreshLocalSession(), restoreLocalSession()]
    release()
    await expect(Promise.all(calls)).resolves.toEqual(['tok-2', 'tok-2', true])
    expect(paths()).toEqual(['POST /api/v1/auth/refresh'])
    expect(seen[0].withCredentials).toBe(true)
  })

  it('ends the session when the refresh cookie is refused', async () => {
    respondWith(() => ({ status: 200, data: tokenResponse('tok-1') }))
    await signInWithPassword('ada@example.com', 'secret passphrase')
    respondWith(() => ({ status: 401, data: { detail: 'Invalid or expired refresh token.' } }))
    await expect(refreshLocalSession()).resolves.toBeNull()
    expect(getLocalSession()).toBeNull()
  })

  it('renews once on a 401 and replays the request, for concurrent requests too', async () => {
    respondWith(() => ({ status: 200, data: tokenResponse('old') }))
    await signInWithPassword('ada@example.com', 'secret passphrase')
    respondWith((config) => {
      if (config.url === '/api/v1/auth/refresh') return { status: 200, data: tokenResponse('new') }
      return header(config, 'Authorization') === 'Bearer new'
        ? { status: 200, data: [{ id: 1 }] }
        : { status: 401, data: { detail: 'Token has expired.' } }
    })
    await expect(Promise.all([getProjects(), getProjects()])).resolves.toEqual([
      { items: [{ id: 1 }], nextCursor: null },
      { items: [{ id: 1 }], nextCursor: null },
    ])
    expect(paths().filter((path) => path.endsWith('/refresh'))).toHaveLength(1)
  })

  it('sends the user to the login page when the session cannot be renewed', async () => {
    const assign = vi.fn()
    vi.stubGlobal('location', { ...window.location, pathname: '/projects/3', search: '', hash: '', assign })
    respondWith((config) =>
      config.url === '/api/v1/auth/refresh' ? { status: 401, data: {} } : { status: 401, data: { detail: 'x' } },
    )
    await expect(getProjects()).rejects.toBeInstanceOf(AxiosError)
    expect(assign).toHaveBeenCalledWith('/login?returnTo=%2Fprojects%2F3')
    vi.unstubAllGlobals()
  })
})

describe('tenant MFA policy', () => {
  it('records a 403 mfa_required', async () => {
    respondWith(() => ({ status: 403, data: { detail: { error: 'mfa_required', message: 'MFA required' } } }))
    await expect(getProjects()).rejects.toBeInstanceOf(AxiosError)
    expect(getSessionSnapshot().mfaRequired).toBe(true)
  })
})

describe('sign-out', () => {
  it('revokes the session server-side and forgets the token', async () => {
    respondWith(() => ({ status: 200, data: tokenResponse('tok-1') }))
    await signInWithPassword('ada@example.com', 'secret passphrase')
    respondWith(() => ({ status: 204 }))
    await signOutLocal()
    expect(paths()).toEqual(['POST /api/v1/auth/login', 'POST /api/v1/auth/logout'])
    expect(getLocalSession()).toBeNull()
  })
})

describe('links', () => {
  it('reads one-time tokens from the fragment and keeps return paths same-origin', () => {
    expect(tokenFromHash('#token=abc.def')).toBe('abc.def')
    expect(tokenFromHash('')).toBeNull()
    expect(loginPageUrl('/projects/2?tab=files')).toBe('/login?returnTo=%2Fprojects%2F2%3Ftab%3Dfiles')
    expect(loginPageUrl('//evil.example.com')).toBe('/login')
    expect(afterSignInPath('https://evil.example.com')).toBe('/')
    expect(afterSignInPath('/login')).toBe('/')
  })
})
