import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { LocalAccountSecurity } from '../components/Admin/LocalAccountSecurity'
import { Admin } from '../pages/Admin'
import * as api from '../services/api'
import * as auth from '../services/auth'
import type { MemberSession, TenantMember } from '../types'
import { makeAccess, ME_ID, OTHER_ID } from './fixtures'
import { renderWithProviders } from './render'

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>()
  return {
    ...actual,
    getTenantUsers: vi.fn(),
    getSecurityPolicy: vi.fn(),
    setSecurityPolicy: vi.fn(),
    resetMemberMfa: vi.fn(),
    getMemberSessions: vi.fn(),
    revokeMemberSessions: vi.fn(),
  }
})

const mocked = vi.mocked(api)

function member(id: string, email: string): TenantMember {
  return {
    user_id: id,
    email,
    display_name: null,
    tenant_role: 'member',
    can_create_projects: false,
    managed_by: 'app',
    status: 'active',
    last_seen_at: '2026-12-17T09:00:00Z',
    project_roles: [],
  }
}

const SESSIONS: MemberSession[] = [
  {
    id: 's1',
    created_at: '2026-12-01T10:00:00Z',
    last_used_at: '2026-12-17T09:00:00Z',
    expires_at: '2026-12-31T10:00:00Z',
    user_agent: 'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0',
    ip_prefix: '203.0.113.0/24',
  },
]

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getTenantUsers.mockResolvedValue([member(ME_ID, 'me@example.com'), member(OTHER_ID, 'ada@example.com')])
  mocked.getSecurityPolicy.mockResolvedValue({ mfa_required: false })
  mocked.setSecurityPolicy.mockResolvedValue({ mfa_required: true, updated_at: '2026-12-18T10:00:00Z' })
  mocked.resetMemberMfa.mockResolvedValue(undefined)
  mocked.getMemberSessions.mockResolvedValue(SESSIONS)
  mocked.revokeMemberSessions.mockResolvedValue(1)
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('LocalAccountSecurity', () => {
  it('turns the tenant MFA requirement on', async () => {
    renderWithProviders(<LocalAccountSecurity myId={ME_ID} />)
    const toggle = await screen.findByRole('checkbox', { name: /require two-factor/i })
    expect(toggle).not.toBeChecked()
    await userEvent.click(toggle)
    await waitFor(() => expect(mocked.setSecurityPolicy).toHaveBeenCalledWith(true, expect.anything()))
    await waitFor(() => expect(screen.getByRole('checkbox', { name: /require two-factor/i })).toBeChecked())
  })

  it('resets the second factor of another member after confirmation, never of oneself', async () => {
    const confirm = vi.spyOn(window, 'confirm')
    renderWithProviders(<LocalAccountSecurity myId={ME_ID} />)
    await screen.findByText('ada@example.com')
    expect(screen.queryByRole('button', { name: /reset two-factor authentication of me@example.com/i })).toBeNull()

    confirm.mockReturnValueOnce(false)
    const button = screen.getByRole('button', { name: /reset two-factor authentication of ada@example.com/i })
    await userEvent.click(button)
    expect(mocked.resetMemberMfa).not.toHaveBeenCalled()

    confirm.mockReturnValueOnce(true)
    await userEvent.click(button)
    await waitFor(() => expect(mocked.resetMemberMfa).toHaveBeenCalledWith(OTHER_ID, expect.anything()))
    expect(await screen.findByText(/sets it up again at the next sign-in/i)).toBeInTheDocument()
  })

  it('lists and revokes a member session, or all of them', async () => {
    renderWithProviders(<LocalAccountSecurity myId={ME_ID} />)
    await screen.findByText('ada@example.com')
    const row = screen.getByText('ada@example.com').closest('li') as HTMLElement
    await userEvent.click(within(row).getByRole('button', { name: 'Sessions' }))
    const list = await screen.findByRole('list', { name: 'Sessions of ada@example.com' })
    expect(within(list).getByText('Firefox on Linux')).toBeInTheDocument()
    expect(mocked.getMemberSessions).toHaveBeenCalledWith(OTHER_ID)

    await userEvent.click(within(list).getByRole('button', { name: /sign out ada@example.com on firefox/i }))
    await waitFor(() => expect(mocked.revokeMemberSessions).toHaveBeenCalledWith(OTHER_ID, 's1'))
    await userEvent.click(screen.getByRole('button', { name: 'Sign out ada@example.com everywhere' }))
    await waitFor(() => expect(mocked.revokeMemberSessions).toHaveBeenLastCalledWith(OTHER_ID, undefined))
  })

  it('shows why a reset was refused', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    mocked.resetMemberMfa.mockRejectedValue(new Error('This user is a member of other organizations.'))
    renderWithProviders(<LocalAccountSecurity myId={ME_ID} />)
    await screen.findByText('ada@example.com')
    await userEvent.click(screen.getByRole('button', { name: /reset two-factor authentication of ada@example.com/i }))
    expect(await screen.findByText(/reset failed/i)).toBeInTheDocument()
  })
})

describe('Admin security section', () => {
  it('is offered to user managers when password sign-in is enabled', async () => {
    vi.spyOn(auth, 'localSignInEnabled').mockReturnValue(true)
    renderWithProviders(<Admin />, { access: makeAccess('tenant_admin'), route: '/admin/security', path: '/admin/:section' })
    expect(screen.getByRole('link', { name: 'Security' })).toBeInTheDocument()
    expect(await screen.findByRole('checkbox', { name: /require two-factor/i })).toBeInTheDocument()
  })

  it('is hidden when the build has no password sign-in', () => {
    vi.spyOn(auth, 'localSignInEnabled').mockReturnValue(false)
    renderWithProviders(<Admin />, { access: makeAccess('tenant_admin'), route: '/admin/users', path: '/admin/:section' })
    expect(screen.queryByRole('link', { name: 'Security' })).toBeNull()
  })
})
