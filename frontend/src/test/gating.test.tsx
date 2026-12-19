import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { TenantSettingsForm } from '../components/Admin/TenantSettingsForm'
import { TenantUsers } from '../components/Admin/TenantUsers'
import { Chat } from '../components/Chat/Chat'
import { FileList } from '../components/FileList/FileList'
import { Layout } from '../components/layout/Layout'
import { ProjectMembers } from '../components/Members/ProjectMembers'
import { Projects } from '../pages/Projects'
import * as api from '../services/api'
import type { ChatMessage, FileResponse } from '../types'
import { makeAccess, ME_ID, OTHER_ID, ROLE_PERMISSIONS } from './fixtures'
import { renderWithProviders } from './render'

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>()
  return {
    ...actual,
    getProjects: vi.fn(),
    getChatHistory: vi.fn(),
    getProjectMembers: vi.fn(),
    getTenantUsers: vi.fn(),
    updateTenantUser: vi.fn(),
    getMyAccess: vi.fn(),
    getCurrentUser: vi.fn(),
    getAvailableTenants: vi.fn(),
    getTenantSettings: vi.fn(),
    renameTenant: vi.fn(),
  }
})

const mocked = vi.mocked(api)

function httpError(status: number, detail: unknown): AxiosError {
  const config = { headers: new AxiosHeaders() } as InternalAxiosRequestConfig
  return new AxiosError('x', String(status), config, null, { status, data: { detail }, statusText: '', headers: {}, config })
}

const PROJECT = { id: 1, name: 'Acme tower', created_at: '2026-01-01T00:00:00Z', file_count: 0 }

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getProjects.mockResolvedValue({ items: [PROJECT], nextCursor: null })
  mocked.getProjectMembers.mockResolvedValue([])
})

describe('project list actions', () => {
  it('hides create and delete from a viewer', async () => {
    const access = makeAccess('member', [{ id: 1, role: 'viewer', permissions: ROLE_PERMISSIONS.viewer }])
    renderWithProviders(<Projects />, { access })
    expect(await screen.findByText('Acme tower')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'New project' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Delete project/ })).not.toBeInTheDocument()
  })

  it('shows create to members allowed to create projects and delete to the project manager', async () => {
    const access = makeAccess(
      'member',
      [{ id: 1, role: 'project_manager', permissions: ROLE_PERMISSIONS.project_manager }],
      { can_create_projects: true, permissions: ['projects.create'] },
    )
    renderWithProviders(<Projects />, { access })
    expect(await screen.findByRole('button', { name: 'New project' })).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: 'Delete project Acme tower' })).toBeInTheDocument()
  })

  it('loads the next page of projects on demand', async () => {
    const older = { ...PROJECT, id: 2, name: 'Old depot' }
    mocked.getProjects.mockImplementation(async (cursor?: string) =>
      cursor === 'page-2' ? { items: [older], nextCursor: null } : { items: [PROJECT], nextCursor: 'page-2' },
    )
    renderWithProviders(<Projects />, { access: makeAccess('member') })
    expect(await screen.findByText('Acme tower')).toBeInTheDocument()
    expect(screen.queryByText('Old depot')).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Load more projects' }))
    expect(await screen.findByText('Old depot')).toBeInTheDocument()
    expect(screen.getByText('Acme tower')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Load more projects' })).not.toBeInTheDocument()
  })
})

describe('file deletion', () => {
  const files: FileResponse[] = [
    { id: 10, project_id: 1, filename: 'mine.pdf', file_type: 'pdf', status: 'success', created_at: '2026-01-01', uploaded_by: ME_ID },
    { id: 11, project_id: 1, filename: 'theirs.pdf', file_type: 'pdf', status: 'success', created_at: '2026-01-01', uploaded_by: OTHER_ID },
    { id: 12, project_id: 1, filename: 'legacy.pdf', file_type: 'pdf', status: 'success', created_at: '2026-01-01', uploaded_by: null },
  ]

  it('lets an inspector delete only their own files', () => {
    const access = makeAccess('member', [{ id: 1, role: 'inspector', permissions: ROLE_PERMISSIONS.inspector }])
    renderWithProviders(<FileList projectId={1} files={files} statuses={{}} onDeleted={() => undefined} />, { access })
    expect(screen.getByRole('button', { name: 'Delete mine.pdf' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete theirs.pdf' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete legacy.pdf' })).not.toBeInTheDocument()
  })

  it('lets a project manager delete any file', () => {
    const access = makeAccess('member', [{ id: 1, role: 'project_manager', permissions: ROLE_PERMISSIONS.project_manager }])
    renderWithProviders(<FileList projectId={1} files={files} statuses={{}} onDeleted={() => undefined} />, { access })
    expect(screen.getAllByRole('button', { name: /^Delete / })).toHaveLength(3)
  })
})

describe('chat scope', () => {
  const messages: ChatMessage[] = [
    { id: 1, role: 'user', content: 'Mine?', sources: [], created_at: '2026-01-01', user_id: ME_ID },
    { id: 2, role: 'user', content: 'Theirs?', sources: [], created_at: '2026-01-01', user_id: OTHER_ID },
  ]

  it('offers "All conversations" with chat.read_all and labels authors', async () => {
    mocked.getChatHistory.mockImplementation(async (_id, scope) => ({
      items: scope === 'all' ? messages : [messages[0]],
      nextCursor: null,
    }))
    mocked.getProjectMembers.mockResolvedValue([
      { user_id: OTHER_ID, email: 'ines@example.com', display_name: 'Ines', project_role: 'inspector', tenant_role: 'member', status: 'active', granted_at: '' },
    ])
    const access = makeAccess('member', [{ id: 1, role: 'reviewer', permissions: ROLE_PERMISSIONS.reviewer }])
    renderWithProviders(<Chat projectId={1} />, { access })

    expect(await screen.findByText('Mine?')).toBeInTheDocument()
    expect(mocked.getChatHistory).toHaveBeenLastCalledWith(1, 'own', undefined)
    await userEvent.click(screen.getByRole('button', { name: 'All conversations' }))

    expect(await screen.findByText('Theirs?')).toBeInTheDocument()
    expect(mocked.getChatHistory).toHaveBeenLastCalledWith(1, 'all', undefined)
    expect(await screen.findByLabelText('Message from Ines')).toBeInTheDocument()
    expect(screen.getByLabelText('Message from You')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'All conversations' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('loads earlier messages above the latest ones', async () => {
    const earlier: ChatMessage = { id: 0, role: 'user', content: 'Earlier?', sources: [], created_at: '2025-12-31', user_id: ME_ID }
    mocked.getChatHistory.mockImplementation(async (_id, _scope, cursor) =>
      cursor === 'older' ? { items: [earlier], nextCursor: null } : { items: [messages[0]], nextCursor: 'older' },
    )
    const access = makeAccess('member', [{ id: 1, role: 'viewer', permissions: ROLE_PERMISSIONS.viewer }])
    renderWithProviders(<Chat projectId={1} />, { access })
    expect(await screen.findByText('Mine?')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Load earlier messages' }))
    const earlierText = await screen.findByText('Earlier?')
    expect(earlierText.compareDocumentPosition(screen.getByText('Mine?')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(mocked.getChatHistory).toHaveBeenLastCalledWith(1, 'own', 'older')
    expect(screen.queryByRole('button', { name: 'Load earlier messages' })).not.toBeInTheDocument()
  })

  it('shows a viewer only their own thread, with ask and clear', async () => {
    mocked.getChatHistory.mockResolvedValue({ items: [], nextCursor: null })
    const access = makeAccess('member', [{ id: 1, role: 'viewer', permissions: ROLE_PERMISSIONS.viewer }])
    renderWithProviders(<Chat projectId={1} />, { access })
    expect(await screen.findByText(/No conversation yet/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'All conversations' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Clear my history' })).toBeInTheDocument()
    expect(screen.getByLabelText('Question for the AI assistant')).toBeInTheDocument()
  })

  it('gives an auditor a read-only view of every thread', async () => {
    mocked.getChatHistory.mockResolvedValue({ items: messages, nextCursor: null })
    const access = makeAccess('auditor', [{ id: 1, role: null, permissions: ['chat.read_all', 'carbon.export', 'projects.read'] }])
    renderWithProviders(<Chat projectId={1} />, { access })
    expect(await screen.findByText('Theirs?')).toBeInTheDocument()
    expect(mocked.getChatHistory).toHaveBeenCalledWith(1, 'all', undefined)
    expect(screen.queryByLabelText('Question for the AI assistant')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Clear my history' })).not.toBeInTheDocument()
  })
})

describe('project members', () => {
  it('lets a project manager add members by email', async () => {
    const access = makeAccess('member', [{ id: 1, role: 'project_manager', permissions: ROLE_PERMISSIONS.project_manager }])
    renderWithProviders(<ProjectMembers projectId={1} />, { access })
    expect(await screen.findByLabelText('Member email')).toBeInTheDocument()
    expect(mocked.getTenantUsers).not.toHaveBeenCalled()
  })

  it('is read-only for an inspector', async () => {
    mocked.getProjectMembers.mockResolvedValue([
      { user_id: OTHER_ID, email: 'pam@example.com', project_role: 'project_manager', tenant_role: 'member', status: 'active', granted_at: '' },
    ])
    const access = makeAccess('member', [{ id: 1, role: 'inspector', permissions: ROLE_PERMISSIONS.inspector }])
    renderWithProviders(<ProjectMembers projectId={1} />, { access })
    expect(await screen.findByText('pam@example.com')).toBeInTheDocument()
    expect(screen.queryByRole('form', { name: 'Add a member' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Remove/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument()
  })
})

describe('tenant administration', () => {
  it('explains the last tenant admin conflict', async () => {
    mocked.getTenantUsers.mockResolvedValue([
      { user_id: ME_ID, email: 'me@example.com', tenant_role: 'tenant_admin', can_create_projects: false, managed_by: 'app', status: 'active', last_seen_at: '', project_roles: [] },
    ])
    mocked.updateTenantUser.mockRejectedValue(httpError(409, 'The tenant must keep at least one active tenant admin.'))
    renderWithProviders(<TenantUsers />, { access: makeAccess('tenant_admin') })

    await userEvent.selectOptions(await screen.findByLabelText('Tenant role of me@example.com'), 'member')
    const alert = await screen.findByRole('alert')
    expect(within(alert).getByText(/This change was refused/)).toBeInTheDocument()
    expect(within(alert).getByText(/at least one active tenant admin/)).toBeInTheDocument()
  })

  it('lets a tenant admin rename the tenant', async () => {
    mocked.getTenantSettings.mockResolvedValue({ id: 't-1', slug: 'acme', name: 'acme' })
    mocked.renameTenant.mockResolvedValue({ id: 't-1', slug: 'acme', name: 'Acme Inspections' })
    renderWithProviders(<TenantSettingsForm />, { access: makeAccess('tenant_admin') })

    const input = await screen.findByLabelText('Display name')
    const save = screen.getByRole('button', { name: 'Save' })
    expect(save).toBeDisabled() // unchanged
    await userEvent.clear(input)
    await userEvent.type(input, '  Acme Inspections ')
    await userEvent.click(save)

    expect(mocked.renameTenant).toHaveBeenCalledWith('Acme Inspections')
    expect(await screen.findByRole('status')).toHaveTextContent('Tenant renamed to Acme Inspections.')
    expect(screen.getByText('acme', { selector: 'span' })).toBeInTheDocument() // slug, read-only
  })

  it('shows the rename error', async () => {
    mocked.getTenantSettings.mockResolvedValue({ id: 't-1', slug: 'acme', name: 'Acme' })
    mocked.renameTenant.mockRejectedValue(httpError(422, 'Tenant name must not be empty.'))
    renderWithProviders(<TenantSettingsForm />, { access: makeAccess('tenant_admin') })

    await userEvent.type(await screen.findByLabelText('Display name'), ' Co')
    await userEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Tenant name must not be empty.')
  })
})

describe('app shell', () => {
  beforeEach(() => {
    mocked.getCurrentUser.mockResolvedValue({ sub: 'dev-user', name: 'Local Developer', roles: [], groups: [] })
  })

  it('shows the role badge and the Admin entry to a tenant admin', async () => {
    mocked.getMyAccess.mockResolvedValue(makeAccess('tenant_admin'))
    renderWithProviders(<Layout />)
    expect(await screen.findByText('Tenant admin', { selector: 'span' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Admin' })).toBeInTheDocument()
    expect(screen.queryByText('acme')).not.toBeInTheDocument()
  })

  it('hides Admin from a plain member', async () => {
    mocked.getMyAccess.mockResolvedValue(makeAccess('member'))
    renderWithProviders(<Layout />)
    expect(await screen.findByText('Member', { selector: 'span' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Admin' })).not.toBeInTheDocument()
  })

  it('shows tenant names in the switcher when the user has several tenants', async () => {
    mocked.getCurrentUser.mockResolvedValue({
      sub: 'u',
      roles: [],
      groups: [],
      tenant_ids: ['org-a', 'org-b'],
      available_tenants: [
        { slug: 'acme', name: 'Acme Inspections' },
        { slug: 'globex', name: 'Globex Engineering' },
      ],
    })
    mocked.getMyAccess.mockResolvedValue(makeAccess('member'))
    renderWithProviders(<Layout />)

    const select = await screen.findByLabelText('Tenant')
    expect(within(select).getAllByRole('option').map((option) => option.textContent)).toEqual([
      'Acme Inspections',
      'Globex Engineering',
    ])
    expect(select).toHaveValue('acme')
    expect(mocked.getAvailableTenants).not.toHaveBeenCalled() // /me already listed them
  })

  it('keeps the switcher hidden with a single tenant', async () => {
    mocked.getCurrentUser.mockResolvedValue({
      sub: 'u',
      roles: [],
      groups: [],
      available_tenants: [{ slug: 'acme', name: 'Acme Inspections' }],
    })
    mocked.getMyAccess.mockResolvedValue(makeAccess('member'))
    renderWithProviders(<Layout />)

    expect(await screen.findByText('Member', { selector: 'span' })).toBeInTheDocument()
    expect(screen.queryByLabelText('Tenant')).not.toBeInTheDocument()
    expect(screen.queryByText('Acme Inspections')).not.toBeInTheDocument()
  })

  it('shows tenant names in the tenant choice dialog', async () => {
    mocked.getMyAccess.mockRejectedValueOnce(
      httpError(400, {
        error: 'tenant_selection_required',
        message: 'pick',
        tenants: ['acme', 'globex'],
        available_tenants: [
          { slug: 'acme', name: 'Acme Inspections' },
          { slug: 'globex', name: 'Globex Engineering' },
        ],
      }),
    )
    mocked.getMyAccess.mockResolvedValue(makeAccess('member', [], { tenant: { id: 't-2', slug: 'globex' } }))
    renderWithProviders(<Layout />)

    const dialog = await screen.findByRole('dialog', { name: 'Choose a tenant' })
    await userEvent.click(within(dialog).getByLabelText(/Globex Engineering/))
    await userEvent.click(within(dialog).getByRole('button', { name: 'Continue' }))

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(window.localStorage.getItem('bi.activeTenant')).toBe('globex')
  })

  it('asks which tenant to use when the backend requires a selection', async () => {
    mocked.getMyAccess.mockRejectedValueOnce(
      httpError(400, { error: 'tenant_selection_required', message: 'pick', tenants: ['acme', 'globex'] }),
    )
    mocked.getMyAccess.mockResolvedValue(makeAccess('member', [], { tenant: { id: 't-2', slug: 'globex' } }))
    renderWithProviders(<Layout />)

    const dialog = await screen.findByRole('dialog', { name: 'Choose a tenant' })
    await userEvent.click(within(dialog).getByLabelText('globex'))
    await userEvent.click(within(dialog).getByRole('button', { name: 'Continue' }))

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(window.localStorage.getItem('bi.activeTenant')).toBe('globex')
    expect(await screen.findByText('Member', { selector: 'span' })).toBeInTheDocument()
  })

  it('explains a disabled membership', async () => {
    mocked.getMyAccess.mockRejectedValue(httpError(403, 'Your access to this tenant is disabled.'))
    renderWithProviders(<Layout />)
    expect(await screen.findByText('No access to this workspace')).toBeInTheDocument()
    expect(screen.getByText('Your access to this tenant is disabled.')).toBeInTheDocument()
  })
})
