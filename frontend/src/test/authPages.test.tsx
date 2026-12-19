import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios'
import { Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { RequireAuth } from '../components/auth/RequireAuth'
import { MfaSettings } from '../components/auth/MfaSettings'
import { PasswordChangeForm } from '../components/auth/PasswordChangeForm'
import { AcceptInvitation } from '../pages/AcceptInvitation'
import { Login } from '../pages/Login'
import * as api from '../services/api'
import { resetLocalAuthForTests } from '../services/localAuth'
import { getLocalSession } from '../services/session'
import type { TokenResponse } from '../types'
import { renderWithProviders } from './render'

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>()
  return {
    ...actual,
    postLogin: vi.fn(),
    postLoginMfa: vi.fn(),
    postRefresh: vi.fn(),
    postInvitationAccept: vi.fn(),
    postPasswordChange: vi.fn(),
    getMfaStatus: vi.fn(),
    postMfaEnroll: vi.fn(),
    postMfaConfirm: vi.fn(),
    postRecoveryCodes: vi.fn(),
  }
})

const mocked = vi.mocked(api)

function httpError(status: number, detail: unknown): AxiosError {
  const config = { headers: new AxiosHeaders() } as InternalAxiosRequestConfig
  return new AxiosError('x', String(status), config, null, { status, data: { detail }, statusText: '', headers: {}, config })
}

function tokens(token: string, extra: Partial<TokenResponse> = {}): TokenResponse {
  return {
    access_token: token,
    token_type: 'Bearer',
    expires_in: 600,
    refresh_expires_in: 1209600,
    user: { id: 'u1', email: 'ada@example.com' },
    tenants: [{ id: 't1', slug: 'acme' }],
    amr: ['pwd'],
    ...extra,
  }
}

/** Render `ui` at `route` with a few landing pages to observe navigation. */
function renderAt(ui: JSX.Element, route: string, path: string) {
  return renderWithProviders(
    <Routes>
      <Route path={path} element={ui} />
      <Route path="/" element={<p>Home page</p>} />
      <Route path="/projects/:id" element={<p>Project page</p>} />
      <Route path="/account" element={<p>Account page</p>} />
      <Route path="/login" element={<p>Login page</p>} />
    </Routes>,
    { route },
  )
}

beforeEach(() => {
  vi.stubEnv('VITE_AUTH_ENABLED', 'true')
  vi.stubEnv('VITE_AUTH_MODE', 'local')
})

afterEach(() => {
  resetLocalAuthForTests()
  vi.unstubAllEnvs()
  vi.clearAllMocks()
})

describe('Login page', () => {
  it('signs in with a password and returns to the requested page', async () => {
    mocked.postLogin.mockResolvedValue(tokens('tok'))
    renderAt(<Login />, '/login?returnTo=%2Fprojects%2F7', '/login')
    await userEvent.type(screen.getByLabelText('Email'), 'ada@example.com')
    await userEvent.type(screen.getByLabelText('Password'), 'correct horse battery')
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByText('Project page')).toBeInTheDocument()
    expect(mocked.postLogin).toHaveBeenCalledWith('ada@example.com', 'correct horse battery')
    expect(getLocalSession()?.accessToken).toBe('tok')
  })

  it('asks for the second factor, accepts a recovery code, and shows errors', async () => {
    mocked.postLogin.mockResolvedValue({ mfa_required: true, mfa_token: 'chal', expires_in: 300, methods: ['totp', 'recovery_code'] })
    mocked.postLoginMfa
      .mockRejectedValueOnce(httpError(401, 'Invalid verification code.'))
      .mockResolvedValueOnce(tokens('tok', { amr: ['pwd', 'mfa'] }))
    renderAt(<Login />, '/login', '/login')
    await userEvent.type(screen.getByLabelText('Email'), 'ada@example.com')
    await userEvent.type(screen.getByLabelText('Password'), 'correct horse battery')
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }))

    expect(await screen.findByRole('heading', { name: 'Two-factor authentication' })).toBeInTheDocument()
    expect(getLocalSession()).toBeNull()
    await userEvent.type(screen.getByLabelText('Authentication code'), '000000')
    await userEvent.click(screen.getByRole('button', { name: 'Verify' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Invalid verification code.')

    await userEvent.click(screen.getByRole('button', { name: 'Use a recovery code' }))
    await userEvent.type(screen.getByLabelText('Recovery code'), 'abcd-efgh-jkmn-pqrs')
    await userEvent.click(screen.getByRole('button', { name: 'Verify' }))
    expect(await screen.findByText('Home page')).toBeInTheDocument()
    expect(mocked.postLoginMfa).toHaveBeenLastCalledWith('chal', 'abcd-efgh-jkmn-pqrs')
  })

  it('sends a session that must enrol in MFA to the account page', async () => {
    mocked.postLogin.mockResolvedValue(tokens('tok', { mfa_enrollment_required: true }))
    renderAt(<Login />, '/login', '/login')
    await userEvent.type(screen.getByLabelText('Email'), 'ada@example.com')
    await userEvent.type(screen.getByLabelText('Password'), 'correct horse battery')
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByText('Account page')).toBeInTheDocument()
  })

  it('offers single sign-on next to the password form in "both" mode', () => {
    vi.stubEnv('VITE_AUTH_MODE', 'both')
    renderAt(<Login />, '/login', '/login')
    expect(screen.getByRole('button', { name: 'Sign in with single sign-on' })).toBeInTheDocument()
    expect(screen.getByLabelText('Password')).toBeInTheDocument()
  })
})

describe('Invitation page', () => {
  it('reads the token from the fragment and signs in', async () => {
    mocked.postInvitationAccept.mockResolvedValue(tokens('tok'))
    renderAt(<AcceptInvitation />, '/auth/accept-invitation#token=tenant.secret', '/auth/accept-invitation')
    await userEvent.type(screen.getByLabelText('Display name (optional)'), 'Ada')
    await userEvent.type(screen.getByLabelText('Password'), 'a long passphrase')
    await userEvent.type(screen.getByLabelText('Confirm password'), 'a long passphrase')
    await userEvent.click(screen.getByRole('button', { name: 'Join and sign in' }))
    expect(await screen.findByText('Home page')).toBeInTheDocument()
    expect(mocked.postInvitationAccept).toHaveBeenCalledWith('tenant.secret', 'a long passphrase', 'Ada')
  })

  it('checks the confirmation and reports an incomplete link', async () => {
    const { unmount } = renderAt(<AcceptInvitation />, '/auth/accept-invitation#token=t.s', '/auth/accept-invitation')
    await userEvent.type(screen.getByLabelText('Password'), 'a long passphrase')
    await userEvent.type(screen.getByLabelText('Confirm password'), 'another passphrase')
    await userEvent.click(screen.getByRole('button', { name: 'Join and sign in' }))
    expect(screen.getByRole('alert')).toHaveTextContent('The passwords do not match.')
    expect(mocked.postInvitationAccept).not.toHaveBeenCalled()
    unmount()
    renderAt(<AcceptInvitation />, '/auth/accept-invitation', '/auth/accept-invitation')
    expect(screen.getByRole('heading', { name: 'Invalid invitation link' })).toBeInTheDocument()
  })
})

describe('Route guard', () => {
  it('restores the session from the refresh cookie', async () => {
    mocked.postRefresh.mockResolvedValue(tokens('restored'))
    renderAt(<RequireAuth><p>Protected</p></RequireAuth>, '/secret', '/secret')
    expect(await screen.findByText('Protected')).toBeInTheDocument()
    expect(getLocalSession()?.accessToken).toBe('restored')
  })

  it('sends anonymous visitors to the login page', async () => {
    mocked.postRefresh.mockRejectedValue(httpError(401, 'Invalid or expired refresh token.'))
    renderAt(<RequireAuth><p>Protected</p></RequireAuth>, '/secret', '/secret')
    expect(await screen.findByText('Login page')).toBeInTheDocument()
    expect(screen.queryByText('Protected')).not.toBeInTheDocument()
  })
})

describe('Password change', () => {
  it('validates the confirmation and replaces the session', async () => {
    mocked.postPasswordChange.mockResolvedValue(tokens('fresh'))
    renderWithProviders(<PasswordChangeForm />)
    await userEvent.type(screen.getByLabelText('Current password'), 'old passphrase here')
    await userEvent.type(screen.getByLabelText('New password'), 'new passphrase here')
    await userEvent.type(screen.getByLabelText('Confirm new password'), 'typo passphrase')
    await userEvent.click(screen.getByRole('button', { name: 'Change password' }))
    expect(screen.getByRole('alert')).toHaveTextContent('do not match')
    await userEvent.clear(screen.getByLabelText('Confirm new password'))
    await userEvent.type(screen.getByLabelText('Confirm new password'), 'new passphrase here')
    await userEvent.click(screen.getByRole('button', { name: 'Change password' }))
    expect(await screen.findByRole('status')).toHaveTextContent('Password changed')
    expect(mocked.postPasswordChange).toHaveBeenCalledWith('old passphrase here', 'new passphrase here')
    expect(getLocalSession()?.accessToken).toBe('fresh')
  })
})

describe('MFA enrolment', () => {
  it('shows the QR code and setup key, then the recovery codes', async () => {
    mocked.getMfaStatus.mockResolvedValue({
      enabled: false, pending: false, recovery_codes_remaining: 0, session_verified: false, required_by_tenants: ['acme'],
    })
    mocked.postMfaEnroll.mockResolvedValue({
      secret: 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP',
      otpauth_uri: 'otpauth://totp/Building%20Intelligence:ada%40example.com?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP',
    })
    mocked.postMfaConfirm
      .mockRejectedValueOnce(httpError(400, 'Invalid verification code.'))
      .mockResolvedValueOnce({ ...tokens('mfa-tok', { amr: ['pwd', 'otp', 'mfa'] }), recovery_codes: ['aaaa-bbbb-cccc-dddd', 'eeee-ffff-gggg-hhhh'] })
    renderWithProviders(<MfaSettings />)

    expect(await screen.findByRole('alert')).toHaveTextContent('requires two-factor authentication (acme)')
    await userEvent.click(screen.getByRole('button', { name: 'Set up two-factor authentication' }))
    await userEvent.type(screen.getByLabelText('Current password'), 'my passphrase')
    await userEvent.click(screen.getByRole('button', { name: 'Continue' }))

    expect(await screen.findByRole('img', { name: 'QR code for your authenticator app' })).toBeInTheDocument()
    expect(screen.getByLabelText('Setup key')).toHaveTextContent('JBSW Y3DP EHPK 3PXP')
    expect(mocked.postMfaEnroll).toHaveBeenCalledWith('my passphrase')

    await userEvent.type(screen.getByLabelText('Authentication code'), '000000')
    await userEvent.click(screen.getByRole('button', { name: 'Turn on two-factor authentication' }))
    await waitFor(() => {
      const alerts = screen.getAllByRole('alert')
      expect(alerts[alerts.length - 1]).toHaveTextContent('Invalid verification code.')
    })
    await userEvent.clear(screen.getByLabelText('Authentication code'))
    await userEvent.type(screen.getByLabelText('Authentication code'), '123456')
    await userEvent.click(screen.getByRole('button', { name: 'Turn on two-factor authentication' }))

    const list = await screen.findByRole('list', { name: 'Recovery codes' })
    expect(list).toHaveTextContent('aaaa-bbbb-cccc-dddd')
    expect(getLocalSession()?.amr).toEqual(['pwd', 'otp', 'mfa'])
    const done = screen.getByRole('button', { name: 'Done' })
    expect(done).toBeDisabled()
    await userEvent.click(screen.getByLabelText('I have saved these codes'))
    expect(done).toBeEnabled()
  })
})
