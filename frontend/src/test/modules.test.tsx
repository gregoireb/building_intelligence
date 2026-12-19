import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { TenantModules } from '../components/Admin/TenantModules'
import { Admin } from '../pages/Admin'
import { ProjectDetail } from '../pages/ProjectDetail'
import * as api from '../services/api'
import { isModuleEnabled } from '../services/modules'
import type { ModuleInfo } from '../types'
import { makeAccess, ROLE_PERMISSIONS } from './fixtures'
import { renderWithProviders } from './render'

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>()
  return {
    ...actual,
    getProject: vi.fn(),
    getFiles: vi.fn(),
    getFilesPage: vi.fn(),
    getFileStatus: vi.fn(),
    getCadastreSummary: vi.fn(),
    getCarbonSummary: vi.fn(),
    getChatHistory: vi.fn(),
    getProjectMembers: vi.fn(),
    getModules: vi.fn(),
    getAuditEvents: vi.fn(),
    setModuleEnabled: vi.fn(),
  }
})

const mocked = vi.mocked(api)

const MODULES: ModuleInfo[] = [
  { key: 'core', name: 'Core', version: '1.0.0', description: 'Projects and files.', core: true, default_enabled: true, depends_on: [], enabled: true, tools: [] },
  { key: 'carbon', name: 'Carbon', version: '1.0.0', description: 'Embodied carbon.', core: false, default_enabled: true, depends_on: ['core'], enabled: true, tools: ['carbon_summary'] },
  { key: 'cadastre', name: 'Cadastre', version: '1.0.0', description: 'Geoportail.', core: false, default_enabled: true, depends_on: ['core'], enabled: false, tools: [] },
]

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getProject.mockResolvedValue({ id: 1, name: 'Acme tower', created_at: '2026-01-01T00:00:00Z', file_count: 0 })
  mocked.getFiles.mockResolvedValue([])
  mocked.getFilesPage.mockResolvedValue({ items: [], nextCursor: null })
  mocked.getCadastreSummary.mockReturnValue(new Promise(() => {}))
  mocked.getCarbonSummary.mockReturnValue(new Promise(() => {}))
  mocked.getChatHistory.mockResolvedValue({ items: [], nextCursor: null })
  mocked.getProjectMembers.mockResolvedValue([])
  mocked.getModules.mockResolvedValue(MODULES)
  mocked.getAuditEvents.mockResolvedValue({ items: [], nextCursor: null })
})

function renderProject(modules?: string[]) {
  const access = makeAccess('member', [{ id: 1, role: 'project_manager', permissions: ROLE_PERMISSIONS.project_manager }], {
    modules,
  })
  return renderWithProviders(<ProjectDetail />, { access, route: '/projects/1', path: '/projects/:projectId' })
}

function tabNames(): string[] {
  const nav = screen.getByRole('navigation', { name: 'Project sections' })
  return within(nav)
    .getAllByRole('button')
    .map((button) => button.textContent ?? '')
}

describe('isModuleEnabled', () => {
  it('follows /me/access and assumes enabled when modules are unknown', () => {
    expect(isModuleEnabled(makeAccess('member', [], { modules: ['core'] }), 'carbon')).toBe(false)
    expect(isModuleEnabled(makeAccess('member', [], { modules: ['core', 'carbon'] }), 'carbon')).toBe(true)
    expect(isModuleEnabled(makeAccess('member'), 'carbon')).toBe(true)
    expect(isModuleEnabled(undefined, 'carbon')).toBe(true)
    expect(isModuleEnabled(makeAccess('member', [], { modules: [] }), undefined)).toBe(true)
  })
})

describe('project tabs follow the enabled modules', () => {
  it('shows every tab when all modules are enabled, cadastre first', async () => {
    renderProject(['cadastre', 'carbon', 'core'])
    expect(await screen.findByText('Acme tower')).toBeInTheDocument()
    expect(tabNames()).toEqual(['Cadastre', 'Files', 'Chat', 'Carbon', 'Members'])
    expect(screen.getByRole('button', { name: 'Cadastre' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('hides the tabs of disabled modules and opens the first remaining tab', async () => {
    renderProject(['core'])
    expect(await screen.findByText('Acme tower')).toBeInTheDocument()
    expect(tabNames()).toEqual(['Files', 'Chat', 'Members'])
    expect(screen.getByRole('button', { name: 'Files' })).toHaveAttribute('aria-pressed', 'true')
    expect(mocked.getCadastreSummary).not.toHaveBeenCalled()
    expect(mocked.getCarbonSummary).not.toHaveBeenCalled()
  })

  it('hides only the disabled module', async () => {
    renderProject(['carbon', 'core'])
    expect(await screen.findByText('Acme tower')).toBeInTheDocument()
    expect(tabNames()).toEqual(['Files', 'Chat', 'Carbon', 'Members'])
  })
})

describe('module administration', () => {
  it('lists modules, keeps core always on and toggles the others', async () => {
    mocked.setModuleEnabled.mockResolvedValue({ ...MODULES[2], enabled: true })
    renderWithProviders(<TenantModules />, { access: makeAccess('tenant_admin') })
    const cadastre = await screen.findByRole('switch', { name: 'Cadastre module' })
    expect(cadastre).not.toBeChecked()
    expect(screen.getByRole('switch', { name: 'Carbon module' })).toBeChecked()
    expect(screen.queryByRole('switch', { name: 'Core module' })).not.toBeInTheDocument()
    expect(screen.getByText('Always on')).toBeInTheDocument()

    await userEvent.click(cadastre)
    await waitFor(() => expect(mocked.setModuleEnabled).toHaveBeenCalledWith('cadastre', true))
  })

  it('offers the Modules section to tenant admins only', async () => {
    const { unmount } = renderWithProviders(<Admin />, {
      access: makeAccess('tenant_admin'),
      route: '/admin/modules',
      path: '/admin/:section',
    })
    expect(await screen.findByRole('link', { name: 'Modules' })).toBeInTheDocument()
    expect(await screen.findByRole('switch', { name: 'Carbon module' })).toBeInTheDocument()
    unmount()

    renderWithProviders(<Admin />, { access: makeAccess('auditor'), route: '/admin', path: '/admin' })
    expect(screen.queryByRole('link', { name: 'Modules' })).not.toBeInTheDocument()
  })
})
