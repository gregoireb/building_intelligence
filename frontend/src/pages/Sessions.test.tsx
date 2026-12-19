import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { UserMenu } from '../components/layout/UserMenu'
import * as api from '../services/api'
import { renderWithProviders } from '../test/render'
import type { CurrentUser, UserSession } from '../types'
import { describeClient } from '../services/sessions'
import { Sessions } from './Sessions'

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>()
  return {
    ...actual,
    getCurrentUser: vi.fn(),
    getMySessions: vi.fn(),
    revokeMySession: vi.fn(),
    revokeOtherSessions: vi.fn(),
  }
})

const mocked = vi.mocked(api)

const LOCAL_USER: CurrentUser = { sub: 'u1', email: 'ada@example.com', roles: [], groups: [], auth_method: 'local' }
const OIDC_USER: CurrentUser = { ...LOCAL_USER, auth_method: 'oidc' }

const FIREFOX = 'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0'
const PHONE = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile Safari/604.1'

const SESSIONS: UserSession[] = [
  {
    id: 's1',
    created_at: '2026-12-01T10:00:00Z',
    last_used_at: '2026-12-17T09:00:00Z',
    expires_at: '2026-12-31T10:00:00Z',
    user_agent: FIREFOX,
    ip_prefix: '203.0.113.0/24',
    current: true,
  },
  {
    id: 's2',
    created_at: '2026-12-02T10:00:00Z',
    last_used_at: '2026-12-16T09:00:00Z',
    expires_at: '2027-01-01T10:00:00Z',
    user_agent: PHONE,
    ip_prefix: '2001:db8:aa::/48',
    current: false,
  },
]

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getMySessions.mockResolvedValue(SESSIONS)
  mocked.revokeMySession.mockResolvedValue(undefined)
  mocked.revokeOtherSessions.mockResolvedValue(1)
})

describe('describeClient', () => {
  it('summarizes common user agents', () => {
    expect(describeClient(FIREFOX)).toBe('Firefox on Linux')
    expect(describeClient(PHONE)).toBe('Safari on iOS')
    expect(describeClient('curl/8.0')).toBe('curl/8.0')
    expect(describeClient(null)).toBe('Unknown device')
  })
})

describe('Sessions page', () => {
  it('lists sessions and marks this device', async () => {
    renderWithProviders(<Sessions />, { user: LOCAL_USER })
    expect(await screen.findByText('Firefox on Linux')).toBeInTheDocument()
    expect(screen.getByText('This device')).toBeInTheDocument()
    expect(screen.getByText(/Network 2001:db8:aa::\/48/)).toBeInTheDocument()
    // No individual sign-out for the current session.
    expect(screen.getAllByRole('button', { name: /^Sign out .*last active/ })).toHaveLength(1)
  })

  it('signs out one other device', async () => {
    renderWithProviders(<Sessions />, { user: LOCAL_USER })
    await userEvent.click(await screen.findByRole('button', { name: /^Sign out Safari on iOS/ }))
    await waitFor(() => expect(mocked.revokeMySession).toHaveBeenCalledWith('s2', expect.anything()))
    await waitFor(() => expect(mocked.getMySessions).toHaveBeenCalledTimes(2))
  })

  it('signs out everywhere else', async () => {
    renderWithProviders(<Sessions />, { user: LOCAL_USER })
    await userEvent.click(await screen.findByRole('button', { name: 'Sign out everywhere else' }))
    expect(await screen.findByRole('status')).toHaveTextContent('1 other session was signed out.')
    expect(mocked.revokeOtherSessions).toHaveBeenCalledTimes(1)
  })

  it('disables sign-out everywhere else when this is the only session', async () => {
    mocked.getMySessions.mockResolvedValue([SESSIONS[0]])
    renderWithProviders(<Sessions />, { user: LOCAL_USER })
    expect(await screen.findByRole('button', { name: 'Sign out everywhere else' })).toBeDisabled()
  })

  it('shows errors from the API', async () => {
    mocked.revokeOtherSessions.mockRejectedValue(new Error('boom'))
    renderWithProviders(<Sessions />, { user: LOCAL_USER })
    await userEvent.click(await screen.findByRole('button', { name: 'Sign out everywhere else' }))
    expect(await screen.findByRole('alert')).toBeInTheDocument()
  })

  it('points identity-provider users to their provider', () => {
    renderWithProviders(<Sessions />, { user: OIDC_USER })
    expect(screen.getByText(/managed by your organization/)).toBeInTheDocument()
    expect(mocked.getMySessions).not.toHaveBeenCalled()
  })
})

describe('user menu', () => {
  it('links to sessions for local accounts only', async () => {
    const { unmount } = renderWithProviders(<UserMenu user={LOCAL_USER} />)
    await userEvent.click(screen.getByRole('button', { name: /ada@example.com/ }))
    expect(screen.getByRole('link', { name: 'Sessions' })).toHaveAttribute('href', '/account/sessions')
    unmount()
    renderWithProviders(<UserMenu user={OIDC_USER} />)
    await userEvent.click(screen.getByRole('button', { name: /ada@example.com/ }))
    expect(screen.queryByRole('link', { name: 'Sessions' })).not.toBeInTheDocument()
  })
})
