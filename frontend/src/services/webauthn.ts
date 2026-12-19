import { isAxiosError } from 'axios'

import { getErrorMessage } from './api'
import type {
  PublicKeyCredentialCreationOptionsJSON,
  PublicKeyCredentialJSON,
  PublicKeyCredentialRequestOptionsJSON,
} from '../types'

// Browser side of the passkey ceremonies (navigator.credentials). The backend sends options with
// base64url strings for binary fields and expects the credential back in the same encoding.

export function isWebAuthnSupported(): boolean {
  return (
    typeof window !== 'undefined' &&
    typeof window.PublicKeyCredential !== 'undefined' &&
    typeof navigator !== 'undefined' &&
    typeof navigator.credentials?.create === 'function'
  )
}

export function base64urlToBuffer(value: string): ArrayBuffer {
  const base64 = value.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(value.length / 4) * 4, '=')
  const binary = atob(base64)
  const bytes = new Uint8Array(binary.length)
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i)
  return bytes.buffer
}

export function bufferToBase64url(buffer: ArrayBuffer | ArrayBufferView): string {
  const bytes =
    buffer instanceof ArrayBuffer ? new Uint8Array(buffer) : new Uint8Array(buffer.buffer, buffer.byteOffset, buffer.byteLength)
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

type Descriptor = { id: string; type: 'public-key'; transports?: string[] }

function descriptors(list: Descriptor[] | undefined): PublicKeyCredentialDescriptor[] | undefined {
  return list?.map((item) => ({
    id: base64urlToBuffer(item.id),
    type: item.type,
    transports: item.transports as AuthenticatorTransport[] | undefined,
  }))
}

export function toCreationOptions(json: PublicKeyCredentialCreationOptionsJSON): PublicKeyCredentialCreationOptions {
  return {
    ...json,
    challenge: base64urlToBuffer(json.challenge),
    user: { ...json.user, id: base64urlToBuffer(json.user.id) },
    excludeCredentials: descriptors(json.excludeCredentials),
  } as PublicKeyCredentialCreationOptions
}

export function toRequestOptions(json: PublicKeyCredentialRequestOptionsJSON): PublicKeyCredentialRequestOptions {
  return {
    ...json,
    challenge: base64urlToBuffer(json.challenge),
    allowCredentials: descriptors(json.allowCredentials),
  } as PublicKeyCredentialRequestOptions
}

function encodeResponse(response: AuthenticatorResponse): Record<string, string | string[] | null> {
  const out: Record<string, string | string[] | null> = { clientDataJSON: bufferToBase64url(response.clientDataJSON) }
  if ('attestationObject' in response) {
    const attestation = response as AuthenticatorAttestationResponse
    out.attestationObject = bufferToBase64url(attestation.attestationObject)
    if (typeof attestation.getTransports === 'function') out.transports = attestation.getTransports()
  }
  if ('authenticatorData' in response) {
    const assertion = response as AuthenticatorAssertionResponse
    out.authenticatorData = bufferToBase64url(assertion.authenticatorData)
    out.signature = bufferToBase64url(assertion.signature)
    out.userHandle = assertion.userHandle ? bufferToBase64url(assertion.userHandle) : null
  }
  return out
}

export function credentialToJSON(credential: PublicKeyCredential): PublicKeyCredentialJSON {
  return {
    id: credential.id,
    rawId: bufferToBase64url(credential.rawId),
    type: credential.type,
    response: encodeResponse(credential.response),
    clientExtensionResults: { ...(credential.getClientExtensionResults?.() ?? {}) },
    authenticatorAttachment: credential.authenticatorAttachment ?? null,
  }
}

function cancelled(): Error {
  return new Error('The passkey prompt was closed or timed out.')
}

/** navigator.credentials.create() for a registration; the credential JSON-encoded. */
export async function createPasskey(options: PublicKeyCredentialCreationOptionsJSON): Promise<PublicKeyCredentialJSON> {
  if (!isWebAuthnSupported()) throw new Error('This browser does not support passkeys.')
  let credential: Credential | null
  try {
    credential = await navigator.credentials.create({ publicKey: toCreationOptions(options) })
  } catch {
    throw cancelled()
  }
  if (!credential) throw cancelled()
  return credentialToJSON(credential as PublicKeyCredential)
}

/** navigator.credentials.get() for a sign-in; the assertion JSON-encoded. */
export async function getPasskeyAssertion(options: PublicKeyCredentialRequestOptionsJSON): Promise<PublicKeyCredentialJSON> {
  if (!isWebAuthnSupported()) throw new Error('This browser does not support passkeys.')
  let credential: Credential | null
  try {
    credential = await navigator.credentials.get({ publicKey: toRequestOptions(options) })
  } catch {
    throw cancelled()
  }
  if (!credential) throw cancelled()
  return credentialToJSON(credential as PublicKeyCredential)
}

/** Message of a failed passkey flow: the browser-side reason, or the API's. */
export function passkeyErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof Error && !isAxiosError(error) && error.message) return error.message
  return getErrorMessage(error, fallback)
}
