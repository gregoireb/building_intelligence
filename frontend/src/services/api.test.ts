import { AxiosError, AxiosHeaders, type AxiosAdapter, type InternalAxiosRequestConfig } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  api,
  getAnswerProvenance,
  getAvailableTenants,
  getErrorMessage,
  getAuditEvents,
  getProjects,
  getTenantSelection,
  getTenantUsers,
  FULL_LIST_PAGE_SIZE,
  PERMISSION_DENIED_MESSAGE,
  TENANT_HEADER,
} from './api'
import { getActiveTenant, setActiveTenant } from './tenant'

type Handler = (config: InternalAxiosRequestConfig) => {
  status: number
  data: unknown
  headers?: Record<string, string>
}

let seen: InternalAxiosRequestConfig[] = []
const originalAdapter = api.defaults.adapter

function respondWith(handler: Handler): void {
  const adapter: AxiosAdapter = async (config) => {
    seen.push(config)
    const { status, data, headers = {} } = handler(config)
    const response = { status, data, statusText: String(status), headers, config }
    if (status >= 400) {
      throw new AxiosError(`HTTP ${status}`, String(status), config, null, response)
    }
    return response
  }
  api.defaults.adapter = adapter
}

function tenantHeader(config: InternalAxiosRequestConfig): string | undefined {
  const value = AxiosHeaders.from(config.headers).get(TENANT_HEADER)
  return typeof value === 'string' ? value : undefined
}

function httpError(status: number, detail: unknown): AxiosError {
  const config = { headers: new AxiosHeaders() } as InternalAxiosRequestConfig
  return new AxiosError('x', String(status), config, null, {
    status,
    data: { detail },
    statusText: '',
    headers: {},
    config,
  })
}

beforeEach(() => {
  seen = []
})

afterEach(() => {
  api.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
})

describe('X-Tenant header', () => {
  it('is not sent until a tenant is selected', async () => {
    respondWith(() => ({ status: 200, data: [] }))
    await getProjects()
    expect(tenantHeader(seen[0])).toBeUndefined()
  })

  it('carries the selected tenant on every request', async () => {
    respondWith(() => ({ status: 200, data: [] }))
    setActiveTenant('acme')
    await getProjects()
    await getProjects()
    expect(seen.map(tenantHeader)).toEqual(['acme', 'acme'])
  })

  it('drops a stale selection and retries once without it', async () => {
    setActiveTenant('gone')
    respondWith((config) =>
      tenantHeader(config)
        ? { status: 403, data: { detail: 'No access to a tenant with this identity.' } }
        : { status: 200, data: [{ id: 1 }] },
    )
    await expect(getProjects()).resolves.toEqual({ items: [{ id: 1 }], nextCursor: null })
    expect(seen.map(tenantHeader)).toEqual(['gone', undefined])
    expect(getActiveTenant()).toBeNull()
  })

  it('reads the available tenants with their names from /me, without the header', async () => {
    setActiveTenant('acme')
    respondWith(() => ({
      status: 200,
      data: {
        sub: 'u',
        roles: [],
        groups: [],
        available_tenants: [
          { slug: 'acme', name: 'Acme Inspections' },
          { slug: 'globex', name: 'Globex' },
        ],
      },
    }))
    await expect(getAvailableTenants()).resolves.toEqual([
      { slug: 'acme', name: 'Acme Inspections' },
      { slug: 'globex', name: 'Globex' },
    ])
    expect(seen.map((config) => config.url)).toEqual(['/api/v1/me'])
    expect(tenantHeader(seen[0])).toBeUndefined()
    expect(getActiveTenant()).toBe('acme')
  })

  it('falls back to the selection error of older backends (slugs only)', async () => {
    setActiveTenant('acme')
    respondWith((config) =>
      config.url === '/api/v1/me'
        ? { status: 200, data: { sub: 'u', roles: [], groups: [] } }
        : { status: 400, data: { detail: { error: 'tenant_selection_required', message: 'pick', tenants: ['acme', 'globex'] } } },
    )
    await expect(getAvailableTenants()).resolves.toEqual([
      { slug: 'acme', name: 'acme' },
      { slug: 'globex', name: 'globex' },
    ])
    expect(seen.map(tenantHeader)).toEqual([undefined, undefined])
  })
})

describe('error helpers', () => {
  it('reads the tenant list of a tenant_selection_required answer', () => {
    expect(getTenantSelection(httpError(400, { error: 'tenant_selection_required', tenants: ['a', 'b'] }))).toEqual([
      { slug: 'a', name: 'a' },
      { slug: 'b', name: 'b' },
    ])
    expect(
      getTenantSelection(
        httpError(400, {
          error: 'tenant_selection_required',
          tenants: ['a'],
          available_tenants: [{ slug: 'a', name: 'Alpha' }],
        }),
      ),
    ).toEqual([{ slug: 'a', name: 'Alpha' }])
    expect(getTenantSelection(httpError(400, 'bad request'))).toBeNull()
    expect(getTenantSelection(httpError(403, 'nope'))).toBeNull()
  })

  it('turns permission denials into a plain sentence and keeps other 403 reasons', () => {
    expect(getErrorMessage(httpError(403, 'Permission denied: files.upload.'))).toBe(PERMISSION_DENIED_MESSAGE)
    expect(getErrorMessage(httpError(403, 'Your access to this tenant is disabled.'))).toBe(
      'Your access to this tenant is disabled.',
    )
    expect(getErrorMessage(httpError(409, 'The tenant must keep at least one active tenant admin.'))).toBe(
      'The tenant must keep at least one active tenant admin.',
    )
  })
})

describe('answer provenance', () => {
  it('requests the bundle of one answer as a blob, in the chosen format', async () => {
    respondWith(() => ({ status: 200, data: new Blob(['{}']) }))
    await getAnswerProvenance(3, 42)
    await getAnswerProvenance(3, 42, 'zip')
    expect(seen.map((config) => [config.url, config.params, config.responseType])).toEqual([
      ['/api/v1/projects/3/chat/42/provenance', { format: 'json' }, 'blob'],
      ['/api/v1/projects/3/chat/42/provenance', { format: 'zip' }, 'blob'],
    ])
  })
})

describe('cursor pagination', () => {
  it('returns one page with the next cursor from X-Next-Cursor', async () => {
    respondWith((config) =>
      config.params?.cursor
        ? { status: 200, data: [{ id: 1 }] }
        : { status: 200, data: [{ id: 3 }, { id: 2 }], headers: { 'x-next-cursor': 'abc' } },
    )
    await expect(getProjects()).resolves.toEqual({ items: [{ id: 3 }, { id: 2 }], nextCursor: 'abc' })
    expect(seen[0].params).toBeUndefined()
    await expect(getProjects('abc')).resolves.toEqual({ items: [{ id: 1 }], nextCursor: null })
    expect(seen[1].params).toEqual({ cursor: 'abc' })
  })

  it('passes the audit filters and cursor, without empty values', async () => {
    respondWith(() => ({ status: 200, data: [] }))
    await getAuditEvents({ action: '', outcome: 'denied', cursor: 'next' })
    expect(seen[0].params).toEqual({ limit: 50, outcome: 'denied', cursor: 'next' })
  })

  it('follows every cursor for lists needed in full', async () => {
    const pages: Record<string, { data: unknown[]; next?: string }> = {
      first: { data: [{ user_id: 'a' }], next: 'p2' },
      p2: { data: [{ user_id: 'b' }], next: 'p3' },
      p3: { data: [{ user_id: 'c' }] },
    }
    respondWith((config) => {
      const page = pages[config.params?.cursor ?? 'first']
      const headers: Record<string, string> = page.next ? { 'x-next-cursor': page.next } : {}
      return { status: 200, data: page.data, headers }
    })
    await expect(getTenantUsers()).resolves.toEqual([{ user_id: 'a' }, { user_id: 'b' }, { user_id: 'c' }])
    expect(seen.map((config) => config.params)).toEqual([
      { limit: FULL_LIST_PAGE_SIZE },
      { limit: FULL_LIST_PAGE_SIZE, cursor: 'p2' },
      { limit: FULL_LIST_PAGE_SIZE, cursor: 'p3' },
    ])
  })
})
