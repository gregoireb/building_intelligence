import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// localAuth first: it must see the mocked api module (api -> auth -> localAuth -> api cycle).
import { resetLocalAuthForTests } from '../services/localAuth'
import { PasskeySettings } from '../components/auth/PasskeySettings'
import { Login } from '../pages/Login'
import * as api from '../services/api'
import { getLocalSession } from '../services/session'
import { base64urlToBuffer, bufferToBase64url, toCreationOptions, toRequestOptions } from '../services/webauthn'
import type { MfaStatus, TokenResponse } from '../types'
import { renderWithProviders } from './render'

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>()
  return {
    ...actual,
    postLogin: vi.fn(),
    postLoginMfa: vi.fn(),
    postLoginWebauthn: vi.fn(),
    getMfaStatus: vi.fn(),
    getPasskeys: vi.fn(),
    postPasskeyOptions: vi.fn(),
    postPasskey: vi.fn(),
    deletePasskey: vi.fn(),
  }
})

const mocked = vi.mocked(api)

const bytes = (...values: number[]) => new Uint8Array(values).buffer

/** A minimal PublicKeyCredential as navigator.credentials returns it. */
function fakeCredential(response: Record<string, unknown>) {
  return {
    id: 'AQID',
    rawId: bytes(1, 2, 3),
    type: 'public-key',
    authenticatorAttachment: 'platform',
    response: { clientDataJSON: bytes(123, 125), ...response },
    getClientExtensionResults: () => ({}),
  }
}

const credentials = { create: vi.fn(), get: vi.fn() }

function tokens(token: string): TokenResponse {
  return {
    access_token: token,
    token_type: 'Bearer',
    expires_in: 600,
    refresh_expires_in: 1209600,
    user: { id: 'u1', email: 'ada@example.com' },
    tenants: [{ id: 't1', slug: 'acme' }],
    amr: ['pwd', 'hwk', 'mfa'],
  }
}

const STATUS: MfaStatus = {
  enabled: true,
  pending: false,
  recovery_codes_remaining: 10,
  session_verified: true,
  required_by_tenants: [],
  passkeys: 1,
}

beforeEach(() => {
  vi.stubEnv('VITE_AUTH_ENABLED', 'true')
  vi.stubEnv('VITE_AUTH_MODE', 'local')
  vi.stubGlobal('PublicKeyCredential', function PublicKeyCredential() {})
  Object.defineProperty(navigator, 'credentials', { value: credentials, configurable: true })
})

afterEach(() => {
  resetLocalAuthForTests()
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

describe('webauthn encoding', () => {
  it('round-trips base64url and decodes the binary option fields', () => {
    const encoded = bufferToBase64url(bytes(251, 255, 0, 1))
    expect(encoded).toBe('-_8AAQ')
    expect(new Uint8Array(base64urlToBuffer(encoded))).toEqual(new Uint8Array([251, 255, 0, 1]))

    const request = toRequestOptions({ challenge: 'AQID', rpId: 'localhost', allowCredentials: [{ id: 'BAU', type: 'public-key' }] })
    expect(new Uint8Array(request.challenge as ArrayBuffer)).toEqual(new Uint8Array([1, 2, 3]))
    expect(new Uint8Array(request.allowCredentials?.[0].id as ArrayBuffer)).toEqual(new Uint8Array([4, 5]))

    const creation = toCreationOptions({
      challenge: 'AQID',
      rp: { id: 'localhost', name: 'BI' },
      user: { id: 'BgcI', name: 'ada@example.com', displayName: 'Ada' },
      pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
    })
    expect(new Uint8Array(creation.user.id as ArrayBuffer)).toEqual(new Uint8Array([6, 7, 8]))
  })
})

describe('Login with a passkey', () => {
  it('signs the challenge with navigator.credentials.get and signs in', async () => {
    mocked.postLogin.mockResolvedValue({
      mfa_required: true,
      mfa_token: 'chal',
      expires_in: 300,
      methods: ['totp', 'recovery_code', 'webauthn'],
      webauthn_options: { challenge: 'AQID', rpId: 'localhost', allowCredentials: [{ id: 'AQID', type: 'public-key' }] },
    })
    credentials.get.mockResolvedValue(
      fakeCredential({ authenticatorData: bytes(9), signature: bytes(10, 11), userHandle: null }),
    )
    mocked.postLoginWebauthn.mockResolvedValue(tokens('passkey-tok'))
    renderWithProviders(
      <Routes>
        <Route path="/login" element={<Login />} />
        <Route path="/" element={<p>Home page</p>} />
      </Routes>,
      { route: '/login' },
    )
    await userEvent.type(screen.getByLabelText('Email'), 'ada@example.com')
    await userEvent.type(screen.getByLabelText('Password'), 'correct horse battery')
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    await userEvent.click(await screen.findByRole('button', { name: 'Use a passkey' }))

    expect(await screen.findByText('Home page')).toBeInTheDocument()
    const publicKey = credentials.get.mock.calls[0][0].publicKey
    expect(new Uint8Array(publicKey.challenge)).toEqual(new Uint8Array([1, 2, 3]))
    expect(mocked.postLoginWebauthn).toHaveBeenCalledWith('chal', {
      id: 'AQID',
      rawId: 'AQID',
      type: 'public-key',
      response: { clientDataJSON: 'e30', authenticatorData: 'CQ', signature: 'Cgs', userHandle: null },
      clientExtensionResults: {},
      authenticatorAttachment: 'platform',
    })
    expect(getLocalSession()?.accessToken).toBe('passkey-tok')
  })

  it('keeps the code form when the prompt is cancelled, and hides the button without passkeys', async () => {
    mocked.postLogin.mockResolvedValue({
      mfa_required: true,
      mfa_token: 'chal',
      expires_in: 300,
      methods: ['totp', 'recovery_code', 'webauthn'],
      webauthn_options: { challenge: 'AQID' },
    })
    credentials.get.mockRejectedValue(new DOMException('cancelled', 'NotAllowedError'))
    renderWithProviders(<Login />, { route: '/login' })
    await userEvent.type(screen.getByLabelText('Email'), 'ada@example.com')
    await userEvent.type(screen.getByLabelText('Password'), 'correct horse battery')
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    await userEvent.click(await screen.findByRole('button', { name: 'Use a passkey' }))
    expect(await screen.findByText(/closed or timed out/)).toBeInTheDocument()
    expect(screen.getByLabelText('Authentication code')).toBeInTheDocument()
    expect(mocked.postLoginWebauthn).not.toHaveBeenCalled()
  })

  it('offers no passkey button for accounts without one', async () => {
    mocked.postLogin.mockResolvedValue({ mfa_required: true, mfa_token: 'chal', expires_in: 300, methods: ['totp', 'recovery_code'] })
    renderWithProviders(<Login />, { route: '/login' })
    await userEvent.type(screen.getByLabelText('Email'), 'ada@example.com')
    await userEvent.type(screen.getByLabelText('Password'), 'correct horse battery')
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByLabelText('Authentication code')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Use a passkey' })).toBeNull()
  })
})

describe('Passkey settings', () => {
  it('needs an authenticator app first', async () => {
    mocked.getMfaStatus.mockResolvedValue({ ...STATUS, enabled: false, passkeys: 0 })
    renderWithProviders(<PasskeySettings />)
    expect(await screen.findByText(/set up an authenticator app first/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Add a passkey' })).toBeNull()
  })

  it('registers a passkey through navigator.credentials.create and removes one', async () => {
    mocked.getMfaStatus.mockResolvedValue(STATUS)
    mocked.getPasskeys.mockResolvedValue([
      { id: 'p1', name: 'Old key', backed_up: false, transports: ['usb'], created_at: '2026-12-01T10:00:00Z' },
    ])
    mocked.postPasskeyOptions.mockResolvedValue({
      registration_token: 'reg-token',
      options: {
        challenge: 'AQID',
        rp: { id: 'localhost', name: 'BI' },
        user: { id: 'BgcI', name: 'ada@example.com', displayName: 'Ada' },
        pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
      },
    })
    credentials.create.mockResolvedValue(
      fakeCredential({ attestationObject: bytes(1), getTransports: () => ['internal'] }),
    )
    mocked.postPasskey.mockResolvedValue({ id: 'p2', name: 'Laptop', backed_up: true, transports: ['internal'], created_at: '' })
    mocked.deletePasskey.mockResolvedValue(undefined)
    renderWithProviders(<PasskeySettings />)

    expect(await screen.findByText('Old key')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Add a passkey' }))
    await userEvent.type(screen.getByLabelText('Name'), 'Laptop')
    await userEvent.type(screen.getByLabelText('Current password'), 'my passphrase')
    await userEvent.click(screen.getByRole('button', { name: 'Create passkey' }))
    await waitFor(() =>
      expect(mocked.postPasskey).toHaveBeenCalledWith(
        'reg-token',
        expect.objectContaining({ rawId: 'AQID', response: { clientDataJSON: 'e30', attestationObject: 'AQ', transports: ['internal'] } }),
        'Laptop',
      ),
    )
    expect(mocked.postPasskeyOptions).toHaveBeenCalledWith('my passphrase')

    await userEvent.click(screen.getByRole('button', { name: 'Remove passkey Old key' }))
    await userEvent.type(screen.getByLabelText('Current password'), 'my passphrase')
    await userEvent.click(screen.getByRole('button', { name: 'Remove passkey' }))
    await waitFor(() => expect(mocked.deletePasskey).toHaveBeenCalledWith('p1', 'my passphrase'))
  })
})
